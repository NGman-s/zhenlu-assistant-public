"""Exercise the launcher without a GPU, database, listener or downloaded models."""
import asyncio
from contextlib import ExitStack
import os
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app import local_server, managed_server


def test_stop_during_loading_and_wrong_model(tmp_path, monkeypatch):
    stop = tmp_path / "stop"
    process = MagicMock()
    process.poll.return_value = None
    client = httpx.Client

    def handler(request):
        assert request.headers["authorization"] == "Bearer temporary"
        return httpx.Response(200, json={"data": [{"id": "another-model"}]})

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    args = (process, "http://127.0.0.1:18081", "zhenlu-35-9b", "temporary", stop.exists)
    with pytest.raises(local_server.ModelStartupError, match="Unexpected model"):
        local_server.wait_for_model(*args)
    stop.touch()
    assert not local_server.wait_for_model(*args)


@pytest.mark.parametrize("size,ready", [("9B", True), ("4B", False)])
def test_local_launch_cleanup_and_readiness(monkeypatch, tmp_path, size, ready):
    alias = f"zhenlu-35-{size.lower()}"
    stop = tmp_path / "stop"
    (tmp_path / "vk").mkdir()
    (tmp_path / "vk/llama-server.exe").touch()
    (tmp_path / f"Qwen3.5-{size}-Q4_K_M.gguf").touch()
    settings = SimpleNamespace(auth_mode="server", inference_mode="local", local_model=alias)
    monkeypatch.setattr("app.main.app", SimpleNamespace(state=SimpleNamespace(settings=settings)))
    monkeypatch.setattr(sys, "argv", ["app.local_server", "--model", size, "--model-dir", str(tmp_path),
                                      "--stop-file", str(stop)])
    monkeypatch.setattr(local_server, "check_port", lambda port: None)
    monkeypatch.setattr(local_server, "wait_for_model", lambda *args: True)
    monkeypatch.setattr(local_server, "install_capture", lambda app: pytest.fail("Capture requires opt-in"))
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = None
    launch = MagicMock(return_value=process)
    monkeypatch.setattr(local_server.subprocess, "Popen", launch)
    client = httpx.AsyncClient

    def handler(request):
        assert str(request.url) == "http://127.0.0.1:8000/api/health"
        return httpx.Response(200, json={"inference_mode": "local", "local_model": alias,
                                         "draft_provider": f"qwen:{alias}", "local_model_ready": ready})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))

    def serve(server):
        assert server.config.host == "127.0.0.1"
        assert asyncio.run(server.on_tick(0)) == (not ready)
        if ready:
            process.poll.return_value = 1
            assert not asyncio.run(server.on_tick(1))  # manual review remains available
            stop.touch()
            assert asyncio.run(server.on_tick(2))

    monkeypatch.setattr(local_server.LocalServer, "run", serve)
    with patch.dict(os.environ, ZHENLU_QWEN_API_KEY="cloud", LLAMA_ARG_TOOLS="all"):
        if ready:
            local_server.main()
            process.terminate.assert_not_called()
        else:
            with pytest.raises(SystemExit, match="health check"):
                local_server.main()
            process.terminate.assert_called_once()
        command = launch.call_args.args[0]
        env = launch.call_args.kwargs["env"]
        assert "--offline" in command and command[command.index("--host") + 1] == "127.0.0.1"
        assert os.environ["ZHENLU_INFERENCE_MODE"] == "local"
        assert env["LLAMA_API_KEY"] == os.environ["ZHENLU_LOCAL_MODEL_KEY"]
        assert env["LLAMA_API_KEY"] not in command and "ZHENLU_QWEN_API_KEY" not in env
        assert "LLAMA_ARG_TOOLS" not in env


@pytest.mark.parametrize("mode,key", [("cloud", ""), ("local", "external")])
def test_managed_leaves_external_services_alone(settings, monkeypatch, mode, key):
    settings.inference_mode = mode
    settings.local_model_key = SecretStr(key)
    monkeypatch.setattr(managed_server, "start_model", lambda *args: pytest.fail("Unexpected model launch"))
    with ExitStack() as stack:
        assert asyncio.run(managed_server.prepare_model(settings, 8765, stack, Event())) is settings


@pytest.mark.parametrize("scenario", ["ready", "loading", "missing", "failure"])
def test_desktop_disconnect_releases_owned_model(settings, monkeypatch, tmp_path, scenario):
    settings.device_state_file = tmp_path / "device.json"
    settings.inference_mode = "local"
    settings.local_model_key = SecretStr("")
    settings.local_model = "zhenlu-35-9b"
    settings.local_model_url = "http://127.0.0.1:18081/v1"
    monkeypatch.setattr(managed_server, "Settings", lambda: settings)
    monkeypatch.setenv("ZHENLU_MANAGED_PORT", "8765")
    monkeypatch.setenv("ZHENLU_DISCONNECT_GRACE", "0")
    monkeypatch.setattr(managed_server, "read_device_state", lambda path: {"connected": False})
    monkeypatch.setattr(local_server, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(local_server, "check_port", lambda port: None)
    if scenario != "missing":
        (tmp_path / "vk").mkdir()
        (tmp_path / "vk/llama-server.exe").touch()
        (tmp_path / "Qwen3.5-9B-Q4_K_M.gguf").touch()
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = None
    launch = MagicMock(return_value=process)
    monkeypatch.setattr(local_server.subprocess, "Popen", launch)

    def wait(proc, address, alias, key, stopping):
        assert alias == "zhenlu-35-9b" and address == "http://127.0.0.1:18081"
        assert proc is process and key == launch.call_args.kwargs["env"]["LLAMA_API_KEY"]
        if scenario == "loading":
            assert stopping.__self__.wait(timeout=3)
            return False
        if scenario == "failure":
            raise local_server.ModelStartupError("startup failed")
        return True

    monkeypatch.setattr(managed_server, "wait_for_model", wait)
    served = []

    async def serve(server):
        active = server.config.app.state.settings
        served.append(active)
        assert active.inference_mode == "local" and server.config.host == "127.0.0.1"
        if scenario == "ready":
            assert active.local_model_key.get_secret_value() == launch.call_args.kwargs["env"]["LLAMA_API_KEY"]
            process.terminate.assert_not_called()
        else:
            assert not active.local_model_key.get_secret_value()
        while not server.should_exit:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(managed_server.uvicorn.Server, "serve", serve)
    asyncio.run(asyncio.wait_for(managed_server.main(), timeout=5))
    assert len(served) == (0 if scenario == "loading" else 1)
    assert launch.call_count == process.terminate.call_count == (0 if scenario == "missing" else 1)

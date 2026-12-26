"""Windows foreground launcher for the loopback llama.cpp and FastAPI services."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time

import httpx
import uvicorn

from app.config import PROJECT_ROOT

HOST = "127.0.0.1"
MODEL_DIR = PROJECT_ROOT / ".tmp/local-model-qa/text"


class ModelStartupError(RuntimeError):
    """The requested loopback model cannot be started or verified."""


def check_port(port: int) -> None:
    with socket.socket() as check:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            check.bind((HOST, port))
        except OSError as exc:
            raise ModelStartupError(f"Cannot bind {HOST}:{port}. Choose another port or stop its owner.") from exc


@contextmanager
def start_model(address, alias, key, *, model_dir=None, device="Vulkan0"):
    """Own exactly one child. Never attach to a pre-existing listener."""
    endpoint = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", address)
    size = {"zhenlu-35-9b": "9B", "zhenlu-35-4b": "4B"}.get(alias)
    if not size or not endpoint or int(endpoint.group(1)) > 65535:
        raise ModelStartupError("Unknown model alias or invalid loopback address.")
    directory = (model_dir or MODEL_DIR).resolve()
    binary = directory / "vk/llama-server.exe"
    weights = directory / f"Qwen3.5-{size}-Q4_K_M.gguf"
    for path in (weights, binary):
        if not path.is_file():
            raise ModelStartupError(f"Missing {path}. See backend/LOCAL_MODEL.md for setup.")
    check_port(int(endpoint.group(1)))

    # Share the console so Windows closes both processes with it. Pass the fresh
    # token only through the child environment, never through argv or a key file.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("LLAMA_", "ZHENLU_", "HF_", "HUGGING_FACE_", "DASHSCOPE_", "OPENAI_"))}
    env["LLAMA_API_KEY"] = key
    command = [
        str(binary), "-m", str(weights), "--alias", alias, "--offline", "--host", HOST,
        "--port", endpoint.group(1), "--device", device, "-ngl", "0" if device == "none" else "99",
        "-c", "8192", "-np", "1", "--no-webui", "--no-slots", "--no-context-shift",
        "--no-cache-prompt", "--cache-ram", "0", "--reasoning", "off", "--log-disable",
    ]
    print(f"Loading {alias} on {device}. Ctrl+C to stop.", flush=True)
    with subprocess.Popen(command, cwd=binary.parent, env=env, stdin=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()


def wait_for_model(process, address, alias, key, should_stop):
    deadline = time.monotonic() + 180
    with httpx.Client(trust_env=False, timeout=2, headers={"Authorization": f"Bearer {key}"}) as client:
        while time.monotonic() < deadline:
            if should_stop():
                return False
            if process.poll() is not None:
                raise ModelStartupError(f"llama-server exited ({process.returncode}). Check the model, device and ports.")
            try:
                if client.get(address + "/health").status_code == 200:
                    reply = client.get(address + "/v1/models")
                    if reply.status_code != 200 or alias not in [m["id"] for m in reply.json()["data"]]:
                        raise ModelStartupError("Unexpected model or authentication failed.")
                    return True
            except httpx.TransportError:
                pass
            except (KeyError, TypeError, ValueError) as exc:
                raise ModelStartupError("Unexpected model server response.") from exc
            time.sleep(0.5)
    raise ModelStartupError("Timed out waiting for llama-server.")


class LocalServer(uvicorn.Server):
    def __init__(self, app, port, alias, stop_file):
        super().__init__(uvicorn.Config(app, host=HOST, port=port, workers=1, access_log=False,
                                        proxy_headers=False, timeout_graceful_shutdown=10))
        self.stop_file = stop_file
        self.alias = alias
        self.ready = False

    async def on_tick(self, counter):
        if self.stop_file and self.stop_file.exists():
            return True
        if not self.ready:
            health_url = f"http://{HOST}:{self.config.port}/api/health"
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                    response = await client.get(health_url)
                    state = response.raise_for_status().json()
            except (httpx.HTTPError, ValueError):
                return True
            if (state.get("inference_mode") != "local" or state.get("local_model_ready") is not True
                    or state.get("local_model") != self.alias
                    or state.get("draft_provider") != f"qwen:{self.alias}"):
                return True
            self.ready = True
            print(f"Local backend ready. {health_url}", flush=True)
            if state.get("degraded_services"):
                print("Unavailable services:", ", ".join(state["degraded_services"]), flush=True)
        # A later model failure must not interrupt manual review or local rule checks.
        return await super().on_tick(counter)


def install_capture(app):
    directory = PROJECT_ROOT / "esp32-audio.local" / "desktop"
    if not (directory / "workbench_capture.py").is_file():
        print("Optional local capture extension not installed.", file=sys.stderr)
        return
    sys.path.insert(0, str(directory))
    from workbench_capture import install

    install(app)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=str.upper, choices=("9B", "4B"), default="9B")
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--model-port", type=int, default=18081)
    parser.add_argument("--device", default="Vulkan0")
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--with-capture", action="store_true", help="Enable the optional local capture extension.")
    args = parser.parse_args()
    if args.stop_file and args.stop_file.exists():
        return
    if args.api_port == args.model_port or not all(1 <= p <= 65535 for p in (args.api_port, args.model_port)):
        parser.error("Choose two distinct ports between 1 and 65535.")
    if not re.fullmatch(r"Vulkan[0-9]+|none", args.device, re.IGNORECASE):
        parser.error("Choose a Vulkan device such as Vulkan0, or none for CPU.")
    device = "none" if args.device.lower() == "none" else "Vulkan" + args.device[6:]
    check_port(args.api_port)

    alias = "zhenlu-35-" + args.model.lower()
    address = f"http://{HOST}:{args.model_port}"
    key = secrets.token_hex(32)
    os.environ.update(
        ZHENLU_INFERENCE_MODE="local", ZHENLU_LOCAL_MODEL_URL=address + "/v1",
        ZHENLU_LOCAL_MODEL=alias, ZHENLU_LOCAL_MODEL_KEY=key,
    )
    from app.main import app

    if app.state.settings.inference_mode != "local" or app.state.settings.local_model != alias:
        sys.exit("Unexpected backend configuration. Local startup cancelled.")
    if app.state.settings.auth_mode == "none":
        print("Single-user mode. Local users have access to records. Use server auth on shared systems.",
              file=sys.stderr)
    if args.with_capture:
        install_capture(app)

    def stopping():
        return args.stop_file is not None and args.stop_file.exists()

    with start_model(address, alias, key, model_dir=args.model_dir, device=device) as model_process:
        if wait_for_model(model_process, address, alias, key, stopping):
            api = LocalServer(app, args.api_port, alias, args.stop_file)
            api.run()
            if not api.ready and not stopping():
                sys.exit("The backend did not pass its local model health check.")


if __name__ == "__main__":
    try:
        main()
    except ModelStartupError as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        pass

"""Run the local service until the desktop prototype reports a disconnect."""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from contextlib import ExitStack, suppress
from threading import Event

import uvicorn
from pydantic import SecretStr

from app.config import Settings
from app.device_state import read_device_state
from app.local_server import HOST, ModelStartupError, start_model, wait_for_model

logger = logging.getLogger(__name__)


async def prepare_model(settings: Settings, port: int, children: ExitStack, stopping: Event) -> Settings:
    """A configured key means an external service owns the model lifecycle."""
    if settings.inference_mode != "local" or settings.local_model_key.get_secret_value().strip():
        return settings

    url = settings.local_model_url.strip().rstrip("/")
    address = url.removesuffix("/v1")
    key = secrets.token_hex(32)
    try:
        if not url.endswith("/v1") or address == f"http://{HOST}:{port}":
            raise ModelStartupError("Invalid local model URL or port conflict.")
        process = children.enter_context(start_model(address, settings.local_model, key))
        if await asyncio.to_thread(wait_for_model, process, address, settings.local_model, key, stopping.is_set):
            return settings.model_copy(update={"local_model_key": SecretStr(key)})
    except (ModelStartupError, OSError) as exc:
        children.close()
        logger.warning("本地模型启动失败，保留手工审核与本地规则质检。%s", exc)
    return settings


async def main() -> None:
    settings = Settings()
    if settings.device_state_file is None:
        raise RuntimeError("Managed server requires ZHENLU_DEVICE_STATE_FILE")
    port = int(os.environ.get("ZHENLU_MANAGED_PORT", "8765"))
    grace = float(os.environ.get("ZHENLU_DISCONNECT_GRACE", "30"))
    server = None
    stopping = Event()

    async def watch() -> None:
        disconnected_at: float | None = None
        while not stopping.is_set():
            if read_device_state(settings.device_state_file)["connected"]:
                disconnected_at = None
            elif disconnected_at is None:
                disconnected_at = time.monotonic()
            elif time.monotonic() - disconnected_at >= grace:
                stopping.set()
                if server is not None:
                    # Uvicorn 停止接收请求并等待正在处理的请求完成。
                    server.should_exit = True
                return
            await asyncio.sleep(0.5)

    watcher = asyncio.create_task(watch())
    try:
        with ExitStack() as children:
            settings = await prepare_model(settings, port, children, stopping)
            if stopping.is_set():
                return
            from app.main import create_app

            server = uvicorn.Server(uvicorn.Config(create_app(settings), host=HOST, port=port, workers=1,
                                                   access_log=False, proxy_headers=False))
            await server.serve()
    finally:
        stopping.set()
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


if __name__ == "__main__":
    asyncio.run(main())

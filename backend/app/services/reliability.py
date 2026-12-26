"""Availability and safe operational guidance. Never manufacture model output."""
from dataclasses import dataclass

from app.errors import ApiError


@dataclass(frozen=True)
class UnavailableProvider:
    name: str
    is_mock: bool = False
    unavailable: bool = True


def require_provider(provider) -> None:
    if getattr(provider, "unavailable", False):
        raise ApiError(503, "provider_unavailable", "该模型服务配置不可用。已保存的内容仍可查看，请检查配置并重启后重试。")


def classify_error(code: str | None) -> str | None:
    if not code:
        return None
    if "auth" in code or "workspace" in code or code in {"provider_changed", "provider_unavailable"}:
        return "configuration"
    if "timeout" in code or "expired" in code or "interrupted" in code:
        return "timeout"
    if "rate_limit" in code:
        return "rate_limit"
    if "connection" in code or "upstream" in code or code in {"asr_failed", "processing_failed", "advice_failed"}:
        return "upstream"
    if "invalid_response" in code or "mismatch" in code:
        return "response"
    if "conflict" in code or "changed" in code or "confirmed" in code:
        return "conflict"
    return "other"


RETRY_OPERATIONS = {"transcribe", "ask", "generate", "regenerate", "structure"}


def retry_allowed(operation: str, status: str, error_code: str | None) -> bool:
    return (operation in RETRY_OPERATIONS and status in ("failed", "interrupted")
            and (status == "interrupted" or classify_error(error_code) in ("timeout", "rate_limit", "upstream")))

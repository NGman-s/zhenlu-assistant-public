"""Use the same provider accounting for visits, operations and offline reports."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class ReportedUsage:
    attempts: int
    tokens: dict[str, int]
    asr_seconds: int | None
    cost: float | None
    incomplete: bool


def reported_usage(metrics: dict | None) -> ReportedUsage:
    metrics = metrics or {}
    # Qwen Audio ASR reports these counters directly on the result.
    seconds = metrics.get("billed_duration_seconds", metrics.get("duration"))
    if type(seconds) is not int or seconds < 0:
        seconds = None
    attempts = metrics.get("attempts") or []
    if not attempts:
        usage = metrics.get("usage") or {
            key: metrics[alias] for key, alias in (("prompt_tokens", "input_tokens"),
                                                   ("completion_tokens", "output_tokens")) if alias in metrics
        }
        if usage or seconds is not None:
            attempts = [{"usage": usage}]
    tokens = {}
    for attempt in attempts:
        usage = attempt.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"):
            value = usage.get(key)
            if type(value) is int and value >= 0:
                tokens[key] = tokens.get(key, 0) + value

    cost = metrics.get("estimated_cost_cny")
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        cost = None
    status = metrics.get("cost_status")
    if status == "not_billed":
        cost = 0
    incomplete = cost is None or status not in ("estimated", "not_billed")
    return ReportedUsage(len(attempts), tokens, seconds, cost, incomplete)

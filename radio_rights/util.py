"""Small time and JSON helpers for the radio-rights backend."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_from_ms(value: int | float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(value: Any, default: int | None = None) -> int | None:
    """Parse an ISO-8601 instant, epoch milliseconds, or numeric string."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("invalid time value")
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError as exc:
            raise ValueError(f"cannot parse time {value!r}") from exc
    raise ValueError(f"invalid time value {value!r}")


def parse_duration_ms(value: Any) -> int:
    """Parse a source offset: milliseconds number or HH:MM:SS[.mmm] / MM:SS[.mmm]."""
    if value is None:
        raise ValueError("duration is required")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            return int(float(text) * (1000 if "." in text and float(text) < 1000 else 1))
        parts = text.split(":")
        if 1 <= len(parts) <= 3:
            try:
                nums = [float(p) for p in parts]
            except ValueError as exc:
                raise ValueError(f"cannot parse duration {value!r}") from exc
            if len(nums) == 1:
                return int(nums[0] * 1000)
            if len(nums) == 2:
                minutes, seconds = nums
                return int((minutes * 60 + seconds) * 1000)
            hours, minutes, seconds = nums
            return int((hours * 3600 + minutes * 60 + seconds) * 1000)
    raise ValueError(f"cannot parse source duration {value!r}")


def duration_label(ms: int | None) -> str:
    if ms is None:
        return ""
    ms = max(0, int(ms))
    hours, rem = divmod(ms // 1000, 3600)
    minutes, seconds = divmod(rem, 60)
    millis = ms % 1000
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


# Alias used by the API/domain layer.
parse_duration = parse_duration_ms


def normalize_territory(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError("territory is required")
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}|\*|[A-Z]{2}-[A-Z0-9]+", code):
        raise ValueError(f"unsupported territory code {code!r}")
    return code


def money(cents: int, currency: str = "CNY") -> dict[str, Any]:
    return {"amount_cents": int(cents), "currency": currency, "display": f"{int(cents) / 100:.2f} {currency}"}

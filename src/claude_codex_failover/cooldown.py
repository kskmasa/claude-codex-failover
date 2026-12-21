import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

MAX_RESET = 8 * 24 * 60 * 60
_LIMIT_TEXT = re.compile(
    r"^(?:error:\s*|api error:\s*)?"
    r"(?:you(?:'ve| have) hit your (?:usage )?limit|usage limit reached|rate limit reached|"
    r"rate limit exceeded|too many requests)(?:[.!:]|\s+[·–—-]\s+|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Limit:
    resets_at: float | None = None
    window: str | None = None


def detect_limit(error: object) -> Limit | None:
    """Classify provider error data, never a successful model answer."""
    if isinstance(error, str):
        if not error.lstrip().startswith("{"):
            return Limit() if _LIMIT_TEXT.match(error.strip()) else None
        try:
            return detect_limit(json.loads(error))
        except ValueError:
            return None
    if not isinstance(error, dict):
        return None
    detail = error.get("error")
    nested = detect_limit(detail) if isinstance(detail, dict) else None
    kinds = (error.get("type"), error.get("code"))
    if nested or "usage_limit_reached" in kinds or "rate_limit_exceeded" in kinds or error.get("status") == 429:
        minutes = error.get("limit_window_minutes")
        window = nested.window if nested else None
        if window is None and isinstance(detail, dict):
            minutes = detail.get("limit_window_minutes", minutes)
        if type(minutes) is int and minutes > 0:
            window = "weekly" if minutes >= 10080 else "daily" if minutes >= 1440 else "short"
        reset = nested.resets_at if nested and nested.resets_at is not None else error.get("resets_at")
        if type(reset) not in (int, float, Decimal) and isinstance(detail, dict):
            reset = detail.get("resets_at")
        if isinstance(reset, Decimal):
            reset = float(reset)
        return Limit(reset if type(reset) in (int, float) else None, window)
    message = error.get("message") or detail
    return detect_limit(message) if isinstance(message, str) else None


class RestRecord:
    """A small, local cooldown record; one coordinating writer per path."""

    def __init__(self, path: str | Path, default_seconds: float = 1800):
        if not 0 < default_seconds <= MAX_RESET:
            raise ValueError("invalid cooldown duration")
        self.path = Path(path)
        self.default_seconds = default_seconds

    def _until(self) -> float:
        try:
            until = json.loads(self.path.read_text(encoding="utf-8"))["until"]
            if type(until) in (int, float) and 0 < until < float("inf"):
                return until
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return 0

    def resting(self, *, now: float | None = None) -> bool:
        return (time.time() if now is None else now) < self._until()

    def rest(self, limit: Limit = Limit(), *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        reset = limit.resets_at
        stated = type(reset) in (int, float) and now < reset <= now + MAX_RESET
        until = reset if stated else now + self.default_seconds
        if self._until() >= until:
            return
        record = {"since": now, "until": until, "reason": "usage_limit"}
        if stated and limit.window in ("weekly", "daily", "short"):
            record["window"] = limit.window
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False
        )
        staged = Path(temp.name)
        try:
            with temp:
                json.dump(record, temp, allow_nan=False)
            os.replace(staged, self.path)
        finally:
            staged.unlink(missing_ok=True)

    def recovered(self) -> None:
        self.path.unlink(missing_ok=True)

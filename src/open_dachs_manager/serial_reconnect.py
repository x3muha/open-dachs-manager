"""Persistent loss budget for the optional network-serial reconnect.

A lost bridge connection may be re-established automatically, but only a
few times per sliding 24 hours.  The consumption is stored (timestamp and a
coarse category only; never addresses, payloads or secrets) so that a
service restart loop cannot bypass the limit.  Any unreadable or unwritable
state is treated as "budget exhausted" (fail closed).
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Callable

STATE_FILE_NAME = "serial_reconnect_state.json"
STATE_SCHEMA = "open-dachs-serial-reconnect/v1"
WINDOW_SECONDS = 24 * 3600
DEFAULT_MAX_PER_DAY = 3
HARD_MAX_PER_DAY = 10
MAX_STORED_EVENTS = 50
CATEGORIES = ("link_lost", "timeout")
RECONNECT_MAX_ENV = "OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY"


def parse_reconnect_limit(value: object) -> int:
    """Validate ``OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY`` (0 = disabled)."""
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or not 0 <= int(text) <= HARD_MAX_PER_DAY:
        raise ValueError(
            f"Wiederverbindungs-Grenze muss eine ganze Zahl von 0 bis {HARD_MAX_PER_DAY} sein "
            "(0 = keine automatische Wiederverbindung)"
        )
    return int(text)


def reconnect_limit_argument(value: str) -> int:
    try:
        return parse_reconnect_limit(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


class ReconnectBudget:
    def __init__(self, directory: str | Path, max_per_day: int, *, clock: Callable[[], float] = time.time):
        self.path = Path(directory) / STATE_FILE_NAME
        self.max_per_day = int(max_per_day)
        self._clock = clock

    def _load(self) -> list[dict] | None:
        """Stored events, or None if the state is unusable (fail closed)."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError):
            return None
        try:
            value = json.loads(raw)
            if value.get("schema") != STATE_SCHEMA or not isinstance(value.get("events"), list):
                return None
            events = []
            for item in value["events"]:
                at, reason = item["at"], item["reason"]
                if type(at) not in (int, float) or at != at or reason not in CATEGORIES:
                    return None
                events.append({"at": float(at), "reason": reason})
            return events
        except (ValueError, AttributeError, KeyError, TypeError):
            return None

    def _recent(self, events: list[dict]) -> list[dict]:
        now = self._clock()
        # A timestamp from the future (clock jump) keeps counting: stricter, never looser.
        return [item for item in events if now - item["at"] < WINDOW_SECONDS]

    def _store(self, events: list[dict]) -> None:
        payload = json.dumps({"schema": STATE_SCHEMA, "events": events[-MAX_STORED_EVENTS:]}, separators=(",", ":")) + "\n"
        directory = self.path.parent
        descriptor, name = tempfile.mkstemp(prefix=".serial-reconnect-", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        except BaseException:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise
        try:
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    @property
    def enabled(self) -> bool:
        return self.max_per_day > 0

    def usable(self) -> bool:
        """True if the state can be read and the directory is writable."""
        if self._load() is None:
            return False
        return os.access(self.path.parent, os.W_OK | os.X_OK)

    def snapshot(self) -> dict:
        events = self._load()
        if events is None:
            return {"count": None, "remaining": 0, "last_at": None, "last_reason": None, "usable": False}
        recent = self._recent(events)
        last = recent[-1] if recent else None
        return {
            "count": len(recent),
            "remaining": max(0, self.max_per_day - len(recent)),
            "last_at": last["at"] if last else None,
            "last_reason": last["reason"] if last else None,
            "usable": True,
        }

    def try_consume(self, category: str) -> bool:
        """Record one loss event and return True, or False if none is left."""
        if not self.enabled or category not in CATEGORIES:
            return False
        events = self._load()
        if events is None:
            return False
        recent = self._recent(events)
        if len(recent) >= self.max_per_day:
            return False
        recent.append({"at": self._clock(), "reason": category})
        try:
            self._store(recent)
        except OSError:
            return False
        return True

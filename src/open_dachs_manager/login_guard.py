"""Failure-based, per-client login throttling with bounded memory.

Only failed attempts count. A blocked attempt is rejected *before* any
password hashing. Limits (all sliding windows, injectable clock):

* ``ip:<bucket>``        10 failures / 60 s   (IPv6 grouped per /64)
* ``pair:<user>|<ip>``    5 failures / 60 s, then an exponential lock
                          (60 s, 120 s, ... max 900 s; strikes decay 900 s after the lock ended)
* ``global``            200 failures / 60 s   emergency brake against spraying
* ``user:<name>``        60 failures / 600 s   across all IPs

The last two never stop a *known* client (same user from the same IP bucket
with a successful login in the last 30 days); they only stop unknown IPs.
So one attacker can neither lock out other clients nor the account owner
who logs in from a previously used address.
"""
from __future__ import annotations

import collections
import hashlib
import json
import math
import threading
import time
from contextlib import suppress
from pathlib import Path

IP_LIMIT, IP_WINDOW = 10, 60.0
PAIR_LIMIT, PAIR_WINDOW = 5, 60.0
PAIR_LOCK_BASE, PAIR_LOCK_MAX, PAIR_STRIKE_DECAY = 60.0, 900.0, 900.0
GLOBAL_LIMIT, GLOBAL_WINDOW = 200, 60.0
USER_LIMIT, USER_WINDOW = 60, 600.0
KNOWN_TTL_SECONDS = 30 * 24 * 3600
KNOWN_REFRESH_SECONDS = 24 * 3600
KNOWN_MAX_ENTRIES = 512
TABLE_MAX_ENTRIES = {"ip": 1024, "pair": 1024, "user": 512}
LOG_THROTTLE_SECONDS = 30.0


class LoginRateLimitError(ValueError):
    """Admission refused; ``retry_after`` is whole seconds (>= 1)."""

    def __init__(self, message: str | None = None, *, retry_after: int = 60, reason: str = "limit"):
        self.retry_after = max(1, int(retry_after))
        self.reason = reason
        super().__init__(
            message or f"Zu viele Anmeldeversuche; nach {self.retry_after} Sekunden erneut versuchen"
        )


class _Entry:
    __slots__ = ("stamps", "strikes", "locked_until")

    def __init__(self, maxlen: int):
        self.stamps: collections.deque[float] = collections.deque(maxlen=maxlen)
        self.strikes = 0
        self.locked_until = 0.0


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()


def short_user_hash(username: str) -> str:
    """Journal-safe account tag; never the name itself."""
    return _digest("odm-login-log", username.casefold()[:128])[:8]


class LoginGuard:
    def __init__(self, *, clock=time.monotonic, wall_clock=time.time,
                 known_path: Path | None = None, writer=None):
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.RLock()
        self._tables = {name: collections.OrderedDict() for name in TABLE_MAX_ENTRIES}
        self._global: collections.deque[float] = collections.deque(maxlen=GLOBAL_LIMIT)
        self._known: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._known_path = Path(known_path) if known_path else None
        self._writer = writer
        self._log_times: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._load_known()

    # -- persistence of "known clients" (hashes only, no addresses) ----------
    def _load_known(self) -> None:
        if self._known_path is None:
            return
        try:
            payload = json.loads(self._known_path.read_text(encoding="utf-8"))
            items = payload.get("known", {}) if isinstance(payload, dict) else {}
            now = self._wall()
            fresh = sorted(
                ((key, float(stamp)) for key, stamp in items.items()
                 if isinstance(key, str) and len(key) == 32 and isinstance(stamp, (int, float))
                 and 0 <= now - float(stamp) < KNOWN_TTL_SECONDS),
                key=lambda item: item[1],
            )
            self._known = collections.OrderedDict(fresh[-KNOWN_MAX_ENTRIES:])
        except (OSError, ValueError, AttributeError):
            self._known = collections.OrderedDict()

    def _save_known(self) -> None:
        if self._known_path is None or self._writer is None:
            return
        with suppress(OSError):
            self._writer(self._known_path, json.dumps({"v": 1, "known": dict(self._known)}) + "\n")

    @staticmethod
    def _known_key(user: str, bucket: str) -> str:
        return _digest("odm-login-known", user, bucket)[:32]

    def is_known(self, username: str, bucket: str) -> bool:
        with self._lock:
            stamp = self._known.get(self._known_key(username.casefold()[:128], bucket[:128]))
            return stamp is not None and 0 <= self._wall() - stamp < KNOWN_TTL_SECONDS

    # -- bounded sliding-window tables ------------------------------------
    def _entry(self, table: str, key: str, maxlen: int, window: float, now: float, create: bool):
        entries = self._tables[table]
        entry = entries.get(key)
        if entry is None:
            if not create:
                return None
            entry = entries[key] = _Entry(maxlen)
            while len(entries) > TABLE_MAX_ENTRIES[table]:
                entries.popitem(last=False)
        else:
            entries.move_to_end(key)
        while entry.stamps and now - entry.stamps[0] >= window:
            entry.stamps.popleft()
        if entry.strikes and now - entry.locked_until > PAIR_STRIKE_DECAY:
            entry.strikes = 0
        if not entry.stamps and not entry.strikes and entry.locked_until <= now and not create:
            entries.pop(key, None)
            return None
        return entry

    @staticmethod
    def _retry(window: float, oldest: float, now: float) -> int:
        return max(1, math.ceil(window - (now - oldest)))

    # -- API ------------------------------------------------------------------
    def check(self, username: str, bucket: str) -> None:
        """Raise ``LoginRateLimitError`` if this attempt must be refused."""
        user = username.casefold()[:128]
        bucket = bucket[:128]
        now = self._clock()
        with self._lock:
            entry = self._entry("ip", bucket, IP_LIMIT, IP_WINDOW, now, False)
            if entry is not None and len(entry.stamps) >= IP_LIMIT:
                raise LoginRateLimitError(
                    retry_after=self._retry(IP_WINDOW, entry.stamps[0], now), reason="ip")
            pair = self._entry("pair", f"{user}|{bucket}", PAIR_LIMIT, PAIR_WINDOW, now, False)
            if pair is not None and pair.locked_until > now:
                raise LoginRateLimitError(
                    retry_after=math.ceil(pair.locked_until - now), reason="pair")
            if self.is_known(user, bucket):
                return
            while self._global and now - self._global[0] >= GLOBAL_WINDOW:
                self._global.popleft()
            if len(self._global) >= GLOBAL_LIMIT:
                raise LoginRateLimitError(
                    retry_after=self._retry(GLOBAL_WINDOW, self._global[0], now), reason="global")
            entry = self._entry("user", user, USER_LIMIT, USER_WINDOW, now, False)
            if entry is not None and len(entry.stamps) >= USER_LIMIT:
                raise LoginRateLimitError(
                    retry_after=self._retry(USER_WINDOW, entry.stamps[0], now), reason="account")

    def record_failure(self, username: str, bucket: str) -> None:
        user = username.casefold()[:128]
        bucket = bucket[:128]
        now = self._clock()
        with self._lock:
            self._entry("ip", bucket, IP_LIMIT, IP_WINDOW, now, True).stamps.append(now)
            pair = self._entry("pair", f"{user}|{bucket}", PAIR_LIMIT, PAIR_WINDOW, now, True)
            pair.stamps.append(now)
            if len(pair.stamps) >= PAIR_LIMIT:
                pair.strikes += 1
                pair.locked_until = now + min(PAIR_LOCK_BASE * 2 ** (pair.strikes - 1), PAIR_LOCK_MAX)
                pair.stamps.clear()
            self._global.append(now)
            self._entry("user", user, USER_LIMIT, USER_WINDOW, now, True).stamps.append(now)

    def record_success(self, username: str, bucket: str) -> None:
        user = username.casefold()[:128]
        bucket = bucket[:128]
        with self._lock:
            self._tables["pair"].pop(f"{user}|{bucket}", None)
            key = self._known_key(user, bucket)
            wall = self._wall()
            previous = self._known.get(key)
            self._known[key] = wall
            self._known.move_to_end(key)
            while len(self._known) > KNOWN_MAX_ENTRIES:
                self._known.popitem(last=False)
            if previous is None or wall - previous > KNOWN_REFRESH_SECONDS:
                self._save_known()

    def should_log(self, key: str) -> bool:
        """Throttle journal lines for repeated refusals (bounded memory)."""
        now = self._clock()
        with self._lock:
            last = self._log_times.get(key)
            if last is not None and now - last < LOG_THROTTLE_SECONDS:
                return False
            self._log_times[key] = now
            self._log_times.move_to_end(key)
            while len(self._log_times) > 256:
                self._log_times.popitem(last=False)
            return True

    def reset(self) -> None:
        with self._lock:
            for table in self._tables.values():
                table.clear()
            self._global.clear()

    def sizes(self) -> dict[str, int]:
        with self._lock:
            return {**{name: len(table) for name, table in self._tables.items()},
                    "global": len(self._global), "known": len(self._known)}

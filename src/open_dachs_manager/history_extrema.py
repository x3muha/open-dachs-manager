"""Bounded, exact compact-history accelerator (stdlib, derived sidecar only).

Integration::

    index = HistoryExtrema(source_path, HISTORY_SERIES)  # no I/O / startup scan
    progress = index.ensure(max_rows=4096, max_seconds=1.0)  # background slices
    result = index.query(db, start, end, limit, requests)

``requests`` and results have the web snapshot-batch shapes. Call ensure again
until ``complete``; HistoryIncomplete/HistoryBusy/HistoryCancelled must become
an explicit retryable response, NEVER an empty chart or a lossy fallback. A
small append-only tail is read exactly without waiting for the builder. No
source schema, triggers, journal settings or data are modified.

Contract: source is the application's UTC ISO timestamp, append-only compact
history table with prefix retention. Backdated appends/replacements invalidate
coverage and trigger bounded chronological rebuilding; arbitrary in-place
updates cannot be detected without source cooperation. File replacement and
watermark replacement/rollback are detected. A source generation token can be
provided for restore-in-place workflows (change it on every restore).

The versioned WAL sidecar stores first/last/min/max ORIGINAL sample triples in
a binary time pyramid. Full interior nodes are merged; all partial boundary
leaves, retention edges and append tails are read from a consistent source
snapshot. Ties use the earliest timestamp, including all-nonfinite buckets.
Space is O(retained leaf intervals * series), RAM is bounded by configured
build/query work limits, not source row count. Compact triples must contain
JSON scalars (strings <=256 characters, bounded numbers); oversized or nested
values raise HistoryIncomplete rather than allowing unbounded allocations.
SQLite transactions serialize builders across processes; readers see only
committed watermark+tree pairs.
There are no threads, startup backfills or implicit retry loops in this module.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import stat
from pathlib import Path
import sqlite3
import threading
import time
import zlib


VERSION = 1
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class HistoryIncomplete(RuntimeError):
    """Coverage is unavailable or invalid: schedule bounded background ensure."""


class HistoryBusy(RuntimeError):
    """Admission denied; retry later, without starting an unbounded raw scan."""


class HistoryCancelled(RuntimeError):
    """Caller cancelled or the query work/deadline budget was exhausted."""


@dataclass(frozen=True)
class BuildProgress:
    processed: int
    watermark: int
    complete: bool


def _micros(stamp: datetime) -> int:
    delta = stamp.astimezone(timezone.utc) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def _iso(micros: int) -> str:
    return (EPOCH + timedelta(microseconds=micros)).isoformat()


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _merge(left, right):
    # Entries: [timestamp, raw, value, rtt]; groups: first,last,min,max.
    if left is None:
        return right
    if right is None:
        return left
    first = min(left[0], right[0], key=lambda item: item[0])
    last = max(left[1], right[1], key=lambda item: item[0])
    lows = [item for item in (left[2], right[2]) if _number(item[2]) is not None]
    highs = [item for item in (left[3], right[3]) if _number(item[2]) is not None]
    low = min(lows, key=lambda item: (_number(item[2]), item[0])) if lows else first
    high = min(highs, key=lambda item: (-_number(item[2]), item[0])) if highs else first
    return [first, last, low, high]


def _pack(groups):
    return zlib.compress(json.dumps(groups, separators=(",", ":"), ensure_ascii=False).encode(), 1)


def _unpack(blob):
    try:
        if len(blob) > 524288:
            raise ValueError("oversized summary")
        decoder = zlib.decompressobj()
        raw = decoder.decompress(blob, 524289)
        if len(raw) > 524288 or not decoder.eof or decoder.unconsumed_tail:
            raise ValueError("oversized or incomplete summary")
        value = json.loads(raw)
        if not isinstance(value, list) or len(value) > 64:
            raise ValueError("invalid summary shape")
        return value
    except (ValueError, TypeError, zlib.error) as exc:
        raise HistoryIncomplete("invalid derived summary; rebuild required") from exc


class HistoryExtrema:
    def __init__(
        self, source: Path, series, *, sidecar: Path | None = None,
        generation: str = "", leaf_seconds: int = 32, levels: int = 24,
        max_readers: int = 2, max_raw_rows: int = 100000,
        max_tail_rows: int = 4096, max_nodes: int = 20000,
    ):
        self.source = Path(source).resolve()
        self.sidecar = Path(sidecar) if sidecar else self.source.with_name(self.source.name + ".extrema-v1.sqlite3")
        if self.sidecar.resolve() == self.source:
            raise ValueError("sidecar must not be the source database")
        self.series = tuple(tuple(item) for item in series)
        if not 1 <= len(self.series) <= 64 or not 1 <= leaf_seconds <= 3600 or not 1 <= levels <= 32:
            raise ValueError("invalid series/pyramid bounds")
        if min(max_readers, max_raw_rows, max_tail_rows, max_nodes) < 1:
            raise ValueError("work limits must be positive")
        self.width = leaf_seconds * 1000000
        self.levels = levels
        self.max_raw_rows = max_raw_rows
        self.max_tail_rows = max_tail_rows
        self.max_nodes = max_nodes
        self._readers = threading.BoundedSemaphore(max_readers)
        self._indices = {(int(item[2]), str(item[3])): i for i, item in enumerate(self.series)}
        self._signature = hashlib.sha256(json.dumps([VERSION, self.series, generation, leaf_seconds, levels]).encode()).hexdigest()

    def _identity(self):
        stat = self.source.stat()
        return [stat.st_dev, stat.st_ino, self._signature]

    def _connect(self, writable=False):
        if writable:
            self.sidecar.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.sidecar, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            except OSError as exc:
                raise HistoryIncomplete("unsafe or unavailable sidecar path") from exc
        # The source and sidecar live in a service-owned private directory.
        # Never follow a pre-existing alias or allow SQLite auxiliaries to do so.
        for path in (self.sidecar, Path(str(self.sidecar) + "-wal"), Path(str(self.sidecar) + "-shm")):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HistoryIncomplete("unsafe sidecar file or alias")
            source_info = self.source.stat()
            if (info.st_dev, info.st_ino) == (source_info.st_dev, source_info.st_ino):
                raise HistoryIncomplete("sidecar aliases source database")
        db = None
        try:
            db = sqlite3.connect(self.sidecar.resolve().as_uri() + ("?mode=rwc" if writable else "?mode=ro"), uri=True, timeout=0.1)
            if writable:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS nodes (level INTEGER, slot INTEGER, data BLOB NOT NULL, PRIMARY KEY(level,slot)) WITHOUT ROWID")
            return db
        except sqlite3.OperationalError as exc:
            if db is not None:
                db.close()
            if 'locked' in str(exc):
                raise HistoryBusy("sidecar builder busy") from exc
            raise HistoryIncomplete("sidecar not initialized") from exc

    @staticmethod
    def _meta(db):
        try:
            row = db.execute("SELECT data FROM meta WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise HistoryBusy("sidecar reader busy") from exc
            raise HistoryIncomplete("sidecar schema unavailable") from exc

    @staticmethod
    def _bounds(db):
        first = db.execute("SELECT recorded_at FROM history_samples ORDER BY recorded_at LIMIT 1").fetchone()
        last = db.execute("SELECT rowid,recorded_at,sample_json FROM history_samples ORDER BY rowid DESC LIMIT 1").fetchone()
        return (first[0] if first else None), last

    def _valid(self, db, meta, identity, last):
        if not meta or meta['identity'] != identity:
            return False
        if meta.get("chronological_rebuild"):
            return True
        if not meta['watermark']:
            return True
        if last is None or last[0] < meta['watermark']:
            return False
        row = db.execute("SELECT recorded_at,sample_json FROM history_samples WHERE rowid=?", (meta['watermark'],)).fetchone()
        return bool(row and row[0] == meta['stamp'] and hashlib.sha256(row[1].encode()).hexdigest() == meta['hash'])

    @staticmethod
    def _check(cancel, deadline=None):
        if cancel is not None and cancel():
            raise HistoryCancelled("history work cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise HistoryCancelled("history query deadline exceeded")

    def _values(self, payload):
        if len(payload) > 65536:
            raise HistoryIncomplete("oversized history sample")
        try:
            values = json.loads(payload)['values']
            return values if isinstance(values, list) else []
        except (ValueError, KeyError, TypeError):
            return []

    def _add(self, groups, stamp, payload, indices=None, numbers=None):
        """Fold one ordered sample into per-series first/last/min/max groups.

        ``numbers`` is an optional per-scan memo ``{index: [low, high]}`` of the
        numeric values of the current min/max items. The caller must reuse one
        dict only while ``groups`` is mutated exclusively through this method
        (a boundary-row cursor loop); it avoids re-parsing the stored extrema
        for every row and produces identical selections (strict comparisons,
        earliest timestamp wins ties, non-finite values never extremal).
        """
        values = self._values(payload)
        if numbers is None:
            numbers = {}
        count = len(values)
        for i in range(len(self.series)) if indices is None else indices:
            if i >= count:
                continue
            triple = values[i]
            if not isinstance(triple, list) or len(triple) != 3:
                continue
            first, second, third = triple
            # Fast path for the stored shape [str, str, float]; any other
            # shape runs the full scalar bound check below (same predicate).
            if not (
                type(first) is str and type(second) is str and type(third) is float
                and len(first) <= 256 and len(second) <= 256
            ):
                for value in triple:
                    kind = type(value)
                    if kind is str:
                        valid = len(value) <= 256
                    elif kind is float or value is None:
                        valid = True
                    elif isinstance(value, int):
                        valid = value.bit_length() <= 256
                    else:
                        valid = isinstance(value, (float, bool))
                    if not valid:
                        raise HistoryIncomplete("history triple exceeds scalar memory bounds")
            item = [stamp, first, second, third]
            number = _number(second)
            group = groups[i]
            if group is None:
                groups[i] = [item, item, item, item]
                numbers[i] = [number, number]
                continue
            # Input samples are ordered. Avoid generic merge allocations in
            # the hot raw-row/backfill path.
            group[1] = item
            memo = numbers.get(i)
            if memo is None:
                memo = numbers[i] = [_number(group[2][2]), _number(group[3][2])]
            if number is not None:
                if memo[0] is None or number < memo[0]:
                    group[2] = item
                    memo[0] = number
                if memo[1] is None or number > memo[1]:
                    group[3] = item
                    memo[1] = number

    def ensure(self, *, max_rows=4096, max_seconds=1.0, cancel=None) -> BuildProgress:
        """Commit one bounded resumable chunk; never loop to full coverage.

        max_seconds is a cooperative processing budget, excluding a bounded
        transaction flush; max_rows (<=20000) and <=128 changed leaves bound
        the flush. Cancellation rolls back the entire chunk. Only this method
        creates/writes the sidecar. Invalidation resets derived data only.
        """
        if not 1 <= max_rows <= 20000 or not 0 < max_seconds <= 60:
            raise ValueError("invalid build budget")
        self._check(cancel)
        cache = self._connect(True)
        source = None
        try:
            try:
                cache.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise HistoryBusy("another builder owns the sidecar") from exc
            identity = self._identity()
            source = sqlite3.connect(self.source.as_uri() + "?mode=ro", uri=True, timeout=0.1)
            source.execute("BEGIN")
            first, last = self._bounds(source)
            meta = self._meta(cache)
            if not self._valid(source, meta, identity, last):
                # Changing the identity does not delete an unbounded old tree.
                # Old nodes are discarded in bounded slices before new builds.
                meta = {'identity': identity, 'watermark': 0, 'stamp': None, 'hash': None, 'reset': True}
            if meta.get('reset'):
                cache.execute("DELETE FROM nodes WHERE (level,slot) IN (SELECT level,slot FROM nodes LIMIT 4096)")
                if cache.execute("SELECT 1 FROM nodes LIMIT 1").fetchone():
                    cache.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps(meta),))
                    cache.commit()
                    return BuildProgress(0, 0, False)
                meta.pop('reset')
            meta['floor'] = first
            changed = {}
            processed = 0
            deadline = time.monotonic() + max_seconds
            rebuilding = bool(meta.get("chronological_rebuild"))
            if rebuilding and meta.get("rebuild_guard"):
                guard = meta["rebuild_guard"]
                prior = source.execute("SELECT recorded_at,sample_json FROM history_samples WHERE rowid=?", (guard[0],)).fetchone()
                cursor = source.execute("SELECT sample_json FROM history_samples WHERE recorded_at=?", (meta.get("stamp"),)).fetchone()
                valid_guard = bool(prior and prior[0] == guard[1] and hashlib.sha256(prior[1].encode()).hexdigest() == guard[2])
                valid_cursor = bool(cursor and hashlib.sha256(cursor[0].encode()).hexdigest() == meta.get("hash"))
                if not valid_guard or not valid_cursor or (last and last[0] < guard[0]):
                    meta.update(watermark=0, stamp=None, hash=None, reset=True)
                    meta.pop("covered_stamp", None)
                    meta.pop("rebuild_guard", None)
                    cache.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps(meta),))
                    cache.commit()
                    return BuildProgress(0, 0, False)
            if rebuilding and meta.get("stamp"):
                # Any newly inserted row behind already rebuilt coverage would
                # otherwise be silently skipped. Restart bounded reset on that race.
                previous_max = meta.get("rebuild_max_rowid", last[0] if last else 0)
                dirty = source.execute("SELECT 1 FROM history_samples WHERE rowid>? AND recorded_at<=? LIMIT 1", (previous_max, meta["stamp"])).fetchone()
                if dirty:
                    meta.update(watermark=0, stamp=None, hash=None, reset=True)
                    meta.pop("covered_stamp", None)
                    meta["rebuild_max_rowid"] = last[0] if last else 0
                    cache.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps(meta),))
                    cache.commit()
                    return BuildProgress(0, 0, False)
            if rebuilding:
                meta["rebuild_max_rowid"] = last[0] if last else 0
                meta["rebuild_guard"] = [last[0], last[1], hashlib.sha256(last[2].encode()).hexdigest()] if last else None
                rows = source.execute("SELECT rowid,recorded_at,sample_json FROM history_samples WHERE recorded_at>? ORDER BY recorded_at LIMIT ?", (meta.get("stamp") or "", max_rows))
            else:
                rows = source.execute("SELECT rowid,recorded_at,sample_json FROM history_samples WHERE rowid>? ORDER BY rowid LIMIT ?", (meta['watermark'], max_rows))
            for rowid, stamp, payload in rows:
                self._check(cancel)
                if processed and time.monotonic() >= deadline:
                    break
                previous_stamp = meta.get("covered_stamp", meta['stamp'])
                if previous_stamp is not None and stamp <= previous_stamp:
                    # Preserve source records. Invalidate the derived tree and
                    # restart in chronological order, not permanently broken rowid order.
                    cache.rollback()
                    cache.execute("BEGIN IMMEDIATE")
                    reset = {'identity': identity, 'watermark': 0, 'stamp': None,
                             'hash': None, 'reset': True, 'chronological_rebuild': True}
                    cache.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps(reset),))
                    cache.commit()
                    return BuildProgress(0, 0, False)
                instant = datetime.fromisoformat(stamp)
                if instant.tzinfo is None or instant.utcoffset() != timedelta(0) or instant.isoformat() != stamp:
                    raise HistoryIncomplete("history timestamp is not canonical UTC ISO")
                slot = _micros(instant) // self.width
                if slot not in changed:
                    if len(changed) >= 128:
                        break
                    old = cache.execute("SELECT data FROM nodes WHERE level=0 AND slot=?", (slot,)).fetchone()
                    changed[slot] = _unpack(old[0]) if old else [None] * len(self.series)
                self._add(changed[slot], stamp, payload)
                meta.update(watermark=rowid, stamp=stamp, hash=hashlib.sha256(payload.encode()).hexdigest())
                if "covered_stamp" in meta:
                    meta["covered_stamp"] = stamp
                processed += 1
            for level in range(self.levels):
                self._check(cancel)
                cache.executemany("INSERT OR REPLACE INTO nodes VALUES(?,?,?)", ((level, slot, _pack(groups)) for slot, groups in changed.items()))
                if level + 1 == self.levels:
                    break
                parents = {}
                for parent in {slot // 2 for slot in changed}:
                    children = cache.execute("SELECT data FROM nodes WHERE level=? AND slot IN (?,?) ORDER BY slot", (level, parent * 2, parent * 2 + 1)).fetchall()
                    groups = [None] * len(self.series)
                    for child in children:
                        groups = [_merge(a, b) for a, b in zip(groups, _unpack(child[0]))]
                    parents[parent] = groups
                changed = parents
            # Retention cleanup is independently bounded; stale nodes never
            # participate in a query unless fully inside the current source.
            if first:
                floor = _micros(datetime.fromisoformat(first))
                for level in range(self.levels):
                    cutoff = floor // (self.width << level)
                    cache.execute("DELETE FROM nodes WHERE level=? AND slot IN (SELECT slot FROM nodes WHERE level=? AND slot<? LIMIT 128)", (level, level, cutoff))
            self._check(cancel)
            if self._identity() != identity:
                raise HistoryIncomplete("source replaced during build")
            complete = last is None or meta['watermark'] == last[0]
            if rebuilding:
                remaining = source.execute("SELECT 1 FROM history_samples WHERE recorded_at>? LIMIT 1", (meta.get("stamp") or "",)).fetchone()
                complete = remaining is None
                if complete:
                    meta.pop("chronological_rebuild", None)
                    meta["covered_stamp"] = meta.get("stamp")
                    if last:
                        meta.update(watermark=last[0], stamp=last[1], hash=hashlib.sha256(last[2].encode()).hexdigest())
            cache.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps(meta),))
            cache.commit()
            return BuildProgress(processed, meta['watermark'], complete)
        finally:
            if source is not None:
                source.close()
            cache.close()

    @contextmanager
    def _snapshot(self, db):
        own = not db.in_transaction
        if own:
            db.execute("BEGIN")
        try:
            yield
        finally:
            if own:
                db.rollback()

    def query(self, db, start: datetime, end: datetime, limit: int, targets, *, cancel=None, max_seconds=5.0):
        # Never combine a caller's possibly old inode/snapshot with the current
        # path's derived tree. Open and pin our own identity-checked snapshot.
        # Results explicitly describe the CURRENT source, not the caller's old
        # transaction. The supplied connection only selects the source path.
        paths = {Path(row[2]).resolve() for row in db.execute("PRAGMA database_list") if row[1] == "main" and row[2]}
        if self.source not in paths:
            raise ValueError("source connection does not match accelerator")
        identity = self._identity()
        source = sqlite3.connect(self.source.as_uri() + "?mode=ro", uri=True, timeout=min(0.1, max_seconds))
        deadline = time.monotonic() + max_seconds
        source.set_progress_handler(lambda: int(bool(cancel and cancel()) or time.monotonic() >= deadline), 1000)
        try:
            source.execute("BEGIN")
            source.execute("SELECT 1 FROM history_samples LIMIT 1").fetchone()
            if self._identity() != identity:
                raise HistoryIncomplete("source changed while opening history snapshot")
            if self._identity() != identity:
                raise HistoryIncomplete("source replaced before summary query")
            result = self._query_snapshot(source, start, end, limit, targets, cancel=cancel, max_seconds=max_seconds)
            if self._identity() != identity:
                raise HistoryIncomplete("source replaced during summary query")
            return result
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise HistoryBusy("source history busy") from exc
            if "interrupted" in str(exc):
                raise HistoryCancelled("source history deadline/cancellation") from exc
            raise HistoryIncomplete("source history unavailable") from exc
        finally:
            source.close()

    def _query_snapshot(self, db, start: datetime, end: datetime, limit: int, targets, *, cancel=None, max_seconds=5.0):
        """Exact batch query on the accelerator-owned current source snapshot.

        limit is clamped to [1,2000], with existing endpoint-only semantics
        below four. At most 16 requested series. Admission is nonblocking per
        instance (share one instance per process). Existing caller transactions
        remain untouched; otherwise a temporary read transaction is used.
        """
        targets = list(targets)
        if len(targets) > 16:
            raise ValueError("at most 16 requested series")
        if not 0 < max_seconds <= 60:
            raise ValueError("invalid query deadline")
        if not self._readers.acquire(blocking=False):
            raise HistoryBusy("history reader admission full")
        cache = None
        try:
            self._check(cancel)
            paths = {Path(row[2]).resolve() for row in db.execute("PRAGMA database_list") if row[1] == 'main' and row[2]}
            if self.source not in paths:
                raise ValueError("source connection does not match accelerator")
            deadline = time.monotonic() + max_seconds
            indices = {self._indices[(int(block), str(key))] for _, block, key in targets if (int(block), str(key)) in self._indices}
            output = {name: [] for name, block, key in targets if (int(block), str(key)) in self._indices}
            if not indices or end <= start:
                return output
            start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
            lo, hi = _micros(start), _micros(end)
            limit = min(2000, max(1, int(limit)))
            count = max(1, limit // 4)
            width_seconds = (end - start).total_seconds() / count
            # Match the existing float bucket assignment even at a rounding
            # boundary: find the first integer microsecond in each bucket.
            edges = [lo]
            for bucket in range(1, count):
                a, b = lo, hi
                while a < b:
                    mid = (a + b) // 2
                    if ((mid - lo) / 1000000) / width_seconds < bucket:
                        a = mid + 1
                    else:
                        b = mid
                edges.append(a)
            edges.append(hi + 1)
            identity = self._identity()
            cache = self._connect()
            with self._snapshot(db):
                first, last = self._bounds(db)
                cache.execute("BEGIN")
                meta = self._meta(cache)
                if not self._valid(db, meta, identity, last) or meta.get('reset') or meta.get('chronological_rebuild'):
                    raise HistoryIncomplete("history summaries need initialization/rebuild")
                if first and meta.get('floor') and first < meta['floor']:
                    raise HistoryIncomplete("source snapshot predates summary retention cleanup")
                if last is None:
                    return output
                # A limited append tail may be read exactly. Never assume a
                # new rowid is chronologically new (INSERT OR REPLACE exists).
                tail = db.execute("SELECT recorded_at FROM history_samples WHERE rowid>? ORDER BY rowid LIMIT ?", (meta['watermark'], self.max_tail_rows + 1)).fetchall()
                if len(tail) > self.max_tail_rows or (tail and not meta['stamp']):
                    raise HistoryIncomplete("backfill coverage incomplete")
                previous = meta.get("covered_stamp", meta['stamp'])
                for row in tail:
                    if row[0] <= previous:
                        raise HistoryIncomplete("backdated append/replacement invalidates summaries")
                    previous = row[0]
                floor = _micros(datetime.fromisoformat(first))
                covered_stamp = meta.get("covered_stamp", meta['stamp'])
                covered = _micros(datetime.fromisoformat(covered_stamp)) + 1 if covered_stamp else floor
                raw_rows = nodes = 0
                selections = []
                for left, right in zip(edges, edges[1:]):
                    self._check(cancel, deadline)
                    groups = [None] * len(self.series)
                    left = max(left, floor)
                    position = left
                    while position < right:
                        self._check(cancel, deadline)
                        # Only full leaf intervals wholly within certified
                        # coverage can be answered by the summary pyramid.
                        if position % self.width == 0 and position + self.width <= min(right, covered):
                            slot = position // self.width
                            level = 0
                            while level + 1 < self.levels and slot % (1 << (level + 1)) == 0 and position + (self.width << (level + 1)) <= min(right, covered):
                                level += 1
                            nodes += 1
                            if nodes > self.max_nodes:
                                raise HistoryCancelled("summary node budget exceeded")
                            row = cache.execute("SELECT data FROM nodes WHERE level=? AND slot=?", (level, slot >> level)).fetchone()
                            if row:
                                summary = _unpack(row[0])
                                for i in indices:
                                    groups[i] = _merge(groups[i], summary[i])
                            position += self.width << level
                        else:
                            stop = min(right, ((position // self.width) + 1) * self.width)
                            if position >= covered:
                                stop = right
                            rows = db.execute("SELECT recorded_at,sample_json FROM history_samples WHERE recorded_at>=? AND recorded_at<? AND recorded_at<=? ORDER BY recorded_at LIMIT ?", (_iso(position), _iso(stop), end.isoformat(), self.max_raw_rows - raw_rows + 1))
                            numbers = {}
                            for stamp, payload in rows:
                                raw_rows += 1
                                if raw_rows > self.max_raw_rows:
                                    raise HistoryCancelled("raw boundary budget exceeded")
                                if raw_rows % 128 == 0:
                                    self._check(cancel, deadline)
                                # Merge instead of append when previous groups
                                # came from tree nodes; both paths are ordered.
                                self._add(groups, stamp, payload, indices, numbers)
                            position = stop
                    selections.append(groups)
                for name, block, key in targets:
                    i = self._indices.get((int(block), str(key)))
                    if i is None:
                        continue
                    series_id, title, _, _, unit, *_ = self.series[i]
                    unique = {item[0]: item for groups in selections if groups[i] for item in groups[i]}
                    items = [unique[stamp] for stamp in sorted(unique)]
                    if len(items) > limit and limit < 4:
                        items = [items[0], items[-1]][:limit]
                    output[name] = [dict(recorded_at=stamp, block=int(block), field_key=str(key), label=title, raw=raw, value=value, unit=unit, rtt_ms=rtt, series_id=series_id) for stamp, raw, value, rtt in items]
                self._check(cancel, deadline)
                if self._identity() != identity:
                    raise HistoryIncomplete("source replaced during query")
                return output
        finally:
            if cache is not None:
                cache.close()
            self._readers.release()

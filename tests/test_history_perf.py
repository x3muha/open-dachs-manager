"""Hardware-free regression tests for the history-batch / Bearer-token performance work."""
from __future__ import annotations

import http.client
import json
import math
import random
import sqlite3
import tempfile
import threading
import time
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from open_dachs_manager import history_extrema
from open_dachs_manager.history_extrema import HistoryExtrema, HistoryIncomplete
from open_dachs_manager.web import (
    DachsHTTPServer,
    DachsStore,
    DachsWebApp,
    HISTORY_SERIES,
    TTLCache,
    init_users,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TTLCacheTests(unittest.TestCase):
    def test_expiry_lru_and_size_bounds(self):
        clock = FakeClock()
        cache = TTLCache(5.0, 2, 100, clock=clock)
        cache.put("a", b"1", 10)
        cache.put("b", b"2", 10)
        cache.put("c", b"3", 10)  # evicts the least recently used "a"
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.get("b"), b"2")
        clock.advance(4.9)
        self.assertEqual(cache.get("c"), b"3")
        clock.advance(0.2)  # past the 5 s TTL
        self.assertIsNone(cache.get("c"))
        self.assertFalse(cache.put("big", b"x", 101))  # larger than the byte bound
        for index in range(10):
            cache.put(f"k{index}", b"x", 60)
        self.assertLessEqual(cache._bytes, 100)
        self.assertLessEqual(len(cache._entries), 2)

    def test_entry_ttl_override_and_zero_ttl_disables_caching(self):
        clock = FakeClock()
        cache = TTLCache(5.0, 4, clock=clock)
        cache.put("long", 1, ttl=60.0)
        clock.advance(30)
        self.assertEqual(cache.get("long"), 1)
        clock.advance(31)
        self.assertIsNone(cache.get("long"))
        disabled = TTLCache(0.0, 4, clock=clock)
        calls = []
        for _ in range(2):
            disabled.get_or_compute("k", lambda: calls.append(1) or b"v")
        self.assertEqual(len(calls), 2)

    def test_clear_discards_results_computed_before_the_clear(self):
        cache = TTLCache(5.0, 4)
        generation = cache.generation
        cache.clear()
        self.assertFalse(cache.put("k", 1, generation=generation))
        self.assertIsNone(cache.get("k"))

    def test_single_flight_runs_one_computation_for_identical_concurrent_keys(self):
        cache = TTLCache(5.0, 4)
        started = threading.Event()
        release = threading.Event()
        calls = []

        def compute():
            calls.append(1)
            started.set()
            release.wait(5)
            return b"result"

        results = []

        def worker():
            results.append(cache.get_or_compute("same", compute))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        threads[0].start()
        self.assertTrue(started.wait(5))
        for thread in threads[1:]:
            thread.start()
        time.sleep(0.1)
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual({value for value, _source in results}, {b"result"})
        self.assertEqual(sorted(source for _value, source in results).count("computed"), 1)

    def test_leader_failure_is_neither_shared_nor_cached(self):
        cache = TTLCache(5.0, 4)
        started = threading.Event()
        release = threading.Event()
        outcome = {}

        def failing():
            started.set()
            release.wait(5)
            raise RuntimeError("leader failed")

        def leader():
            try:
                cache.get_or_compute("k", failing)
            except RuntimeError as exc:
                outcome["leader"] = str(exc)

        def follower():
            outcome["follower"] = cache.get_or_compute("k", lambda: b"own")

        t1 = threading.Thread(target=leader)
        t1.start()
        self.assertTrue(started.wait(5))
        t2 = threading.Thread(target=follower)
        t2.start()
        time.sleep(0.1)
        release.set()
        t1.join(5)
        t2.join(5)
        self.assertEqual(outcome["leader"], "leader failed")
        self.assertEqual(outcome["follower"], (b"own", "computed"))
        self.assertEqual(cache.get("k"), b"own")


def _legacy_add(self, groups, stamp, payload, indices=None):
    """The pre-optimisation HistoryExtrema._add (reference implementation)."""
    number_of = history_extrema._number
    values = self._values(payload)
    for i in range(len(self.series)) if indices is None else indices:
        if i >= len(values) or not isinstance(values[i], list) or len(values[i]) != 3:
            continue
        for value in values[i]:
            if isinstance(value, str):
                valid = len(value) <= 256
            elif isinstance(value, int):
                valid = value.bit_length() <= 256
            else:
                valid = value is None or isinstance(value, (float, bool))
            if not valid:
                raise HistoryIncomplete("history triple exceeds scalar memory bounds")
        item = [stamp, *values[i]]
        group = groups[i]
        if group is None:
            groups[i] = [item, item, item, item]
        else:
            group[1] = item
            number = number_of(item[2])
            if number is not None:
                low, high = number_of(group[2][2]), number_of(group[3][2])
                if low is None or number < low:
                    group[2] = item
                if high is None or number > high:
                    group[3] = item


class HistoryAddEquivalenceTests(unittest.TestCase):
    def test_optimised_add_matches_reference_on_adversarial_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            extrema = HistoryExtrema(Path(directory) / "src.db", HISTORY_SERIES[:6])
            rng = random.Random(1234)
            scalars = [
                "1", "2.5", "-3", "nan", "inf", "-inf", "abc", "", "1e400", None, True, False,
                7, -9, 2**70, 1.5, float("nan"), float("inf"), "x" * 256,
            ]
            for trial in range(300):
                reference = [None] * 6
                optimised = [None] * 6
                numbers = {}
                outcome_ref = outcome_opt = None
                for step in range(rng.randint(1, 25)):
                    values = []
                    for _ in range(6):
                        if rng.random() < 0.1:
                            values.append(None)
                        elif rng.random() < 0.05:
                            values.append([1, 2])
                        else:
                            values.append([rng.choice(scalars), rng.choice(scalars), rng.choice(scalars)])
                    payload = json.dumps({"version": 1, "values": values}, allow_nan=True)
                    stamp = f"2026-01-01T00:00:{step:02d}+00:00"
                    indices = rng.choice([None, {0, 2, 5}, [1, 3]])
                    try:
                        _legacy_add(extrema, reference, stamp, payload, indices)
                        outcome_ref = "ok"
                    except HistoryIncomplete:
                        outcome_ref = "incomplete"
                    try:
                        extrema._add(optimised, stamp, payload, indices, numbers)
                        outcome_opt = "ok"
                    except HistoryIncomplete:
                        outcome_opt = "incomplete"
                    self.assertEqual(outcome_ref, outcome_opt)
                    if outcome_ref != "ok":
                        break
                self.assertEqual(
                    json.dumps(reference, allow_nan=True), json.dumps(optimised, allow_nan=True)
                )


def _store_with_history(directory, rows=6000, step=2):
    store = DachsStore(Path(directory) / "dachs-web.db")
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=rows * step + 10)
    series = len(HISTORY_SERIES)
    rng = random.Random(5)
    batch = []
    for i in range(rows):
        values = []
        for k in range(series):
            value = 40 + 20 * math.sin(i / 50 + k) + rng.random()
            values.append([str(int(value * 10)), f"{value:.1f}", 0.1])
        batch.append(((start + timedelta(seconds=i * step)).isoformat(),
                      json.dumps({"version": 1, "values": values}, separators=(",", ":"))))
    with store.database() as db:
        db.executemany("INSERT INTO history_samples(recorded_at,sample_json) VALUES(?,?)", batch)
    while not store.history_extrema.ensure(max_rows=20000, max_seconds=10).complete:
        pass
    return store, start, rows * step


class HttpFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        init_users(self.directory.name, "AdminPasswort123", "GastPasswort123")
        self.app = DachsWebApp(data_dir=self.directory.name)
        expires = time.time() + 3600
        self.app.sessions["admin-token"] = ("admin", "admin", expires, time.time_ns())
        self.app.sessions["guest-token"] = ("gast", "guest", expires, time.time_ns())
        self.server = DachsHTTPServer(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def get(self, path, *, cookie=None, bearer=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        headers = {}
        if cookie:
            headers["Cookie"] = f"open_dachs_session={cookie}"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, body


class HistoryBatchCacheHttpTests(HttpFixture):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.cache = self.app.store.history_batch_cache
        self.cache._clock = self.clock
        # Real data: >4096 samples so the summary (sidecar) path is exercised.
        directory = Path(self.directory.name)
        self.app.store.path.parent.mkdir(parents=True, exist_ok=True)
        _store, self.start, self.span = _store_with_history_into(self.app.store)
        self.sid, _title, self.block, self.key, *_ = HISTORY_SERIES[3]
        self.series = json.dumps([{"id": self.sid, "block": self.block, "key": self.key}])
        self.calls = []
        real = self.app.store.measurements_batch

        def counting(*args, **kwargs):
            self.calls.append(args[1:3])
            return real(*args, **kwargs)

        patcher = mock.patch.object(self.app.store, "measurements_batch", side_effect=counting)
        patcher.start()
        self.addCleanup(patcher.stop)

    def path(self, **overrides):
        params = {"hours": 24, "limit": 600, "series": self.series}
        params.update(overrides)
        return "/api/history-batch?" + urlencode(params)

    def test_cached_response_is_byte_identical_and_computed_once(self):
        first = self.get(self.path(), cookie="admin-token")
        second = self.get(self.path(), cookie="admin-token")
        self.assertEqual(first[0], 200)
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 1)
        payload = json.loads(first[1])
        self.assertTrue(payload["series"][self.sid])

    def test_points_equal_uncached_store_result(self):
        status, body = self.get(self.path(), cookie="admin-token")
        payload = json.loads(body)
        start = datetime.fromisoformat(payload["from"])
        end = datetime.fromisoformat(payload["to"])
        direct = self.app.store.measurements_batch([(self.sid, self.block, self.key)], start, end, 600)
        self.assertEqual(payload["series"][self.sid], json.loads(json.dumps(direct[self.sid])))

    def test_entry_expires_after_ttl_and_recomputes_identical_points(self):
        first = self.get(self.path(hours=1), cookie="admin-token")
        self.clock.advance(4.0)
        self.get(self.path(hours=1), cookie="admin-token")
        self.assertEqual(len(self.calls), 1)
        self.clock.advance(1.5)  # 1 h window: TTL stays at the 5 s floor
        third = self.get(self.path(hours=1), cookie="admin-token")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads(first[1])["series"].keys(), json.loads(third[1])["series"].keys())

    def test_long_windows_get_a_longer_but_capped_ttl(self):
        self.get(self.path(hours=720), cookie="admin-token")
        self.clock.advance(59.0)  # 720 h / 1000 px = 2592 s -> capped at 60 s
        self.get(self.path(hours=720), cookie="admin-token")
        self.assertEqual(len(self.calls), 1)
        self.clock.advance(2.0)
        self.get(self.path(hours=720), cookie="admin-token")
        self.assertEqual(len(self.calls), 2)

    def test_roles_never_share_cache_entries(self):
        self.get(self.path(), cookie="admin-token")
        status, _body = self.get(self.path(), cookie="guest-token")
        self.assertEqual(status, 200)
        self.assertEqual(len(self.calls), 2)
        self.get(self.path(), cookie="guest-token")
        self.get(self.path(), cookie="admin-token")
        self.assertEqual(len(self.calls), 2)

    def test_unauthenticated_or_invalid_requests_are_not_served_from_cache(self):
        self.get(self.path(), cookie="admin-token")
        self.assertEqual(self.get(self.path())[0], 401)
        self.assertEqual(self.get(self.path(), cookie="expired")[0], 401)
        self.assertEqual(self.get(self.path(series="[]"), cookie="admin-token")[0], 400)

    def test_window_series_and_limit_are_part_of_the_key(self):
        self.get(self.path(), cookie="admin-token")
        self.get(self.path(limit=500), cookie="admin-token")
        self.get(self.path(hours=12), cookie="admin-token")
        other = HISTORY_SERIES[4]
        series = json.dumps([{"id": other[0], "block": other[2], "key": other[3]}])
        self.get(self.path(series=series), cookie="admin-token")
        self.assertEqual(len(self.calls), 4)

    def test_explicit_range_is_cached_by_normalised_bounds(self):
        end = self.start + timedelta(seconds=self.span // 2)
        params = {"from": (self.start).isoformat(), "to": end.isoformat()}
        a = self.get(self.path(**params), cookie="admin-token")
        b = self.get(self.path(**params), cookie="admin-token")
        self.assertEqual(a, b)
        self.assertEqual(len(self.calls), 1)

    def test_errors_are_not_cached(self):
        from open_dachs_manager.history_extrema import HistoryBusy

        real = self.app.store.measurements_batch.side_effect
        state = {"n": 0}

        def flaky(*args, **kwargs):
            state["n"] += 1
            if state["n"] == 1:
                raise HistoryBusy("busy")
            return real(*args, **kwargs)

        self.app.store.measurements_batch.side_effect = flaky
        self.assertEqual(self.get(self.path(), cookie="admin-token")[0], 503)
        self.assertEqual(self.get(self.path(), cookie="admin-token")[0], 200)
        self.assertEqual(state["n"], 2)

    def test_concurrent_identical_requests_share_one_computation(self):
        gate = threading.Event()
        real = self.app.store.measurements_batch.side_effect

        def slow(*args, **kwargs):
            gate.wait(5)
            return real(*args, **kwargs)

        self.app.store.measurements_batch.side_effect = slow
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(self.get(self.path(), cookie="admin-token")))
            for _ in range(5)
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        gate.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual([status for status, _ in results], [200] * 5)
        self.assertEqual(len({body for _, body in results}), 1)
        self.assertEqual(len(self.calls), 1)


def _store_with_history_into(store, rows=6000, step=2):
    """Fill an existing store (same data as _store_with_history)."""
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=rows * step + 10)
    rng = random.Random(5)
    batch = []
    for i in range(rows):
        values = []
        for k in range(len(HISTORY_SERIES)):
            value = 40 + 20 * math.sin(i / 50 + k) + rng.random()
            values.append([str(int(value * 10)), f"{value:.1f}", 0.1])
        batch.append(((start + timedelta(seconds=i * step)).isoformat(),
                      json.dumps({"version": 1, "values": values}, separators=(",", ":"))))
    with store.database() as db:
        db.executemany("INSERT INTO history_samples(recorded_at,sample_json) VALUES(?,?)", batch)
    while not store.history_extrema.ensure(max_rows=20000, max_seconds=10).complete:
        pass
    return store, start, rows * step


class ApiTokenCacheTests(HttpFixture):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.app.store.api_auth_cache._clock = self.clock
        created = self.app.store.create_api_token("admin", "EDOMI perf", ["read"])
        self.token, self.token_id = created["token"], created["id"]

    def count_lookups(self):
        counter = {"n": 0}
        real = self.app.store.authenticate_api_token

        def counting(secret):
            counter["n"] += 1
            return real(secret)

        patcher = mock.patch.object(self.app.store, "authenticate_api_token", side_effect=counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return counter

    def test_success_is_cached_failure_is_not(self):
        counter = self.count_lookups()
        for _ in range(3):
            self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        self.assertEqual(counter["n"], 1)
        for _ in range(3):
            self.assertEqual(self.get("/api/v1/live", bearer="odm_wrong")[0], 401)
        self.assertEqual(counter["n"], 4)
        self.assertEqual(self.get("/api/v1/live")[0], 401)

    def test_scope_check_still_applies_to_cached_principal(self):
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        status, _body = self.get("/api/v1/history?block=24&key=x&hours=1", bearer=self.token)
        self.assertEqual(status, 403)  # token only has "read"

    def test_in_process_revocation_is_immediate(self):
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        self.app.store.update_api_token(self.token_id, scopes=["read"], enabled=False)
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 401)
        self.app.store.update_api_token(self.token_id, scopes=["read"], enabled=True)
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        self.app.store.delete_api_token(self.token_id)
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 401)

    def test_owner_role_change_and_deletion_are_immediate(self):
        self.app.create_user("second", "PasswordSecond123", "admin")
        secret = self.app.store.create_api_token("second", "second token", ["read"])["token"]
        self.assertEqual(self.get("/api/v1/live", bearer=secret)[0], 200)
        self.app.update_user("admin", "second", {"role": "guest"})
        self.assertEqual(self.get("/api/v1/live", bearer=secret)[0], 401)

    def test_out_of_process_revocation_wins_after_ttl(self):
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        with sqlite3.connect(self.app.store.path) as db:
            db.execute("UPDATE api_tokens SET enabled=0")
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)  # within TTL
        self.clock.advance(5.1)
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 401)

    def test_cached_principal_cannot_be_poisoned_by_callers(self):
        first = self.app.authenticate_api_token(self.token)
        first["scopes"].append("write")
        first["name"] = "hacked"
        second = self.app.authenticate_api_token(self.token)
        self.assertEqual(second["scopes"], ["read"])
        self.assertEqual(second["name"], "EDOMI perf")

    def test_authentication_does_not_wait_for_the_store_writer_lock(self):
        held = threading.Event()
        release = threading.Event()

        def hold():
            with self.app.store.lock:
                held.set()
                release.wait(10)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(held.wait(5))
        try:
            started = time.monotonic()
            status, _body = self.get("/api/v1/live", bearer=self.token)
            elapsed = time.monotonic() - started
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(status, 200)
        self.assertLess(elapsed, 2.0)

    def test_last_used_is_still_recorded_when_the_lock_is_free(self):
        self.assertIsNone(self.app.store.api_tokens()[0]["last_used_at"])
        self.assertEqual(self.get("/api/v1/live", bearer=self.token)[0], 200)
        self.assertIsNotNone(self.app.store.api_tokens()[0]["last_used_at"])


class CompactionLockTests(unittest.TestCase):
    def _seed(self, store, buckets=4, per_bucket=30):
        now = datetime.now(timezone.utc)
        base = (now - timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
        with store.database() as db:
            for series in (1, 2):
                db.execute(
                    "INSERT INTO adaptive_series(id,block,field_key,label,unit,value_type) VALUES(?,?,?,?,?,?)",
                    (series, 24, f"K{series}", "L", "C", "float"),
                )
            rows = []
            for index in range(buckets * per_bucket):
                at = base + timedelta(seconds=(index // per_bucket) * 900 + index % per_bucket)
                blob = zlib.compress(json.dumps(
                    {"version": 1, "values": [[1, "1", float(index)], [2, "2", float(index % 7)]]},
                    separators=(",", ":")).encode())
                rows.append((at.isoformat(), 0.0, 0, blob))
            db.executemany("INSERT INTO adaptive_raw_samples VALUES(?,?,?,?)", rows)
        return base

    def test_lock_is_released_between_buckets_and_result_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "dachs-web.db")
            base = self._seed(store)

            class CountingLock:
                def __init__(self):
                    self.inner = threading.Lock()
                    self.acquisitions = 0

                def __enter__(self):
                    self.inner.acquire()
                    self.acquisitions += 1

                def __exit__(self, *exc):
                    self.inner.release()

            store.lock = CountingLock()
            result = store.compact_adaptive_history()
            self.assertEqual(result["compacted_buckets"], 4)
            self.assertEqual(result["compacted_rows"], 120)
            # one acquisition per bucket + one for retention cleanup
            self.assertEqual(store.lock.acquisitions, 5)
            with store.database() as db:
                remaining = db.execute("SELECT COUNT(*) FROM adaptive_raw_samples").fetchone()[0]
                rollups = db.execute(
                    "SELECT bucket_start,source_count FROM adaptive_rollups ORDER BY bucket_start"
                ).fetchall()
            self.assertEqual(remaining, 0)
            self.assertEqual([row[1] for row in rollups], [30] * 4)
            self.assertEqual(rollups[0][0], base.isoformat())


class MigrationIdempotenceTests(unittest.TestCase):
    def test_reopening_does_not_change_schema_and_history_queries_use_indexes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dachs-web.db"
            DachsStore(path)
            def schema():
                with sqlite3.connect(path) as db:
                    return sorted(db.execute("SELECT type,name,sql FROM sqlite_master").fetchall())
            first = schema()
            DachsStore(path)
            DachsStore(path)
            self.assertEqual(first, schema())
            with sqlite3.connect(path) as db:
                for query in (
                    "SELECT 1 FROM history_samples WHERE recorded_at>=? AND recorded_at<=? ORDER BY recorded_at LIMIT 1 OFFSET 4096",
                    "SELECT recorded_at,sample_json FROM history_samples WHERE recorded_at>=? AND recorded_at<? AND recorded_at<=? ORDER BY recorded_at LIMIT 5",
                    "SELECT id FROM api_tokens WHERE token_hash=?",
                    "SELECT recorded_at,status FROM motor_status_points WHERE recorded_at>=? AND recorded_at<=? ORDER BY recorded_at",
                ):
                    params = ("a", "b", "c")[: query.count("?")]
                    plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query, params))
                    self.assertIn("USING", plan, plan)
                    self.assertNotIn("SCAN", plan, plan)


if __name__ == "__main__":
    unittest.main()

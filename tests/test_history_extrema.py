"""Hardware-free exactness, recovery and admission tests for the sidecar."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import math
import os
import time
import resource
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from open_dachs_manager.history_extrema import (
    HistoryExtrema, HistoryIncomplete, HistoryBusy, HistoryCancelled,
)


SERIES = tuple((f's{i}', f'Label {i}', 24, f'key{i}', 'C', '#000') for i in range(3))
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
TARGETS = [(f'r{i}', 24, f'key{i}') for i in range(3)]


@contextmanager
def connection(path, **kwargs):
    db = sqlite3.connect(path, **kwargs)
    try:
        with db:
            yield db
    finally:
        db.close()


class HistoryExtremaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'source.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE history_samples (recorded_at TEXT PRIMARY KEY, sample_json TEXT NOT NULL)')
        self.index = HistoryExtrema(self.path, SERIES, leaf_seconds=4, levels=20)

    def insert(self, seconds, values=None, db=None):
        stamp = (START + timedelta(seconds=seconds)).isoformat()
        values = values if values is not None else [[f'raw-{i}-{seconds}', seconds % (i + 5), i + .25] for i in range(3)]
        (db or self.db).execute('INSERT OR REPLACE INTO history_samples VALUES(?,?)', (stamp, json.dumps({'version': 1, 'values': values})))

    def populate(self, count=1000):
        rng = random.Random(947)
        for n in range(count):
            self.insert(n * .33, [[str(n), rng.choice([None, 'bad', 'nan', 'inf', -4, 0, 0, 3, rng.random()]), n / 10] if rng.random() > .2 else None for _ in SERIES])
        self.db.commit()

    def finish(self, index=None, max_rows=100):
        index = index or self.index
        for _ in range(1000):
            progress = index.ensure(max_rows=max_rows, max_seconds=5)
            self.assertLessEqual(progress.processed, max_rows)
            if progress.complete:
                return progress
        self.fail('backfill did not complete')

    def truth(self, start, end, limit, targets=TARGETS):
        # Independent ground truth: collect complete buckets, then calculate
        # extrema/endpoints without the accelerator's streaming merge.
        buckets = max(1, min(2000, max(1, limit)) // 4)
        width = (end - start).total_seconds() / buckets
        groups = [[[] for _ in range(buckets)] for _ in SERIES]
        for stamp, payload in self.db.execute('SELECT recorded_at,sample_json FROM history_samples WHERE recorded_at>=? AND recorded_at<=? ORDER BY recorded_at', (start.isoformat(), end.isoformat())):
            values = json.loads(payload)['values']
            bucket = min(buckets - 1, int((datetime.fromisoformat(stamp) - start).total_seconds() / width))
            for i, value in enumerate(values):
                if isinstance(value, list) and len(value) == 3:
                    groups[i][bucket].append([stamp, *value])
        output = {}
        for name, block, key in targets:
            i = next((i for i, s in enumerate(SERIES) if (s[2], s[3]) == (block, key)), None)
            if i is None:
                continue
            selected = {}
            for group in groups[i]:
                if not group:
                    continue
                numeric = []
                for item in group:
                    try:
                        value = float(item[2])
                        if math.isfinite(value):
                            numeric.append((value, item))
                    except (ValueError, TypeError):
                        pass
                chosen = [group[0], group[-1]]
                if numeric:
                    chosen.extend([min(numeric, key=lambda item: item[0])[1], max(numeric, key=lambda item: item[0])[1]])
                selected.update({item[0]: item for item in chosen})
            items = [selected[stamp] for stamp in sorted(selected)]
            if len(items) > limit and limit < 4:
                items = [items[0], items[-1]][:limit]
            output[name] = [dict(recorded_at=stamp, block=block, field_key=key, label=SERIES[i][1], raw=raw, value=value, unit=SERIES[i][4], rtt_ms=rtt, series_id=SERIES[i][0]) for stamp, raw, value, rtt in items]
        return output

    def assertQuery(self, start=START, end=None, limit=100):
        end = end or START + timedelta(seconds=400)
        self.assertEqual(self.index.query(self.db, start, end, limit, TARGETS), self.truth(start, end, limit))

    def test_random_arbitrary_edges_and_bucket_extrema_match_stream(self):
        self.populate()
        self.finish()
        rng = random.Random(213)
        for _ in range(25):
            left = rng.random() * 200
            right = left + rng.random() * 140
            self.assertQuery(START + timedelta(seconds=left), START + timedelta(seconds=right), rng.choice([1, 2, 3, 4, 7, 16, 87, 200, 2000]))
        self.assertQuery()
        self.assertQuery(START - timedelta(days=1), START + timedelta(days=5), 2000)

    def test_original_triples_ties_nulls_and_sparse_endpoints(self):
        for i in range(120):
            self.insert(i, [[str(i), 'nan' if i < 10 else ('5' if i % 2 else None), i * .01], None, ['raw', 'inf' if i % 2 else 'bad', i]])
        self.db.commit()
        self.finish()
        for limit in [4, 8, 32, 100, 2000]:
            self.assertQuery(START + timedelta(seconds=.1), START + timedelta(seconds=119), limit)

    def test_microsecond_bucket_edges_are_exact(self):
        for micro in range(200):
            self.insert(micro / 1000000)
        self.db.commit()
        self.finish()
        for limit in [4, 12, 28, 60, 100, 2000]:
            self.assertQuery(START, START + timedelta(microseconds=199), limit)

    def test_incomplete_is_explicit_and_constructor_does_no_io(self):
        self.assertFalse(self.index.sidecar.exists())
        self.populate()
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        index = HistoryExtrema(self.path, SERIES, max_tail_rows=2, leaf_seconds=4, levels=20)
        progress = index.ensure(max_rows=10)
        self.assertEqual(progress.processed, 10)
        self.assertFalse(progress.complete)
        with self.assertRaises(HistoryIncomplete):
            index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish(index)
        self.assertQuery()

    def test_reopen_resume_and_small_append_tail(self):
        self.populate()
        self.index.ensure(max_rows=20)
        self.index = HistoryExtrema(self.path, SERIES, leaf_seconds=4, levels=20)
        self.finish()
        for n in range(10):
            self.insert(350 + n, [['raw', -999 if n == 7 else 999, .1], None, None])
        self.db.commit()
        self.assertQuery()
        self.finish()
        self.assertQuery()

    def test_cancelled_chunk_rolls_back_watermark_and_nodes(self):
        self.populate()
        self.index.ensure(max_rows=20)
        with connection(self.index.sidecar) as cache:
            before_meta = cache.execute('SELECT * FROM meta').fetchall()
            before_nodes = cache.execute('SELECT * FROM nodes ORDER BY level,slot').fetchall()
        calls = 0
        def cancel():
            nonlocal calls
            calls += 1
            return calls > 45  # after raw ingestion, during pyramid propagation
        with self.assertRaises(HistoryCancelled):
            self.index.ensure(max_rows=30, cancel=cancel)
        with connection(self.index.sidecar) as cache:
            self.assertEqual(before_meta, cache.execute('SELECT * FROM meta').fetchall())
            self.assertEqual(before_nodes, cache.execute('SELECT * FROM nodes ORDER BY level,slot').fetchall())
            self.assertEqual(cache.execute('PRAGMA quick_check').fetchone()[0], 'ok')
        self.finish()
        self.assertQuery()

    def test_concurrent_builders_and_queries_see_committed_tree(self):
        self.populate()
        self.finish()
        with connection(self.index.sidecar, timeout=0) as cache:
            cache.execute('BEGIN IMMEDIATE')
            with self.assertRaises(HistoryBusy):
                self.index.ensure()
            self.assertQuery()
            cache.rollback()
        # Source append during the builder's read snapshot is picked up next
        # time, never accidentally certified by its earlier max-rowid.
        appended = False
        def append_once():
            nonlocal appended
            if not appended:
                with connection(self.path) as writer:
                    self.insert(360, db=writer)
                appended = True
            return False
        self.index.ensure(cancel=append_once)
        self.finish()
        self.assertQuery()

    def test_append_while_builder_is_processing_snapshot(self):
        self.populate()
        calls = 0
        def append():
            nonlocal calls
            calls += 1
            if calls == 10:
                with connection(self.path) as writer:
                    self.insert(360, db=writer)
            return False
        progress = self.index.ensure(max_rows=1000, max_seconds=10, cancel=append)
        self.assertTrue(progress.complete)  # complete for that read snapshot
        self.assertEqual(progress.watermark, 1000)
        self.assertQuery()  # exact new tail, not missing latest sample
        self.finish()
        self.assertQuery()

    def test_prefix_retention_inside_leaf_never_returns_stale_extrema(self):
        self.populate()
        self.finish()
        for cutoff in [9.7, 35.2, 100.1, 322.3]:
            self.db.execute('DELETE FROM history_samples WHERE recorded_at<?', ((START + timedelta(seconds=cutoff)).isoformat(),))
            self.db.commit()
            self.assertQuery()  # before cleanup is also exact
            self.finish()
            self.assertQuery()

    def test_empty_retention_and_rowid_reuse_resets_safely(self):
        self.populate(50)
        self.finish()
        self.db.execute('DELETE FROM history_samples')
        self.db.commit()
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish()
        self.assertQuery()
        self.insert(200)
        self.db.commit()
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish()
        self.assertQuery()

    def test_replacement_file_and_generation_invalidate(self):
        self.populate(20)
        self.finish()
        other = self.path.with_name('replacement.sqlite3')
        with connection(other) as db:
            db.execute('CREATE TABLE history_samples (recorded_at TEXT PRIMARY KEY,sample_json TEXT NOT NULL)')
            self.insert(200, db=db)
        self.db.close()
        other.replace(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish()
        self.assertQuery()
        index = HistoryExtrema(self.path, SERIES, generation='restore-2')
        with self.assertRaises(HistoryIncomplete):
            index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish(index)

    def test_historical_insert_or_replace_is_not_silently_omitted(self):
        self.populate(50)
        self.finish()
        self.insert(3.3, [['changed', -100000, 1], None, None])
        self.db.commit()
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish()
        self.assertQuery()
        rebuilt = HistoryExtrema(self.path, SERIES, generation="changed", leaf_seconds=4, levels=20)
        self.finish(rebuilt)
        result = rebuilt.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.assertTrue(any(row["value"] == -100000 for row in result["r0"]))

    def test_rebuild_prefix_retention_rowid_reuse_keeps_new_extreme(self):
        for n in range(400):
            self.insert(n, [[str(n), -999 if n == 20 else 0, 1], None, None])
        self.db.commit(); self.finish()
        self.insert(5, [["replace", 0, 1], None, None]); self.db.commit()
        self.index.ensure(max_rows=30)
        self.index.ensure(max_rows=30)
        self.db.execute("DELETE FROM history_samples WHERE recorded_at<?", ((START+timedelta(seconds=10)).isoformat(),))
        self.insert(20, [["new", 999, 1], None, None]); self.db.commit()
        self.finish(max_rows=30)
        result=self.index.query(self.db,START,START+timedelta(seconds=399),4,TARGETS)
        self.assertEqual([x["value"] for x in result["r0"]],[0,999,0])
        self.assertQuery(START,START+timedelta(seconds=399),4)

    def test_bounded_admission_raw_work_and_cancellation(self):
        self.populate()
        self.finish()
        self.index._readers.acquire()
        self.index._readers.acquire()
        with self.assertRaises(HistoryBusy):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.index._readers.release()
        self.index._readers.release()
        with self.assertRaises(HistoryCancelled):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS, cancel=lambda: True)
        self.index.max_raw_rows = 1
        with self.assertRaises(HistoryCancelled):
            self.index.query(self.db, START + timedelta(seconds=.1), START + timedelta(seconds=200), 100, TARGETS)
        self.index.max_raw_rows = 100000
        self.assertQuery()

    def test_query_preserves_existing_transaction_and_row_factory(self):
        self.populate(100)
        self.finish()
        self.db.row_factory = sqlite3.Row
        self.db.execute('BEGIN')
        self.assertQuery()
        self.assertTrue(self.db.in_transaction)
        self.assertIs(self.db.row_factory, sqlite3.Row)
        self.db.rollback()
        self.assertQuery()
        self.assertFalse(self.db.in_transaction)

    def test_query_does_not_write_or_scan_all_source_rows(self):
        for n in range(10000):
            self.insert(n)
        self.db.commit()
        self.finish(max_rows=1000)
        statements = []
        self.db.set_trace_callback(statements.append)
        before = self.db.total_changes
        self.assertQuery(START, START + timedelta(seconds=9999), 100)
        self.assertEqual(self.db.total_changes, before)
        self.assertFalse(any(s.startswith(('INSERT', 'UPDATE', 'DELETE', 'CREATE')) for s in statements))
        # Query now owns a fresh identity-checked connection; caller snapshot
        # remains completely untouched (including after file replacement).
        self.assertFalse(any(s.startswith("BEGIN") for s in statements))


    def test_single_sample_spikes_inside_summarized_interiors_survive(self):
        for n in range(3000):
            value = -100000 if n == 1537 else 100000 if n == 2323 else 0
            self.insert(n, [[str(n), value, n / 10], None, None])
        self.db.commit()
        self.finish(max_rows=1000)
        output = self.index.query(self.db, START, START + timedelta(seconds=2999), 4, TARGETS)
        self.assertEqual([item['value'] for item in output['r0']], [0, -100000, 100000, 0])
        self.assertQuery(START, START + timedelta(seconds=2999), 4)

    def test_real_nan_infinity_and_null_values_preserve_payload(self):
        values = [float('nan'), float('inf'), float('-inf'), None, -2, 6]
        for n in range(60):
            self.insert(n, [[str(n), values[n % len(values)], None], None, None])
        self.db.commit()
        self.finish()
        actual = self.index.query(self.db, START, START + timedelta(seconds=59), 8, TARGETS)
        expected = self.truth(START, START + timedelta(seconds=59), 8)
        self.assertEqual(json.dumps(actual, sort_keys=True), json.dumps(expected, sort_keys=True))

    def test_process_death_during_transaction_recovers_previous_tree(self):
        self.populate()
        self.index.ensure(max_rows=20)
        with connection(self.index.sidecar) as cache:
            before = cache.execute('SELECT data FROM meta').fetchone()
            nodes = cache.execute('SELECT level,slot,data FROM nodes ORDER BY level,slot').fetchall()
        code = """
import os
from pathlib import Path
from open_dachs_manager.history_extrema import HistoryExtrema
series = tuple((f's{i}', f'Label {i}', 24, f'key{i}', 'C', '#000') for i in range(3))
index = HistoryExtrema(Path(__import__('sys').argv[1]), series, leaf_seconds=4, levels=20)
calls = 0
def interrupted():
    global calls
    calls += 1
    if calls == 45:
        os._exit(73)
    return False
index.ensure(max_rows=30, cancel=interrupted)
"""
        result = subprocess.run([sys.executable, '-c', code, str(self.path)], timeout=20, capture_output=True)
        self.assertEqual(result.returncode, 73, result.stderr)
        with connection(self.index.sidecar) as cache:
            self.assertEqual(cache.execute('SELECT data FROM meta').fetchone(), before)
            self.assertEqual(cache.execute('SELECT level,slot,data FROM nodes ORDER BY level,slot').fetchall(), nodes)
            self.assertEqual(cache.execute('PRAGMA quick_check').fetchone()[0], 'ok')
        self.finish()
        self.assertQuery()

    def test_sample_memory_bounds_fail_explicitly(self):
        self.insert(1, [['x' * 257, 1, 1], None, None])
        self.db.commit()
        with self.assertRaises(HistoryIncomplete):
            self.index.ensure()

    def test_old_source_snapshot_rejects_new_retention_tree(self):
        self.populate()
        self.finish()
        self.db.execute('BEGIN')
        self.db.execute('SELECT count(*) FROM history_samples').fetchone()
        with connection(self.path) as writer:
            writer.execute('DELETE FROM history_samples WHERE recorded_at<?', ((START + timedelta(seconds=200)).isoformat(),))
        self.finish()
        result = self.index.query(self.db, START, START + timedelta(seconds=400), 100, TARGETS)
        self.assertTrue(self.db.in_transaction)
        for rows in result.values():
            self.assertTrue(all(row["recorded_at"] >= (START + timedelta(seconds=200)).isoformat() for row in rows))
        self.db.rollback()
        self.assertQuery()

    def test_series_mapping_change_invalidates_existing_sidecar(self):
        self.populate(30)
        self.finish()
        alternate = HistoryExtrema(self.path, tuple(reversed(SERIES)), leaf_seconds=4, levels=20)
        with self.assertRaises(HistoryIncomplete):
            alternate.query(self.db, START, START + timedelta(days=1), 100, TARGETS)
        self.finish(alternate)
        with self.assertRaises(HistoryIncomplete):
            self.index.query(self.db, START, START + timedelta(days=1), 100, TARGETS)

    def test_missing_series_and_duplicate_targets(self):
        self.populate(30)
        self.finish()
        targets = [('a', 24, 'key0'), ('b', 24, 'key0'), ('unknown', 90, 'missing')]
        actual = self.index.query(self.db, START, START + timedelta(days=1), 100, targets)
        self.assertEqual(actual['a'], actual['b'])
        self.assertNotIn('unknown', actual)
        self.assertEqual(actual, self.truth(START, START + timedelta(days=1), 100, targets))

    @unittest.skipUnless(os.environ.get('ODM_EXTREMA_BENCHMARK'), 'opt-in synthetic scale benchmark')
    def test_synthetic_thirty_day_warm_benchmark(self):
        series = tuple((f's{i}', f'Label{i}', 24, f'key{i}', 'C', '') for i in range(24))
        index = HistoryExtrema(self.path, series)
        n = int(os.environ.get('ODM_EXTREMA_BENCHMARK_ROWS', '100000'))
        seconds = 30 * 86400
        for row in range(n):
            values = [[str((row * (i + 7)) % 2000), ((row * (i + 7)) % 2000) / 10, 12.5] for i in range(24)]
            self.insert(row * seconds / n, values)
        self.db.commit()
        started = time.monotonic()
        chunks = 0
        while True:
            progress = index.ensure(max_rows=4096, max_seconds=1)
            chunks += 1
            if progress.complete:
                break
        print('BENCH build', n, 'rows', chunks, 'chunks', round(time.monotonic() - started, 3), 'seconds', flush=True)
        for days in (1, 30):
            for size in (9, 16):
                end = START + timedelta(days=30)
                targets = [(f'r{i}', 24, f'key{i}') for i in range(size)]
                started = time.monotonic()
                output = index.query(self.db, end - timedelta(days=days), end, 2000, targets)
                elapsed = time.monotonic() - started
                print('BENCH query', days, 'days', size, 'series', round(elapsed, 3), 'seconds', 'points', sum(map(len, output.values())), 'maxrssKiB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, 'sidecarBytes', index.sidecar.stat().st_size, flush=True)
                self.assertLess(elapsed, 2 if days == 1 else 5)


if __name__ == '__main__':
    unittest.main()

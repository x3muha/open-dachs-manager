"""Hardware-free sidecar admission and HTTP coverage integration."""
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from unittest import mock
from open_dachs_manager.web import DachsStore,HISTORY_SERIES
from open_dachs_manager.history_extrema import HistoryBusy,HistoryIncomplete,HistoryCancelled

class HistoryIntegrationTests(unittest.TestCase):
    def test_large_query_never_falls_back_to_full_raw_scan(self):
        with tempfile.TemporaryDirectory() as td:
            store=DachsStore(Path(td)/'history.db')
            start=datetime(2026,1,1,tzinfo=timezone.utc)
            series=HISTORY_SERIES[0];target=[(series[0],series[2],series[3])]
            with store.database() as db:
                db.executemany('insert into history_samples values(?,?)',[(
                    (start+timedelta(seconds=i)).isoformat(),json.dumps({'values':[[i,i%97,1]]})
                ) for i in range(5000)])
            with mock.patch.object(store,'_snapshot_measurements_batch_db',side_effect=AssertionError('unbounded raw fallback')):
                with self.assertRaises(HistoryIncomplete):store.measurements_batch(target,start,start+timedelta(seconds=5000),2000)
                while not store.history_extrema.ensure(max_rows=4096,max_seconds=5).complete:pass
                result=store.measurements_batch(target,start,start+timedelta(seconds=5000),2000)
                self.assertTrue(result[series[0]])
                self.assertLessEqual(len(result[series[0]]),2000)
            self.assertTrue(store.history_readers.acquire(False))
            self.assertTrue(store.history_readers.acquire(False))
            try:
                with self.assertRaises(HistoryBusy):store.measurements_batch(target,start,start+timedelta(seconds=5000),2000)
            finally:
                store.history_readers.release();store.history_readers.release()

    def test_small_exact_query_needs_no_summary(self):
        with tempfile.TemporaryDirectory() as td:
            store=DachsStore(Path(td)/'history.db');start=datetime(2026,1,1,tzinfo=timezone.utc)
            series=HISTORY_SERIES[0]
            with store.database() as db:
                db.execute('insert into history_samples values(?,?)',(start.isoformat(),json.dumps({'values':[[1,90,1]]})))
            with mock.patch.object(store.history_extrema,'query',side_effect=AssertionError('small query should be raw')):
                rows=store.measurements_between(series[2],series[3],start,start+timedelta(seconds=10),2000)
            self.assertEqual(rows[0]['value'],90)


    def test_http_incomplete_coverage_is_retryable_not_empty_success(self):
        import threading,http.client
        from urllib.parse import urlencode
        from open_dachs_manager.web import DachsWebApp,DachsHTTPServer,init_users
        with tempfile.TemporaryDirectory() as td:
            init_users(td,'AdminPasswort123','GastPasswort123')
            app=DachsWebApp(data_dir=td)
            server=DachsHTTPServer(('127.0.0.1',0),app,local_access=True)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                sid,title,block,key,*_=HISTORY_SERIES[0]
                params=urlencode({'hours':24,'series':json.dumps([{'id':sid,'block':block,'key':key}])})
                with mock.patch.object(app.store,'measurements_batch',side_effect=HistoryIncomplete('missing')):
                    conn=http.client.HTTPConnection(*server.server_address,timeout=5)
                    conn.request('GET','/api/history-batch?'+params)
                    response=conn.getresponse();body=json.loads(response.read());conn.close()
                self.assertEqual(response.status,503)
                self.assertEqual(response.getheader('Retry-After'),'5')
                self.assertFalse(body['history_complete'])
            finally:
                server.shutdown();server.server_close();thread.join(2)


    def test_cancelled_batch_does_not_read_or_acquire_persistent_slot(self):
        with tempfile.TemporaryDirectory() as td:
            store=DachsStore(Path(td)/'history.db');start=datetime(2026,1,1,tzinfo=timezone.utc)
            sid,title,block,key,*_=HISTORY_SERIES[0]
            with self.assertRaises(HistoryCancelled):
                store.measurements_batch([(sid,block,key)],start,start+timedelta(days=1),2000,cancel=lambda:True)
            self.assertTrue(store.history_readers.acquire(False));store.history_readers.release()


    def test_sidecar_alias_cannot_modify_source_schema(self):
        import os,sqlite3
        from open_dachs_manager.history_extrema import HistoryExtrema
        for hardlink in (False,True):
            with self.subTest(hardlink=hardlink),tempfile.TemporaryDirectory() as td:
                source=Path(td)/'source.db';store=DachsStore(source);side=Path(td)/'side.db'
                index=HistoryExtrema(source,HISTORY_SERIES,sidecar=side)
                if hardlink:os.link(source,side)
                else:side.symlink_to(source)
                with self.assertRaises(HistoryIncomplete):index.ensure()
                with store.database() as db:self.assertIsNone(db.execute("select name from sqlite_master where name='nodes'").fetchone())


    def test_raw_small_path_rejects_oversized_or_nested_values(self):
        for value in ('x'*257, {'unexpected':'nested'}, 'x'*70000):
            with self.subTest(kind=type(value).__name__),tempfile.TemporaryDirectory() as td:
                store=DachsStore(Path(td)/'history.db');start=datetime(2026,1,1,tzinfo=timezone.utc)
                sid,title,block,key,*_=HISTORY_SERIES[0]
                with store.database() as db:db.execute('insert into history_samples values(?,?)',(start.isoformat(),json.dumps({'values':[[value,1,1]]})))
                with self.assertRaises(HistoryIncomplete):store.measurements_batch([(sid,block,key)],start,start+timedelta(seconds=1),100)


    def test_public_source_open_lock_is_bounded_retryable(self):
        import sqlite3,time
        with tempfile.TemporaryDirectory() as td:
            store=DachsStore(Path(td)/'history.db');start=datetime(2026,1,1,tzinfo=timezone.utc)
            blocker=sqlite3.connect(store.path);blocker.execute('PRAGMA journal_mode=DELETE');blocker.execute('BEGIN EXCLUSIVE')
            sid,title,block,key,*_=HISTORY_SERIES[0];begin=time.monotonic()
            try:
                with self.assertRaises(HistoryBusy):store.measurements_batch([(sid,block,key)],start,start+timedelta(days=1),100)
                self.assertLess(time.monotonic()-begin,0.5)
            finally:blocker.rollback();blocker.close()

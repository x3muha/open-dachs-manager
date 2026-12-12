"""Status coverage is independent of extrema buckets and historical zoom edges."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from open_dachs_manager.web import DachsStore

START = datetime(2026, 1, 1, tzinfo=timezone.utc)

class RunningBandsHistoryTests(unittest.TestCase):
    def test_historical_zoom_is_intersection_of_full_timeline(self):
        for points in [[(0,35),(30,35)], [(0,35),(30,35),(300,35)], [(0,35),(30,35),(300,None),(330,35)]]:
            with self.subTest(points=points), tempfile.TemporaryDirectory() as directory:
                store = DachsStore(Path(directory)/'history.db')
                with store.database() as db:
                    db.executemany('INSERT INTO motor_status_points VALUES(?,?)',
                        [((START+timedelta(seconds=s)).isoformat(),v) for s,v in points])
                full=store.motor_status_segments(START,START+timedelta(seconds=360))
                for a,b in [(0,15),(15,40),(30,60),(60,90),(75,90),(60,120),(290,320),(300,330)]:
                    lo,hi=START+timedelta(seconds=a),START+timedelta(seconds=b)
                    expected=[]
                    for item in full:
                        x,y=max(lo,datetime.fromisoformat(item['from'])),min(hi,datetime.fromisoformat(item['to']))
                        if y>x: expected.append(dict(item,**{'from':x.isoformat(),'to':y.isoformat()}))
                    self.assertEqual(store.motor_status_segments(lo,hi),expected,(a,b))
                self.assertEqual(full[0]['to'],(START+timedelta(seconds=60)).isoformat())

    def test_window_predecessor_and_successor_preserve_confirmed_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            store=DachsStore(Path(directory)/'history.db')
            with store.database() as db:
                db.executemany('INSERT INTO motor_status_points VALUES(?,?)',
                    [((START+timedelta(seconds=s)).isoformat(),35) for s in (0,30,60,90)])
            lo,hi=START+timedelta(seconds=35),START+timedelta(seconds=55)
            self.assertEqual(store.motor_status_segments(lo,hi),[{'from':lo.isoformat(),'to':hi.isoformat(),'status':35}])

"""Offline fault injection: never runs host service or controller commands."""
import json
import contextlib
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
from test_update_helper import helper
from open_dachs_manager.updater import UpdateManager, UpdatePaths


@contextlib.contextmanager
def owned_by_root_in_test():
    """Unprivileged CI: report files of the test user as uid 0 so the helper's
    real ownership checks still run. No effect when the suite runs as root."""
    euid = os.geteuid()
    if euid == 0:
        yield
        return
    real_fstat, real_lstat = os.fstat, os.lstat
    extra = ("st_atime", "st_mtime", "st_ctime", "st_atime_ns", "st_mtime_ns", "st_ctime_ns")

    def as_root(info):
        if info.st_uid != euid:
            return info
        values = list(info[:10]); values[4] = 0
        return os.stat_result(values, {name: getattr(info, name) for name in extra})

    with mock.patch.object(helper.os, "fstat", lambda *a, **k: as_root(real_fstat(*a, **k))), \
            mock.patch.object(helper.os, "lstat", lambda *a, **k: as_root(real_lstat(*a, **k))):
        yield



class RecoveryTests(unittest.TestCase):
    def test_helper_quiesce_waits_for_actual_worker_lease(self):
        from open_dachs_manager.serial_worker import SerialWorkerServer, SerialWorkerSession
        from test_serial_worker import FakePhysicalSession
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "worker.sock"; physical = FakePhysicalSession()
            server = SerialWorkerServer(path, "/dev/fake", session_factory=lambda: physical)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            self.assertTrue(server.ready_event.wait(2))
            done = threading.Event(); results = []
            def drain():
                try:
                    results.append(helper.worker_control("quiesce", timeout=3))
                except Exception as exc:
                    results.append(exc)
                finally:
                    done.set()
            try:
                with mock.patch.object(helper, "SERIAL_SOCKET", path):
                    with SerialWorkerSession(path) as lease:
                        lease.read_block(20)
                        draining = threading.Thread(target=drain); draining.start()
                        self.assertFalse(done.wait(0.05))
                        self.assertTrue(physical.is_open)
                        lease.read_block(20)
                    self.assertTrue(done.wait(3)); draining.join()
                    self.assertIsInstance(results[0], dict)
                    self.assertTrue(results[0]["quiesced"])
                    self.assertFalse(physical.is_open)
                    self.assertFalse(helper.worker_control("resume", timeout=2)["quiesced"])
            finally:
                server.stop(); thread.join(3)

    def test_empty_crash_placeholder_rebuilt_failed_rename_preserves_old(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / "live.db"; target = root / ("a" * 32 + ".db")
            db = sqlite3.connect(source); db.execute("create table audit(value text)")
            db.execute("insert into audit values ('original')"); db.commit(); db.close()
            target.touch()
            with mock.patch.multiple(helper, DATABASE=source, BACKUPS=root), mock.patch.object(helper, "ensure_root_dir"), owned_by_root_in_test():
                helper.sqlite_backup("a" * 32); original = target.read_bytes()
                db = sqlite3.connect(source); db.execute("insert into audit values ('new')"); db.commit(); db.close()
                with mock.patch.object(helper.os, "replace", side_effect=OSError("power loss before rename")):
                    with self.assertRaises(OSError): helper.sqlite_backup("a" * 32)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse(list(root.glob(".a*")))
                helper.sqlite_backup("a" * 32)
                with contextlib.closing(sqlite3.connect(target)) as check:
                    self.assertEqual(check.execute("select count(*) from audit").fetchone()[0], 2)

    def test_empty_source_never_publishes_backup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / "empty.db"; source.touch()
            with mock.patch.multiple(helper, DATABASE=source, BACKUPS=root), mock.patch.object(helper, "ensure_root_dir"), owned_by_root_in_test():
                with self.assertRaisesRegex(helper.Failure, "backup-source-empty"): helper.sqlite_backup("b" * 32)
            self.assertFalse((root / ("b" * 32 + ".db")).exists())

    def test_configured_bind_and_serial_families(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "env"
            with mock.patch.object(helper, "CONFIG", config):
                for bind, expected in (("0.0.0.0", "127.0.0.1"), ("192.0.2.5", "192.0.2.5"), ("::", "[::1]"), ("::1", "[::1]")):
                    config.write_text("OPEN_DACHS_WEB_HOST=" + bind + chr(10) + "OPEN_DACHS_SERIAL_PORT=/dev/ttyACM0")
                    self.assertEqual(helper.configured_health_host(), expected)
                    self.assertEqual(helper.configured_runtime()[2], "/dev/ttyACM0")

    def test_rollback_does_not_require_adapter(self):
        with mock.patch.object(helper, "stop_for_rollback"), mock.patch.object(helper, "switch_link"), mock.patch.object(helper, "start_services"), mock.patch.object(helper, "installed_version", return_value="1.0.0"), mock.patch.object(helper, "health") as health, mock.patch.object(helper, "transition"):
            self.assertTrue(helper.rollback({}, Path("/unused"), Path("/previous"), helper.Failure("candidate")))
            health.assert_called_once_with("1.0.0", require_serial=False)

    def test_quiesce_failure_never_stops_services(self):
        with mock.patch.object(helper, "worker_control", side_effect=helper.Failure("busy")), mock.patch.object(helper, "run_checked") as run:
            with self.assertRaises(helper.Failure): helper.stop_services()
            run.assert_not_called()

    def test_rollback_only_bypasses_quiesce_for_definitively_inactive_worker(self):
        for state in ("inactive", "failed", "active", "activating", "unknown"):
            with self.subTest(state=state), mock.patch.object(helper.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=state)), mock.patch.object(helper, "run_checked") as stop, mock.patch.object(helper, "stop_services") as drain:
                helper.stop_for_rollback()
                self.assertEqual(stop.called, state in {"inactive", "failed"})
                self.assertEqual(drain.called, state not in {"inactive", "failed"})

    def test_quiesce_precedes_stop(self):
        events = []
        with mock.patch.object(helper, "worker_control", side_effect=lambda method: events.append(method)), mock.patch.object(helper, "run_checked", side_effect=lambda *a, **k: events.append("stop")):
            helper.stop_services()
        self.assertEqual(events, ["quiesce", "stop"])

    def test_real_unix_rpc_requires_explicit_safe_cleanup(self):
        for result in ({"quiesced": True, "cleanup_uncertain": False, "transport_uncertain": False}, {"quiesced": True, "cleanup_uncertain": False}, {"quiesced": True}, {"quiesced": True, "cleanup_uncertain": True}):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "worker.sock"; observed = []
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(str(path)); server.listen(1)
                    def serve():
                        conn, _ = server.accept()
                        with conn, conn.makefile("rb") as stream:
                            observed.append(json.loads(stream.readline()))
                            conn.sendall(json.dumps({"id": 1, "ok": True, "result": result}).encode() + bytes([10]))
                    thread = threading.Thread(target=serve); thread.start()
                    with mock.patch.object(helper, "SERIAL_SOCKET", path):
                        if result.get("cleanup_uncertain") is False and result.get("transport_uncertain") is False:
                            self.assertEqual(helper.worker_control("quiesce", timeout=2), result)
                        else:
                            with self.assertRaises(helper.Failure): helper.worker_control("quiesce", timeout=2)
                    thread.join(2)
                    self.assertEqual(observed[0]["method"], "quiesce")
                    self.assertIn("deadline", observed[0])

    def test_prune_paired_secrets_and_orphans_protect_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); releases = root / "releases"; releases.mkdir(); backups = root / "backups"; backups.mkdir(); evidence = root / "evidence"; evidence.mkdir()
            for number in range(7):
                request = f"{number:032x}"
                (backups / (request + "-files")).mkdir()
                (backups / (request + "-files") / "secret").write_text("private")
                if number != 1: (backups / (request + ".db")).write_bytes(b"db")
                for p in backups.glob(request + "*"): os.utime(p, (number + 1, number + 1))
            (evidence / "protected.json").write_text(json.dumps({"request_id": "0" * 32, "status": "recovery-required"}))
            with mock.patch.multiple(helper, RELEASES=releases, BACKUPS=backups, EVIDENCE=evidence), mock.patch.object(helper, "ensure_root_dir"), owned_by_root_in_test():
                helper.prune(releases / "old", releases / "current")
            self.assertTrue((backups / ("0" * 32 + "-files")).exists())
            for number in (1, 2): self.assertFalse(list(backups.glob(f"{number:032x}*")))
            for number in (3, 4, 5, 6): self.assertTrue((backups / (f"{number:032x}" + "-files")).exists())

    def test_foreign_logout_preserves_preview(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); manager = UpdateManager(root, "1.0.0", paths=UpdatePaths(root, root / "stage", root / "request", root / "key"))
            manager.preview = {"session_nonce": "owner"}
            manager.clear_preview(session_nonce="foreign"); self.assertIsNotNone(manager.preview)
            manager.clear_preview(session_nonce="owner"); self.assertIsNone(manager.preview)

class BackupTemporaryCleanupTests(unittest.TestCase):
    def test_only_canonical_root_private_temps_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            temp = root / ('.' + 'a' * 32 + '-abcdefgh.db')
            temp.write_bytes(b'partial')
            temp.chmod(0o600)
            final = root / ('a' * 32 + '.db'); final.write_bytes(b'backup')
            unrelated = root / '.other.db'; unrelated.write_bytes(b'keep')
            with mock.patch.object(helper, 'BACKUPS', root), mock.patch.object(helper, 'ensure_root_dir'), owned_by_root_in_test():
                helper.cleanup_crash_backup_temps()
            self.assertFalse(temp.exists())
            self.assertTrue(final.exists())
            self.assertTrue(unrelated.exists())


class PrivateBuildTests(unittest.TestCase):
    def test_private_build_keeps_identity_and_never_fetches_or_auto_stages(self):
        version = "1.8.21.dev20261126+hardening.pilot1"
        with tempfile.TemporaryDirectory() as td:
            fetch = mock.Mock(side_effect=AssertionError("network forbidden"))
            manager = UpdateManager(td, version, fetcher=fetch)
            manager.settings["automatic"] = True
            manager.state["available"] = {"compatible": True, "auto_eligible": True}
            with mock.patch.object(manager, "_stage", side_effect=AssertionError("stage forbidden")):
                manager._automatic_tick()
                status = manager.check(force=True)
            self.assertEqual(status["current_version"], version)
            self.assertIsNone(status["available"])
            self.assertIn("Private build", status["error"])
            fetch.assert_not_called()
        from open_dachs_manager.updater import parse_version, UpdateError
        with self.assertRaises(UpdateError):
            parse_version("v" + version)

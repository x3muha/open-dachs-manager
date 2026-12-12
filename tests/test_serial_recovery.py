"""Connection-loss recovery automaton: budget, eligibility, no-replay, USB stages.

Real loopback TCP (``tcp_fake_msr2``), real pyserial PTYs and fake sysfs/dev trees
under a temporary directory.  Injectable clock, sleeper-free backoff, ioctl double.
No hardware, no external network, nothing outside /tmp.
"""
import contextlib
import errno
import io
import json
import logging
import os
import select
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import open_dachs_manager.transport as transport
from open_dachs_manager import serial_worker
from open_dachs_manager.serial_reconnect import (
    HARD_MAX_PER_DAY, STATE_FILE_NAME, ReconnectBudget, parse_reconnect_limit,
)
from open_dachs_manager.serial_recover import (
    USBDEVFS_RESET, usb_reset_adapter, usb_reset_enabled, wait_for_device_node,
)
from open_dachs_manager.serial_worker import SerialWorkerServer, SerialWorkerSession
from open_dachs_manager.transport import (
    ConnectionLostDuringOperation, SerialSession, TransportError, encode_ack, encode_data, parse_frame,
)
from tcp_fake_msr2 import FakeMSR2Bridge
from test_serial_worker import FakePhysicalSession

PW = "7391"
AUTH = b"\x7e" + PW.encode() + b"\x03"
CLEANUP = b"\x7e" + PW.encode() + b"\x00"
GOOD_SNAPSHOT = {"complete": True, "service_code_raw": 0, "motor_status_raw": 1, "release_byte": 64,
                 "manual_mode": 0, "runtime_counter_seconds": 1234}


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = Clock()

    def budget(self, maximum=3):
        return ReconnectBudget(self.dir.name, maximum, clock=self.clock)

    def test_consume_until_empty_then_refuse(self):
        budget = self.budget()
        self.assertEqual(budget.snapshot()["remaining"], 3)
        for expected_left in (2, 1, 0):
            self.assertTrue(budget.try_consume("link_lost"))
            self.assertEqual(budget.snapshot()["remaining"], expected_left)
        self.assertFalse(budget.try_consume("link_lost"))
        self.assertEqual(budget.snapshot()["count"], 3)

    def test_sliding_window_not_calendar_day(self):
        budget = self.budget()
        for offset in (0, 3600, 7200):
            self.clock.now = 1_000_000.0 + offset
            self.assertTrue(budget.try_consume("timeout"))
        self.clock.now = 1_000_000.0 + 86399
        self.assertFalse(budget.try_consume("link_lost"))
        self.clock.now = 1_000_000.0 + 86400 + 1  # the first event fell out, the others did not
        self.assertEqual(budget.snapshot()["remaining"], 1)
        self.assertTrue(budget.try_consume("link_lost"))
        self.assertFalse(budget.try_consume("link_lost"))

    def test_state_survives_a_new_instance_and_is_private_and_free_of_addresses(self):
        self.assertTrue(self.budget().try_consume("link_lost"))
        self.assertEqual(self.budget().snapshot()["count"], 1)
        path = Path(self.dir.name) / STATE_FILE_NAME
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        data = json.loads(path.read_text())
        self.assertEqual(set(data), {"schema", "events"})
        self.assertEqual(set(data["events"][0]), {"at", "reason"})
        self.assertEqual([item.name for item in Path(self.dir.name).iterdir()], [STATE_FILE_NAME])

    def test_corrupt_or_foreign_state_fails_closed(self):
        path = Path(self.dir.name) / STATE_FILE_NAME
        bad = ["", "not json", "[]", "null", '{"schema":"x","events":[]}', '{"schema":"open-dachs-serial-reconnect/v1"}',
               '{"schema":"open-dachs-serial-reconnect/v1","events":{}}',
               '{"schema":"open-dachs-serial-reconnect/v1","events":[{"at":"1","reason":"link_lost"}]}',
               '{"schema":"open-dachs-serial-reconnect/v1","events":[{"at":1,"reason":"host=192.0.2.1"}]}',
               '{"schema":"open-dachs-serial-reconnect/v1","events":[1]}',
               '{"schema":"open-dachs-serial-reconnect/v1","events":[{"at":NaN,"reason":"timeout"}]}']
        for text in bad:
            with self.subTest(text=text):
                path.write_text(text)
                budget = self.budget()
                self.assertFalse(budget.try_consume("link_lost"))
                self.assertFalse(budget.snapshot()["usable"])
                self.assertEqual(budget.snapshot()["remaining"], 0)
                self.assertFalse(budget.usable())
                self.assertEqual(path.read_text(), text)  # never "repaired" silently
        path.write_bytes(b"\xff\xfe")
        self.assertFalse(self.budget().try_consume("link_lost"))

    def test_unwritable_directory_fails_closed(self):
        budget = ReconnectBudget(Path(self.dir.name) / "missing", 3, clock=self.clock)
        self.assertFalse(budget.try_consume("link_lost"))
        with mock.patch("open_dachs_manager.serial_reconnect.os.replace", side_effect=OSError("disk")):
            self.assertFalse(self.budget().try_consume("link_lost"))
        self.assertEqual(self.budget().snapshot()["count"], 0)
        self.assertEqual([item.name for item in Path(self.dir.name).iterdir()], [])  # temp file removed

    def test_disabled_budget_never_consumes(self):
        budget = self.budget(0)
        self.assertFalse(budget.enabled)
        self.assertFalse(budget.try_consume("link_lost"))
        self.assertFalse(budget.try_consume("not-a-category"))

    def test_limit_validation(self):
        for value, expected in (("0", 0), ("3", 3), (" 10 ", 10), (3, 3)):
            self.assertEqual(parse_reconnect_limit(value), expected)
        for value in ("11", "-1", "abc", "", "3.5", "٣", "1e1", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_reconnect_limit(value)
        self.assertEqual(HARD_MAX_PER_DAY, 10)

    def test_worker_parser_default_and_clean_error(self):
        args = serial_worker.build_parser().parse_args([])
        self.assertEqual(args.reconnect_max_per_day, 3)  # default for ALL transports
        with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY": "0"}):
            self.assertEqual(serial_worker.build_parser().parse_args([]).reconnect_max_per_day, 0)
        for bad in ("11", "x", "-2"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                serial_worker.build_parser().parse_args(["--reconnect-max-per-day", bad])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("Wiederverbindungs-Grenze", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
        with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_RECONNECT_MAX_PER_DAY": "99"}):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                serial_worker.build_parser().parse_args([])


class WorkerHarness(unittest.TestCase):
    def setUp(self):
        for name, value in (("NETWORK_QUIET_SECONDS", 0.05), ("NETWORK_SETTLE_MAX_SECONDS", 2.0)):
            patcher = mock.patch.object(transport, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = Path(self.dir.name) / "state"
        self.state.mkdir()
        self.clock = Clock()
        self.snapshots = []

    def snapshot_reader(self, session):
        self.snapshots.append(session)
        return dict(GOOD_SNAPSHOT)

    def worker(self, port, *, name="w.sock", maximum=3, backoff=(0, 0, 0), **kwargs):
        sock = str(Path(self.dir.name) / name)
        kwargs.setdefault("snapshot_reader", self.snapshot_reader)
        kwargs.setdefault("device_pause", 0.0)
        server = SerialWorkerServer(
            sock, port, read_timeout=0.02, reconnect_max_per_day=maximum, state_dir=self.state,
            reconnect_backoff=backoff, reconnect_quiet=0.05, reconnect_quiet_max=1.0,
            clock=self.clock, **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.assertTrue(server.ready_event.wait(5))
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.stop)
        return server, sock

    def bridge(self, **kwargs):
        bridge = FakeMSR2Bridge(**kwargs).start()
        self.addCleanup(bridge.stop)
        return bridge

    @staticmethod
    def lease(sock):
        return SerialWorkerSession(sock, queue_timeout=10)

    def ping(self, sock):
        with self.lease(sock) as lease:
            return lease.ping()

    def read_ok(self, sock, block=20):
        with self.lease(sock) as lease:
            return lease.read_block(block, timeout=0.9).ok


class NetworkReadOnlyRecoveryTests(WorkerHarness):
    def test_idle_loss_gives_exactly_one_reconnect_then_normal_reads(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        self.assertTrue(self.read_ok(sock))
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError) as caught:
            self.read_ok(sock)  # the request that noticed the loss still fails, nothing is retried
        self.assertNotIsInstance(caught.exception, ConnectionLostDuringOperation)
        self.assertTrue(self.read_ok(sock))
        status = self.ping(sock)
        self.assertEqual(status["reconnect_budget_remaining"], 2)
        self.assertEqual(status["network_reconnects_24h"], 1)
        self.assertEqual(status["last_reconnect_reason"], "link_lost")
        self.assertFalse(status["transport_uncertain"])
        self.assertIsNone(status["origin_reason"])
        self.assertEqual(bridge.connections, 2)
        self.assertEqual(bridge.mutating_frames(), [])

    def test_three_losses_reconnect_the_fourth_latches_without_dialling(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        for expected in (1, 2, 3):
            bridge.kick()
            time.sleep(0.1)
            with self.assertRaises(TransportError):
                self.read_ok(sock)
            self.assertTrue(self.read_ok(sock))
            self.assertEqual(bridge.connections, expected + 1)
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(status["reconnect_budget_remaining"], 0)
        self.assertEqual(status["origin_reason"]["reconnect"], "budget_exhausted")
        with self.assertRaises(TransportError) as caught:
            self.read_ok(sock)
        self.assertEqual(str(caught.exception), serial_worker.MSG_EXHAUSTED.format(limit=3))
        self.assertIn("3× in 24 h verloren", str(caught.exception))
        self.assertNotIn("may be uncertain", str(caught.exception))
        sent = len(bridge.frames)
        time.sleep(0.2)
        self.assertEqual(bridge.connections, 4)  # no fifth connection, ever
        self.assertEqual(len(bridge.frames), sent)

    def test_budget_returns_after_24_hours(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        for _ in range(3):
            bridge.kick()
            time.sleep(0.1)
            with self.assertRaises(TransportError):
                self.read_ok(sock)
            self.assertTrue(self.read_ok(sock))
        self.clock.now += 86400 + 5
        self.assertEqual(self.ping(sock)["reconnect_budget_remaining"], 3)
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertTrue(self.read_ok(sock))
        self.assertEqual(bridge.connections, 5)

    def test_bridge_offline_uses_three_attempts_one_budget_unit_then_latches(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        self.assertTrue(self.read_ok(sock))
        bridge.refuse()
        bridge.kick()
        time.sleep(0.1)
        with self.assertLogs("open_dachs_manager.serial_worker", "WARNING") as logs:
            with self.assertRaises(TransportError):
                self.read_ok(sock)
        self.assertEqual(sum("reconnect attempt" in line for line in logs.output), 3)
        status = self.ping(sock)
        self.assertEqual(status["reconnect_budget_remaining"], 2)  # one unit, not three
        self.assertEqual(status["origin_reason"]["reconnect"], "attempts_failed")
        self.assertTrue(status["transport_uncertain"])
        self.assertFalse(status["serial_open"])
        with self.assertRaises(TransportError) as caught:
            self.read_ok(sock)
        self.assertIn("nach 3 Versuchen fehlgeschlagen", str(caught.exception))
        self.assertEqual(self.ping(sock)["reconnect_budget_remaining"], 2)  # latched: no further dialling

    def test_late_reply_bytes_after_reconnect_are_discarded_by_the_long_window(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        self.assertTrue(self.read_ok(sock))
        bridge.greeting = encode_data(b"\x00late-reply", 9, src=0x10, dst=0) + b"\x06\x00\x00junk"
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertTrue(self.read_ok(sock))
        self.assertFalse(self.ping(sock)["transport_uncertain"])

    def test_stale_bytes_after_a_request_after_reconnect_still_latch_sticky(self):
        bridge = self.bridge(script=lambda ctx: ("extra_after_reply", b"\x02late") if ctx.conn == 2 and ctx.index == 2 else None)
        _server, sock = self.worker(bridge.url)
        self.assertTrue(self.read_ok(sock))
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        with self.assertRaises(TransportError):
            self.read_ok(sock)  # trailing bytes: protocol latch
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertIn(status["origin_reason"]["reason"], {"trailing_input", "noise"})
        self.assertNotIn("reconnect", status["origin_reason"])
        self.assertEqual(bridge.connections, 2)
        self.assertEqual(status["reconnect_budget_remaining"], 2)

    def test_concurrent_client_waits_for_the_bounded_reconnect(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url, backoff=(0.4, 0, 0))
        self.assertTrue(self.read_ok(sock))
        bridge.kick()
        time.sleep(0.1)
        results = {}

        def first():
            try:
                self.read_ok(sock)
                results["a"] = "ok"
            except TransportError as exc:
                results["a"] = "failed"

        def second():
            started = time.monotonic()
            results["b"] = (self.read_ok(sock), time.monotonic() - started)

        a = threading.Thread(target=first)
        a.start()
        time.sleep(0.15)
        b = threading.Thread(target=second)
        b.start()
        a.join(10)
        b.join(10)
        self.assertEqual(results["a"], "failed")
        self.assertTrue(results["b"][0])
        self.assertGreaterEqual(results["b"][1], 0.2)  # queued behind the backoff, then served
        self.assertEqual(bridge.connections, 2)

    def test_status_and_journal_contain_no_host_payload_or_pw4(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url)
        self.assertTrue(self.read_ok(sock))
        bridge.kick()
        time.sleep(0.1)
        with self.assertLogs("open_dachs_manager.serial_worker", "WARNING") as logs:
            with self.assertRaises(TransportError):
                self.read_ok(sock)
        status = self.ping(sock)
        text = json.dumps(status) + "\n".join(logs.output) + (self.state / STATE_FILE_NAME).read_text()
        for secret in ("127.0.0.1", str(bridge.port), PW, "late"):
            self.assertNotIn(secret, text)
        self.assertTrue(any("recovered" in line or "re-established" in line for line in logs.output))
        for key in ("network_reconnects_24h", "reconnect_budget_remaining", "last_reconnect_at",
                    "last_reconnect_reason", "transport_kind"):
            self.assertIn(key, status)

    def test_disabled_budget_keeps_the_old_sticky_behaviour(self):
        bridge = self.bridge()
        _server, sock = self.worker(bridge.url, maximum=0)
        self.assertTrue(self.read_ok(sock))
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(status["origin_reason"]["reason"], "read_failed")
        self.assertNotIn("reconnect", status["origin_reason"])
        self.assertEqual(bridge.connections, 1)
        self.assertFalse((self.state / STATE_FILE_NAME).exists())

    def test_persistence_across_worker_restart_and_corrupt_state_fails_closed(self):
        bridge = self.bridge()
        server, sock = self.worker(bridge.url)
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertTrue(self.read_ok(sock))
        server.stop()
        server2, sock2 = self.worker(bridge.url, name="w2.sock")
        self.assertEqual(self.ping(sock2)["reconnect_budget_remaining"], 2)
        (self.state / STATE_FILE_NAME).write_text("{corrupt")
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            self.read_ok(sock2)
        status = self.ping(sock2)
        self.assertEqual(status["origin_reason"]["reconnect"], "state_unusable")
        self.assertEqual(status["reconnect_budget_remaining"], 0)
        with self.assertRaises(TransportError) as caught:
            self.read_ok(sock2)
        self.assertIn("Zustandsdatei unlesbar", str(caught.exception))
        self.assertEqual((self.state / STATE_FILE_NAME).read_text(), "{corrupt")


class MutatingLossTests(WorkerHarness):
    def run_lost(self, script, operations, *, bridge=None, maximum=3):
        bridge = bridge or self.bridge(script=script)
        server, sock = self.worker(bridge.url, maximum=maximum)
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                operations(lease)
        return bridge, server, sock, caught.exception

    @staticmethod
    def count(bridge, payload):
        return sum(1 for item in bridge.payloads() if item == payload)

    def assert_recovered_without_replay(self, bridge, sock, error, *, cleanup, writes):
        recovery = error.recovery
        self.assertEqual(recovery["outcome"], "unknown")
        self.assertTrue(recovery["reconnected"])
        self.assertFalse(recovery["action_repeated"])
        self.assertEqual(recovery["privilege_cleanup"], cleanup)
        self.assertEqual(recovery["state_snapshot"], GOOD_SNAPSHOT)
        self.assertIn("NICHT wiederholt", str(error))
        self.assertEqual(len([p for p in bridge.mutating_frames() if p[:1] not in (b"\x7e",)]), writes)
        self.assertEqual(len(self.snapshots), 1)
        status = self.ping(sock)
        self.assertFalse(status["transport_uncertain"])
        self.assertFalse(status["cleanup_uncertain"])
        self.assertEqual(status["reconnect_budget_remaining"], 2)
        self.assertTrue(self.read_ok(sock))
        self.assertEqual(bridge.connections, 2)

    def test_loss_after_write_frame_before_ack(self):
        bridge, _s, sock, error = self.run_lost(
            lambda ctx: "drop_before_ack" if ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None,
            lambda lease: (lease.read_block(20), lease.write_block(20, b"\x01" * 70)))
        self.assert_recovered_without_replay(bridge, sock, error, cleanup="not_needed", writes=1)

    def test_loss_after_ack_before_readback(self):
        state = {"written": False}

        def script(ctx):
            if ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1:
                state["written"] = True
            elif state["written"] and ctx.payload == b"\x14" and ctx.conn == 1:
                return "drop_before_ack"

        def ops(lease):
            lease.read_block(20)
            lease.write_block(20, b"\x01" * 70)
            lease.read_block(20)  # readback hits the loss

        bridge, _s, sock, error = self.run_lost(script, ops)
        self.assert_recovered_without_replay(bridge, sock, error, cleanup="not_needed", writes=1)

    def test_loss_after_auth_grant_before_write_sends_registered_cleanup_exactly_once(self):
        def script(ctx):
            if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1:
                return "drop_before_ack"

        def ops(lease):
            lease.request(AUTH, lease.next_packet())
            lease.read_block(20)
            lease.write_block(20, b"\x01" * 70)

        bridge, _s, sock, error = self.run_lost(script, ops)
        self.assert_recovered_without_replay(bridge, sock, error, cleanup="confirmed", writes=1)
        self.assertEqual(self.count(bridge, AUTH), 1)       # never re-authenticated
        self.assertEqual(self.count(bridge, CLEANUP), 1)    # the registered frame, once

    def test_loss_in_the_middle_of_auth_zero_cleanup(self):
        def script(ctx):
            if ctx.conn == 1 and ctx.payload == CLEANUP:
                return "drop_before_ack"

        def ops(lease):
            lease.request(AUTH, lease.next_packet())
            lease.request(CLEANUP, lease.next_packet())

        bridge, _s, sock, error = self.run_lost(script, ops)
        self.assert_recovered_without_replay(bridge, sock, error, cleanup="confirmed", writes=0)
        self.assertEqual(self.count(bridge, AUTH), 1)
        self.assertEqual(self.count(bridge, CLEANUP), 2)  # interrupted one + the single recovery frame

    def test_loss_during_auth_request_itself(self):
        bridge, _s, sock, error = self.run_lost(
            lambda ctx: "reset_after_ack" if ctx.payload == AUTH else None,
            lambda lease: lease.request(AUTH, lease.next_packet()))
        self.assert_recovered_without_replay(bridge, sock, error, cleanup="confirmed", writes=0)
        self.assertEqual(self.count(bridge, AUTH), 1)

    def test_negative_cleanup_answer_keeps_the_latch(self):
        def script(ctx):
            if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1:
                return "drop_before_ack"
            if ctx.conn == 2 and ctx.payload == CLEANUP:
                return "nack"

        bridge, _s, sock, error = self.run_lost(script, lambda lease: (
            lease.request(AUTH, lease.next_packet()), lease.read_block(20), lease.write_block(20, b"\x01" * 70)))
        self.assertTrue(error.recovery["reconnected"])
        self.assertEqual(error.recovery["privilege_cleanup"], "failed")
        self.assertIsNone(error.recovery["state_snapshot"])
        self.assertIn("Ausgang unklar", str(error))
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertTrue(status["cleanup_uncertain"] or status["origin_reason"]["reconnect"] == "cleanup_unconfirmed")
        self.assertEqual(status["origin_reason"]["reconnect"], "cleanup_unconfirmed")
        self.assertEqual(self.count(bridge, CLEANUP), 1)
        self.assertEqual(self.snapshots, [])
        self.assertEqual(len([p for p in bridge.mutating_frames() if p[:1] == b"\x15"]), 1)

    def test_aborted_state_reading_keeps_the_latch(self):
        def reader(session):
            raise TransportError("snapshot broke")

        server, sock = self.worker(self.bridge(script=lambda ctx: (
            "drop_before_ack" if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None)).url,
            snapshot_reader=reader)
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70)
        self.assertTrue(caught.exception.recovery["reconnected"])
        self.assertIsNone(caught.exception.recovery["state_snapshot"])
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(status["origin_reason"]["reconnect"], "snapshot_failed")
        with self.assertRaises(TransportError):
            self.read_ok(sock)

    def test_incomplete_snapshot_keeps_the_latch(self):
        server, sock = self.worker(self.bridge(script=lambda ctx: (
            "drop_before_ack" if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None)).url,
            snapshot_reader=lambda session: {**GOOD_SNAPSHOT, "complete": False, "release_byte": None})
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70)
        self.assertFalse(caught.exception.recovery["resumed"])
        self.assertEqual(self.ping(sock)["origin_reason"]["reconnect"], "snapshot_incomplete")

    def test_loss_while_reading_state_ends_recovery_without_loop(self):
        def script(ctx):
            if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1:
                return "drop_before_ack"
            if ctx.conn == 2 and ctx.payload == bytes([0x02, 0x0E, 0xA1, 0x01]):
                return "reset_before_ack"

        bridge = self.bridge(script=script)
        server, sock = self.worker(bridge.url)  # default snapshot reader: real block 22/24 + RAM reads
        server.snapshot_reader = None
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70)
        self.assertFalse(caught.exception.recovery["resumed"])
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(bridge.connections, 2)
        self.assertEqual(status["reconnect_budget_remaining"], 2)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertEqual(bridge.connections, 2)

    def test_real_state_snapshot_reader_returns_only_integers(self):
        bridge = self.bridge(script=lambda ctx: (
            "drop_before_ack" if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None))
        server, sock = self.worker(bridge.url)
        server.snapshot_reader = None
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70)
        snapshot = caught.exception.recovery["state_snapshot"]
        self.assertEqual(snapshot, {"service_code_raw": 0, "motor_status_raw": 0, "release_byte": 64,
                                    "manual_mode": 0, "runtime_counter_seconds": 1234, "complete": True})
        self.assertTrue(all(type(value) in (int, bool) for value in snapshot.values()))
        self.assertEqual(bridge.mutating_frames().count(b"\x15" + b"\x01" * 70), 1)
        self.assertTrue(caught.exception.recovery["resumed"])
        self.assertTrue(self.read_ok(sock))

    def test_budget_empty_means_latch_without_reconnect_even_for_writes(self):
        bridge = self.bridge(script=lambda ctx: (
            "drop_before_ack" if ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None))
        server, sock = self.worker(bridge.url, maximum=1)
        server.reconnect_budget.try_consume("link_lost")
        with self.assertRaises(ConnectionLostDuringOperation) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70)
        self.assertFalse(caught.exception.recovery["reconnected"])
        self.assertIn("Ausgang unklar", str(caught.exception))
        self.assertEqual(bridge.connections, 1)
        status = self.ping(sock)
        self.assertEqual(status["origin_reason"]["reconnect"], "budget_exhausted")
        self.assertEqual(self.snapshots, [])
        self.assertEqual(bridge.mutating_frames().count(b"\x15" + b"\x01" * 70), 1)

    def test_logs_and_replies_never_carry_pw4_payload_or_host(self):
        bridge = self.bridge(script=lambda ctx: (
            "drop_before_ack" if ctx.conn == 1 and ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None))
        server, sock = self.worker(bridge.url)
        with self.assertLogs("open_dachs_manager.serial_worker", "WARNING") as logs:
            with self.assertRaises(ConnectionLostDuringOperation) as caught:
                with self.lease(sock) as lease:
                    lease.request(AUTH, lease.next_packet())
                    lease.read_block(20)
                    lease.write_block(20, b"\x01" * 70)
        text = "\n".join(logs.output) + json.dumps(caught.exception.recovery) + str(caught.exception) + json.dumps(self.ping(sock))
        for secret in (PW, "127.0.0.1", str(bridge.port), "0101010101"):
            self.assertNotIn(secret, text)

    def test_write_side_timeout_does_not_trigger_recovery(self):
        bridge = self.bridge(script=lambda ctx: "silent" if ctx.payload[:1] == b"\x15" and len(ctx.payload) > 1 else None)
        server, sock = self.worker(bridge.url)
        with self.assertRaises(TransportError) as caught:
            with self.lease(sock) as lease:
                lease.read_block(20)
                lease.write_block(20, b"\x01" * 70, timeout=0.2)
        self.assertNotIsInstance(caught.exception, ConnectionLostDuringOperation)
        status = self.ping(sock)
        self.assertEqual(status["origin_reason"]["reason"], "ack_timeout")
        self.assertEqual(bridge.connections, 1)
        self.assertEqual(status["reconnect_budget_remaining"], 3)


class ScriptedSession(FakePhysicalSession):
    """Healthy fake physical session that can fail one operation with a latch reason."""
    created = []

    def __init__(self, fail_on=None, reason=None):
        super().__init__()
        self.fail_on, self.reason = fail_on, reason
        self.uncertain = False
        self.uncertain_reason = None
        self.exchange_phase = "idle"
        self.exchange_index = 0
        self.writes = 0
        ScriptedSession.created.append(self)

    def _maybe_fail(self, operation):
        self.exchange_index += 1
        if operation == self.fail_on:
            self.uncertain, self.uncertain_reason = True, self.reason
            raise TransportError("injected " + self.reason)

    def read_block(self, block, packet=None, timeout=0.9, cpu=0):
        self._maybe_fail("read_block")
        return super().read_block(block, packet, timeout, cpu)

    def sync(self, packet=0, timeout=0.9, cpu=0):
        self._maybe_fail("sync")
        return super().sync(packet, timeout, cpu)

    def request(self, payload, packet, timeout=0.9, cpu=0):
        self._maybe_fail("auth" if payload[:1] == b"\x7e" and payload[-1:] != b"\x00" else
                         ("cleanup" if payload[:1] == b"\x7e" else "request"))
        return super().request(payload, packet, timeout, cpu)

    def write_block(self, block, payload, packet=None, timeout=0.9, cpu=0):
        self.writes += 1
        self._maybe_fail("write_block")
        return super().write_block(block, payload, packet, timeout, cpu)


ALL_REASONS = ("partial_write", "noise", "bad_crc", "unexpected_ack", "negative_ack", "partial_ack",
               "unsolicited_data", "duplicate_device_seq", "trailing_input", "sync_not_positive",
               "pending_input", "write_failed", "read_failed", "ack_write_failed", "ack_timeout", "data_timeout")
LINK = {"read_failed", "write_failed"}
TIMEOUTS = {"ack_timeout", "data_timeout", "partial_write"}


class EligibilityTableTests(WorkerHarness):
    def run_case(self, port, operation, reason, maximum=3):
        ScriptedSession.created = []
        sessions = ScriptedSession.created

        def factory():
            return ScriptedSession(operation, reason) if not sessions else ScriptedSession()

        server, sock = self.worker(port, maximum=maximum, session_factory=factory)
        outcome = None
        try:
            with self.lease(sock) as lease:
                if operation == "read_block":
                    lease.read_block(20)
                elif operation == "sync":
                    lease.sync()
                elif operation == "request":
                    lease.request(bytes([0x02, 0x0E, 0xA1, 0x01]), lease.next_packet())
                elif operation == "auth":
                    lease.request(AUTH, lease.next_packet())
                elif operation == "write_block":
                    lease.read_block(20)
                    lease.write_block(20, b"\x01" * 70)
        except TransportError as exc:
            outcome = exc
        self.assertIsNotNone(outcome)
        return server, sock, len(sessions)

    def expected_recovery(self, operation, reason):
        mutating = operation in {"request", "auth", "write_block"}
        if reason in LINK:
            return True
        return reason in TIMEOUTS and not mutating

    def test_full_table_network_and_device(self):
        for port in ("socket://127.0.0.1:9", "/dev/null"):
            for operation in ("read_block", "sync", "request", "auth", "write_block"):
                for reason in ALL_REASONS:
                    with self.subTest(port=port, operation=operation, reason=reason):
                        self.dir.cleanup()
                        self.dir = tempfile.TemporaryDirectory()
                        self.state = Path(self.dir.name) / "state"
                        self.state.mkdir()
                        self.snapshots = []
                        server, sock, sessions = self.run_case(port, operation, reason)
                        status = self.ping(sock)
                        server.stop()
                        recovered = self.expected_recovery(operation, reason)
                        self.assertEqual(sessions, 2 if recovered else 1)
                        self.assertEqual(status["reconnect_budget_remaining"], 2 if recovered else 3)
                        self.assertEqual(status["transport_uncertain"], not recovered)
                        if not recovered:
                            self.assertEqual(status["origin_reason"]["reason"], reason)
                            self.assertNotIn("reconnect", status["origin_reason"])
                        if recovered and operation in {"request", "auth", "write_block"}:
                            self.assertEqual(len(self.snapshots), 1)
                        else:
                            self.assertEqual(self.snapshots, [])
                        # a write frame is never sent twice
                        self.assertLessEqual(ScriptedSession.created[0].writes, 1)
                        self.assertTrue(all(s.writes == 0 for s in ScriptedSession.created[1:]))

    def test_disabled_budget_is_exactly_the_old_behaviour_for_every_reason(self):
        for port in ("socket://127.0.0.1:9", "/dev/null"):
            for reason in ALL_REASONS:
                with self.subTest(port=port, reason=reason):
                    self.dir.cleanup()
                    self.dir = tempfile.TemporaryDirectory()
                    self.state = Path(self.dir.name) / "state"
                    self.state.mkdir()
                    server, sock, sessions = self.run_case(port, "read_block", reason, maximum=0)
                    status = self.ping(sock)
                    server.stop()
                    self.assertEqual(sessions, 1)
                    self.assertTrue(status["transport_uncertain"])
                    self.assertNotIn("reconnect", status["origin_reason"])
                    self.assertIsNone(status["reconnect_budget_remaining"])

    def test_latched_worker_with_recovery_never_redials_even_for_cleanup(self):
        ScriptedSession.created = []

        def factory():
            return ScriptedSession("read_block", "noise") if not ScriptedSession.created else ScriptedSession()

        server, sock = self.worker("socket://127.0.0.1:9", session_factory=factory)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        server._close_physical_quietly()
        with self.assertRaises(TransportError):
            with self.lease(sock) as lease:
                lease.request(CLEANUP, lease.next_packet())
        self.assertEqual(len(ScriptedSession.created), 1)


class DeviceRecoveryTests(WorkerHarness):
    def device_worker(self, node, *, reset=None, **kwargs):
        ScriptedSession.created = []

        def factory():
            return ScriptedSession("read_block", "read_failed") if not ScriptedSession.created else ScriptedSession()

        kwargs.setdefault("session_factory", factory)
        return self.worker(str(node), node_wait=kwargs.pop("node_wait", 1.0), usb_reset=reset, **kwargs)

    def make_node(self):
        node = Path(self.dir.name) / "ttyUSB-test"
        node.symlink_to("/dev/null")  # a character device behind a stable path
        return node

    def test_stage_one_reopens_device_after_loss(self):
        node = self.make_node()
        _server, sock = self.device_worker(node)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertTrue(self.read_ok(sock))
        self.assertEqual(len(ScriptedSession.created), 2)
        self.assertEqual(self.ping(sock)["reconnect_budget_remaining"], 2)

    def test_usb_reset_runs_once_per_loss_event_and_only_when_enabled(self):
        node = self.make_node()
        calls = []
        _server, sock = self.device_worker(node, reset=lambda path: calls.append(path) or "done")
        with self.assertLogs("open_dachs_manager.serial_worker", "WARNING") as logs:
            with self.assertRaises(TransportError):
                self.read_ok(sock)
        self.assertEqual(calls, [str(node)])
        self.assertTrue(any("USB adapter reset issued" in line for line in logs.output))
        self.assertTrue(self.read_ok(sock))
        node2 = Path(self.dir.name) / "no-reset"
        node2.symlink_to("/dev/null")
        _server, sock2 = self.device_worker(node2, name="w2.sock")
        with self.assertRaises(TransportError):
            self.read_ok(sock2)
        self.assertEqual(calls, [str(node)])
        with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_USB_RESET": "1"}):
            self.assertTrue(usb_reset_enabled())
        for value in ("", "0", "true", "yes"):
            with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_USB_RESET": value}):
                self.assertFalse(usb_reset_enabled())

    def test_usb_reset_without_permission_continues_with_stage_one(self):
        node = self.make_node()
        for result in ("no_permission", "unavailable"):
            with self.subTest(result=result):
                self.state = Path(self.dir.name) / f"state-{result}"
                self.state.mkdir()
                _server, sock = self.device_worker(node, reset=lambda path, r=result: r, name=f"{result}.sock")
                with self.assertLogs("open_dachs_manager.serial_worker", "WARNING") as logs:
                    with self.assertRaises(TransportError):
                        self.read_ok(sock)
                self.assertTrue(any("USB-Reset nicht möglich" in line for line in logs.output))
                if result == "no_permission":
                    self.assertTrue(any("(Rechte)" in line for line in logs.output))
                self.assertTrue(self.read_ok(sock))

    def test_reset_exception_never_aborts_recovery(self):
        node = self.make_node()

        def boom(path):
            raise RuntimeError("ioctl exploded")

        _server, sock = self.device_worker(node, reset=boom)
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertTrue(self.read_ok(sock))

    def test_device_node_disappears_and_reappears(self):
        node = self.make_node()
        server, sock = self.device_worker(node, node_wait=3.0)
        node.unlink()

        def restore():
            time.sleep(0.5)
            node.symlink_to("/dev/null")

        threading.Thread(target=restore, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        self.assertTrue(self.read_ok(sock))

    def test_device_node_never_returns_counts_the_loss_and_latches(self):
        node = self.make_node()
        server, sock = self.device_worker(node, node_wait=0.5, backoff=(0, 0, 0))
        node.unlink()
        with self.assertRaises(TransportError):
            self.read_ok(sock)
        status = self.ping(sock)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(status["origin_reason"]["reconnect"], "attempts_failed")
        self.assertEqual(status["reconnect_budget_remaining"], 2)
        self.assertEqual(len(ScriptedSession.created), 1)

    def test_wait_for_device_node_helper(self):
        calls = []
        self.assertTrue(wait_for_device_node("x", 1, wait=lambda s: False, check=lambda p: True))
        results = iter([False, False, True])
        self.assertTrue(wait_for_device_node("x", 5, wait=lambda s: calls.append(s) or False, check=lambda p: next(results)))
        self.assertEqual(calls, [0.25, 0.25])
        self.assertFalse(wait_for_device_node("x", 0.5, wait=lambda s: False, check=lambda p: False))
        self.assertFalse(wait_for_device_node("x", 5, wait=lambda s: True, check=lambda p: False))  # stop requested

    def test_real_pyserial_pty_reopen_discards_stale_bytes_and_buffers(self):
        import pty
        import tty
        master, slave = pty.openpty()
        tty.setraw(slave)  # no echo of the stale bytes back to the fake device
        path = os.ttyname(slave)
        stop = threading.Event()

        def device():
            pending = bytearray()
            while not stop.is_set():
                if not select.select([master], [], [], 0.05)[0]:
                    continue
                try:
                    pending.extend(os.read(master, 4096))
                except OSError:
                    return
                while len(pending) >= 7:
                    size = 7 + ((pending[3] & 15) << 8) + pending[4]
                    if len(pending) < size:
                        break
                    frame = parse_frame(bytes(pending[:size]))
                    del pending[:size]
                    os.write(master, encode_ack(frame))
                    if frame.payload:
                        os.write(master, encode_data(b"\x00" + bytes(70), 3, src=0x10, dst=0))

        thread = threading.Thread(target=device, daemon=True)
        thread.start()
        try:
            os.write(master, b"\x02old-reply-bytes")  # stale input sitting in the line before the re-open
            session = SerialSession(path, read_timeout=0.02)
            session.settle_quiet, session.settle_max = 0.1, 1.0
            with session:
                self.assertTrue(session.read_block(20, timeout=0.5).ok)
                self.assertFalse(session.uncertain)
            plain = SerialSession(path, read_timeout=0.02)  # first open: untouched behaviour, no settling
            self.assertIsNone(plain.settle_quiet)
        finally:
            stop.set()
            thread.join(1)
            os.close(master)
            os.close(slave)


class UsbResetHelperTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.sys, self.dev = root / "sys", root / "dev"
        usb = self.sys / "devices" / "pci0000:00" / "usb1" / "1-1"
        port_dir = usb / "1-1:1.0" / "ttyUSB0"
        port_dir.mkdir(parents=True)
        (usb / "busnum").write_text("1\n")
        (usb / "devnum").write_text("4\n")
        (self.sys / "class" / "tty").mkdir(parents=True)
        (self.sys / "class" / "tty" / "ttyUSB0").symlink_to(port_dir)
        (self.dev / "bus" / "usb" / "001").mkdir(parents=True)
        (self.dev / "bus" / "usb" / "001" / "004").write_text("")
        (self.dev / "ttyUSB0").write_text("")
        self.by_id = self.dev / "by-id-link"
        self.by_id.symlink_to(self.dev / "ttyUSB0")

    def reset(self, path, ioctl):
        return usb_reset_adapter(str(path), sys_root=str(self.sys), dev_root=str(self.dev), ioctl=ioctl)

    def test_reset_resolves_bus_and_device_and_issues_exactly_one_ioctl(self):
        calls = []
        for path in (self.dev / "ttyUSB0", self.by_id):
            calls.clear()
            result = self.reset(path, lambda fd, request, arg: calls.append((request, arg)))
            self.assertEqual(result, "done")
            self.assertEqual(calls, [(USBDEVFS_RESET, 0)])
        self.assertEqual(USBDEVFS_RESET, 0x5514)

    def test_permission_errors_and_missing_pieces_are_soft(self):
        def denied(fd, request, arg):
            raise PermissionError(errno.EACCES, "denied")

        self.assertEqual(self.reset(self.dev / "ttyUSB0", denied), "no_permission")

        def busy(fd, request, arg):
            raise OSError(errno.EPERM, "nope")

        self.assertEqual(self.reset(self.dev / "ttyUSB0", busy), "no_permission")

        def gone(fd, request, arg):
            raise OSError(errno.ENODEV, "gone")

        self.assertEqual(self.reset(self.dev / "ttyUSB0", gone), "unavailable")
        (self.dev / "bus" / "usb" / "001" / "004").unlink()
        self.assertEqual(self.reset(self.dev / "ttyUSB0", lambda *a: None), "unavailable")
        (self.sys / "class" / "tty" / "ttyUSB0").unlink()
        self.assertEqual(self.reset(self.dev / "ttyUSB0", lambda *a: None), "unavailable")

    def test_only_usb_tty_names_are_accepted(self):
        for name in ("ttyS0", "null", "ttyUSB", "sda"):
            node = self.dev / name
            node.write_text("")
            self.assertEqual(self.reset(node, lambda *a: self.fail("must not be called")), "unavailable")

    def test_implausible_bus_numbers_are_refused(self):
        usb = self.sys / "devices" / "pci0000:00" / "usb1" / "1-1"
        (usb / "busnum").write_text("0\n")
        self.assertEqual(self.reset(self.dev / "ttyUSB0", lambda *a: self.fail("must not be called")), "unavailable")
        (usb / "busnum").write_text("garbage")
        self.assertEqual(self.reset(self.dev / "ttyUSB0", lambda *a: self.fail("must not be called")), "unavailable")

    def test_helper_uses_neither_shell_nor_subprocess(self):
        import inspect
        import open_dachs_manager.serial_recover as module
        source = inspect.getsource(module)
        for forbidden in ("import subprocess", "os.system(", "shell=True", "Popen", "os.popen", "/unbind"):
            self.assertNotIn(forbidden, source)


class StatusAndMainTests(WorkerHarness):
    def test_status_fields_for_a_plain_device_worker(self):
        server = SerialWorkerServer(Path(self.dir.name) / "s.sock", "/dev/ttyUSB0")
        status = server._status(0.0)
        self.assertEqual(status["network_reconnects_24h"], 0)
        self.assertIsNone(status["reconnect_budget_remaining"])
        self.assertIsNone(status["last_reconnect_at"])

    def test_main_warns_when_state_directory_is_unusable(self):
        err = io.StringIO()
        with mock.patch.object(serial_worker.SerialWorkerServer, "serve_forever", lambda self: None), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = serial_worker.main(["--socket", str(Path(self.dir.name) / "m.sock"), "--port", "/dev/ttyUSB0",
                                       "--state-dir", str(Path(self.dir.name) / "does-not-exist")])
        self.assertEqual(code, 0)
        self.assertIn("Wiederverbindungs-Zähler nicht nutzbar", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()

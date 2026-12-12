"""Offline wire/lease regressions: no real serial adapter or controller."""
from collections import deque
from contextlib import contextmanager
import json
import os
import select
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from open_dachs_manager.auth import authenticated_session, deauthenticate
from open_dachs_manager.serial_worker import SerialWorkerServer, SerialWorkerSession
from open_dachs_manager.transport import (
    SerialSession, TransportError, encode_data, encode_ack, parse_frame, Frame, Response,
)
from test_serial_worker import FakePhysicalSession


class Wire:
    is_open = True

    def __init__(self, mode="normal", sequence=11):
        self.pending = deque()
        self.writes = []
        self.mode = mode
        self.sequence = sequence

    @property
    def in_waiting(self):
        return sum(map(len, self.pending))

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, raw):
        self.writes.append(raw)
        if raw[0] == 2:
            frame = parse_frame(raw)
            if self.mode != "no_ack":
                self.pending.append(encode_ack(frame))
            if frame.payload and self.mode not in {"no_ack", "late"}:
                reply = encode_data(b"\x00\xaa", self.sequence, src=frame.destination_address, dst=0)
                self.sequence = (self.sequence + 1) & 15
                if self.mode == "crc":
                    reply = reply[:-1] + bytes([reply[-1] ^ 1])
                self.pending.append(reply)
        return len(raw)

    def read(self, _size):
        return self.pending.popleft() if self.pending else b""


def transport(wire):
    session = SerialSession("fake")
    session._serial = wire
    return session


class WireHardening(unittest.TestCase):
    def test_buffered_stale_block_is_never_relabelled(self):
        for buffer in (False, True):
            wire = Wire()
            session = transport(wire)
            stale = encode_data(b"\x00" + bytes([0xaa]) * 70, 8, src=0x10, dst=0)
            if buffer:
                session._buffer.extend(stale)
            else:
                wire.pending.append(stale)
            with self.assertRaises(TransportError):
                session.read_block(30, timeout=.01)
            self.assertEqual(wire.writes, [])
            self.assertTrue(session.uncertain)

    def test_timeout_then_late_same_cpu_never_satisfies_next_block(self):
        wire = Wire("late")
        session = transport(wire)
        with self.assertRaisesRegex(TransportError, "data timeout"):
            session.read_block(20, timeout=.01)
        wire.pending.append(encode_data(b"\x00stale", 12, src=0x10, dst=0))
        count = len(wire.writes)
        with self.assertRaises(TransportError):
            session.read_block(30, timeout=.01)
        self.assertEqual(len(wire.writes), count)

    def test_crc_and_missing_sync_ack_stop_exchange(self):
        for mode in ("crc", "no_ack"):
            wire = Wire(mode)
            session = transport(wire)
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=.01)
            self.assertTrue(session.uncertain)
            if mode == "no_ack":
                self.assertEqual(len(wire.writes), 1)

    def test_device_sequence_independent_and_wrap_then_duplicate_rejected(self):
        wire = Wire(sequence=15)
        session = transport(wire)
        self.assertEqual(session.read_block(20, timeout=.01).response.data.packet, 15)
        self.assertEqual(session.read_block(30, timeout=.01).response.data.packet, 0)
        wire.sequence = 0
        with self.assertRaisesRegex(TransportError, "sequence"):
            session.read_block(20, timeout=.01)

    def test_equal_device_sequence_at_host_packet_wrap_is_not_a_replay(self):
        # Live 2026-12-09: the controller re-bases its reply sequence on a sync
        # with host packet 0, so an equal number across that boundary is normal.
        wire = Wire(sequence=7)
        session = transport(wire)
        self.assertEqual(session.read_block(20, timeout=.01).response.data.packet, 7)
        wire.sequence = 7
        result = session.read_block(20, packet=0, timeout=.01)
        self.assertEqual(result.response.data.packet, 7)
        self.assertFalse(session.uncertain)
        self.assertEqual(session.sequence_rebase_exempt, 1)

    def test_other_equal_device_sequence_still_latches_with_integer_detail(self):
        wire = Wire(sequence=7)
        session = transport(wire)
        session.read_block(20, packet=4, timeout=.01)
        wire.sequence = 7
        with self.assertRaisesRegex(TransportError, "sequence"):
            session.read_block(20, packet=6, timeout=.01)
        self.assertEqual(session.uncertain_reason, "duplicate_device_seq")
        self.assertEqual(
            session.uncertain_detail,
            {"previous_device_seq": 7, "device_seq": 7, "host_packet": 7, "last_sync_packet": 6},
        )

    def test_ack_only_without_data_latches_for_read_and_write_payloads(self):
        # ACK without a data frame until the timeout must never look like a
        # completed exchange: it ends in a sticky data_timeout latch.
        for label, call in (
            ("read", lambda s: s.read_block(24, timeout=.01)),
            ("write", lambda s: s.write_block(50, b"\x01\x02", timeout=.01)),
            ("raw", lambda s: s.request(b"\x18", 1, timeout=.01)),
        ):
            with self.subTest(label):
                wire = Wire("late")  # ACKs every frame, never sends data
                session = transport(wire)
                with self.assertRaisesRegex(TransportError, "serial data timeout; outcome uncertain"):
                    call(session)
                self.assertTrue(session.uncertain)
                self.assertEqual(session.uncertain_reason, "data_timeout")
                count = len(wire.writes)
                with self.assertRaisesRegex(TransportError, "operator recovery required"):
                    session.read_block(20, timeout=.01)
                self.assertEqual(len(wire.writes), count)

    def test_sync_only_ack_is_not_a_data_timeout(self):
        wire = Wire("late")
        session = transport(wire)
        response = session.sync(0, timeout=.01)
        self.assertTrue(response.ack.positive)
        self.assertIsNone(response.data)
        self.assertFalse(session.uncertain)

    @unittest.skipUnless(os.name == "posix", "requires PTY")
    def test_real_pyserial_pty_timeout_and_late_reply(self):
        import pty
        master, slave = pty.openpty()
        stop = threading.Event()
        errors = []

        def device():
            pending = bytearray()
            try:
                while not stop.is_set():
                    if not select.select([master], [], [], .05)[0]:
                        continue
                    pending.extend(os.read(master, 4096))
                    while len(pending) >= 7:
                        size = 7 + ((pending[3] & 15) << 8) + pending[4]
                        if len(pending) < size:
                            break
                        frame = parse_frame(bytes(pending[:size]))
                        del pending[:size]
                        os.write(master, encode_ack(frame))
                        if frame.payload:
                            time.sleep(.08)
                            os.write(master, encode_data(b"\x00stale", 9, src=0x10, dst=0))
            except OSError as exc:
                if not stop.is_set():
                    errors.append(exc)

        thread = threading.Thread(target=device)
        try:
            with SerialSession(os.ttyname(slave), read_timeout=.005) as session:
                thread.start()
                with self.assertRaisesRegex(TransportError, "data timeout"):
                    session.read_block(20, timeout=.03)
                time.sleep(.10)
                with self.assertRaises(TransportError):
                    session.read_block(30, timeout=.03)
        finally:
            stop.set()
            thread.join(1)
            os.close(master)
            os.close(slave)
        self.assertFalse(errors)


class AuthCleanupHardening(unittest.TestCase):
    def test_exact_pw4_cleanup_contract_and_redacted_failures(self):
        for payload, valid in ((b"\xfe\x00", True), (b"\xfe\x001234", True),
                               (b"\xfe\x009999", False), (b"\xfe\x001234x", False)):
            session = Mock()
            session.request.return_value = Response(b"", Frame("ack", 1, b"", positive=True),
                                                    Frame("data", 5, b"", payload), 0)
            if valid:
                deauthenticate(session, "1234")
            else:
                with self.assertRaises(TransportError) as caught:
                    deauthenticate(session, "1234")
                self.assertNotIn("1234", str(caught.exception))
                self.assertNotIn("9999", str(caught.exception))

    def test_cleanup_preserves_original_and_marks_uncertainty(self):
        service = Mock()
        service.authenticate.return_value = SimpleNamespace(ok=True, pw4="1234")
        service.deauthenticate.side_effect = OSError("secret")
        original = RuntimeError("write failed")
        with self.assertRaises(RuntimeError) as caught:
            with authenticated_session(service, SimpleNamespace(), 4):
                raise original
        self.assertIs(caught.exception, original)
        self.assertTrue(original.cleanup_uncertain)
        self.assertNotIn("secret", str(original.__notes__))

    def test_auth_attempt_exception_still_deauthenticates(self):
        service = Mock()
        session = SimpleNamespace()
        def auth(*args):
            session._auth_cleanup_password = "1234"
            raise TransportError("timeout")
        service.authenticate.side_effect = auth
        with self.assertRaises(TransportError):
            with authenticated_session(service, session, 4):
                self.fail("unreachable")
        service.deauthenticate.assert_called_once_with(session, "1234")

    def test_broken_buffer_close_always_closes_socket(self):
        session = SerialWorkerSession("unused")
        session._file = Mock()
        session._file.close.side_effect = BrokenPipeError()
        sock = session._socket = Mock()
        session._rpc = Mock(side_effect=TransportError("original transport"))
        original = RuntimeError("original")
        session.__exit__(RuntimeError, original, None)
        sock.close.assert_called_once()
        self.assertFalse(session.is_open)


class WorkerHardening(unittest.TestCase):
    @contextmanager
    def server(self, physical=None, idle=.2):
        physical = physical or FakePhysicalSession()
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "worker.sock")
            server = SerialWorkerServer(path, "fake", client_idle_timeout=idle,
                                        session_factory=lambda: physical)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.assertTrue(server.ready_event.wait(2))
            try:
                yield server, path, physical
            finally:
                server.stop()
                thread.join(2)
                if server.worker_thread:
                    server.worker_thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertFalse(server.worker_thread.is_alive())

    def test_quiesce_drains_prior_lease_and_resume_admits(self):
        with self.server(idle=2) as (server, path, physical):
            first = SerialWorkerSession(path, 2).__enter__()
            first.request(b"\x7e1234\x04", 1, timeout=.1)
            done = threading.Event()
            result = {}
            def quiesce():
                with SerialWorkerSession(path, 2) as client:
                    result.update(client.quiesce())
                done.set()
            thread = threading.Thread(target=quiesce)
            thread.start()
            self.assertFalse(done.wait(.05))
            first.__exit__(None, None, None)
            self.assertTrue(done.wait(2))
            thread.join()
            self.assertTrue(result["quiesced"])
            self.assertFalse(result["cleanup_uncertain"])
            self.assertFalse(physical.is_open)
            self.assertEqual([op[1] for op in physical.operations if op[0] == "request"][-1], b"\x7e1234\x00")
            with SerialWorkerSession(path, 2) as client:
                self.assertFalse(client.resume()["quiesced"])
                self.assertTrue(client.read_block(20).ok)

    def test_queued_client_timeout_and_expired_mutation_never_execute(self):
        with self.server(idle=2) as (server, path, physical):
            with SerialWorkerSession(path, 2) as first:
                first.ping()
                with self.assertRaises(TransportError):
                    with SerialWorkerSession(path, .05) as second:
                        second.request(b"\x7e1234\x04", 1, timeout=.01)
            with SerialWorkerSession(path, 2) as client:
                client.ping()
            self.assertFalse([op for op in physical.operations if op[0] == "request"])
            sock = socket.socket(socket.AF_UNIX)
            sock.connect(path)
            request = {"version": 1, "id": 1, "method": "request", "deadline": time.monotonic()-1,
                       "params": {"payload_hex": "7e3132333404", "packet": 1}}
            sock.sendall(json.dumps(request).encode()+b"\n")
            self.assertFalse(json.loads(sock.recv(4096))["ok"])
            sock.close()
            self.assertFalse([op for op in physical.operations if op[0] == "request"])

    def test_disconnect_and_idle_lease_cleanup(self):
        for disconnect in (True, False):
            with self.server() as (server, path, physical):
                client = SerialWorkerSession(path, 2).__enter__()
                client.request(b"\x7e1234\x04", 1, timeout=.05)
                if disconnect:
                    client._disconnect()
                else:
                    time.sleep(.3)
                    client._disconnect()
                with SerialWorkerSession(path, 2) as next_client:
                    next_client.ping()
                self.assertIn(("request", b"\x7e1234\x00", 0, 0), physical.operations)
                self.assertFalse(server.cleanup_uncertain)

    def test_cleanup_failure_sticky_and_status_redacted(self):
        physical = FakePhysicalSession()
        original = physical.request
        def fail_cleanup(payload, *args, **kwargs):
            if payload[-1] == 0:
                raise OSError("1234 raw credential")
            return original(payload, *args, **kwargs)
        physical.request = fail_cleanup
        with self.server(physical) as (server, path, _):
            with self.assertRaises(TransportError):
                with SerialWorkerSession(path, 2) as client:
                    client.request(b"\x7e1234\x04", 1, timeout=.05)
            self.assertTrue(server.cleanup_uncertain)
            with self.assertRaises(TransportError):
                with SerialWorkerSession(path, 2) as client:
                    self.assertNotIn("1234", json.dumps({"last_error": client.ping().get("last_error")}))
                    client.quiesce()

    def test_no_read_in_lease_no_write(self):
        with self.server() as (_, path, physical):
            with self.assertRaises(TransportError):
                with SerialWorkerSession(path, 2) as client:
                    client.write_block(50, bytes(70), timeout=.05)
            self.assertFalse([op for op in physical.operations if op[0] == "write"])

    def test_shutdown_drains_active_lease_before_physical_close(self):
        with self.server(idle=2) as (server, path, physical):
            client = SerialWorkerSession(path, 2).__enter__()
            client.request(b"\x7e1234\x04", 1, timeout=.05)
            stopper = threading.Thread(target=server.stop)
            stopper.start()
            self.assertTrue(server.stop_event.wait(1))
            self.assertTrue(physical.is_open)
            client.read_block(50, timeout=.05)
            client.write_block(50, bytes(70), timeout=.05)
            client.read_block(50, timeout=.05)
            client.__exit__(None, None, None)
            stopper.join(2)
            self.assertFalse(physical.is_open)
            ops = [op[0] for op in physical.operations if op[0] != "next_packet"]
            self.assertEqual(ops, ["request", "read", "write", "read", "request"])


class StandaloneCleanupHardening(unittest.TestCase):
    def service(self, fail=False, cleanup_fail=False):
        from open_dachs_manager.mapping import PackRepository
        from open_dachs_manager.auth import AuthResult
        service = SimpleNamespace(pack=PackRepository(), events=[])
        @contextmanager
        def session():
            service.events.append("open")
            try:
                yield SimpleNamespace()
            finally:
                service.events.append("close")
        service.session = session
        service.read_block = lambda *args: SimpleNamespace(ok=True, payload=bytes(70))
        def authenticate(*args):
            service.events.append("auth")
            return AuthResult("test", 0, 4, 4, "1234", "FE 04")
        def cleanup(*args):
            service.events.append("deauth")
            if cleanup_fail:
                raise TransportError("cleanup")
        def write(*args, **kwargs):
            service.events.append("plan" if kwargs.get("dry_run") else "write")
            if fail:
                raise RuntimeError("write failed")
            return SimpleNamespace(written=not kwargs.get("dry_run"),
                                   as_dict=lambda: {"written": True, "readback_ok": True, "error": None})
        service.authenticate, service.deauthenticate, service.write_payload = authenticate, cleanup, write
        return service

    def test_cli_write_and_failure_deauth_inside_lease(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from open_dachs_manager.cli import _run, build_parser
        for fail in (False, True):
            service = self.service(fail)
            args = build_parser().parse_args(["write", "apply", "--key", "Hka_Ew.usAufstellhoehe",
                                             "--value", "100", "--block", "50", "--write-enabled",
                                             "--auth-level", "4"])
            with patch("open_dachs_manager.cli._service", return_value=service), redirect_stdout(StringIO()):
                if fail:
                    with self.assertRaisesRegex(RuntimeError, "write failed"):
                        _run(args)
                else:
                    self.assertEqual(_run(args), 0)
            self.assertEqual(service.events, ["open", "auth", "write", "deauth", "close"])

    def test_cli_plan_never_authenticates_even_with_write_enabled(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from open_dachs_manager.cli import _run, build_parser
        service = self.service()
        args = build_parser().parse_args(["write", "plan", "--key", "Hka_Ew.usAufstellhoehe",
                                         "--value", "100", "--block", "50", "--write-enabled",
                                         "--auth-level", "4"])
        with patch("open_dachs_manager.cli._service", return_value=service), redirect_stdout(StringIO()):
            _run(args)
        self.assertEqual(service.events, ["open", "plan", "close"])

    def test_tui_write_failure_and_cleanup_failure_do_not_clear_staged_change(self):
        from open_dachs_manager.tui import _save
        from open_dachs_manager.mapping import WriteAllowlist
        for write_fail, cleanup_fail in ((True, False), (False, True), (False, False)):
            service = self.service(write_fail, cleanup_fail)
            payload = bytearray(70)
            service.pack.encode_value(payload, "Hka_Ew.usAufstellhoehe", "100", block=50)
            state = {"block": 50, "changed": {"Hka_Ew.usAufstellhoehe"}, "baseline": bytes(70),
                     "payload": payload, "write_enabled": True, "auth_level": 4,
                     "pass4": "", "allowlist": WriteAllowlist()}
            if write_fail or cleanup_fail:
                with self.assertRaises(RuntimeError):
                    _save(service, state)
                self.assertTrue(state["changed"])
            else:
                _save(service, state)
                self.assertFalse(state["changed"])
            self.assertEqual(service.events, ["open", "auth", "write", "deauth", "close"])


class AdditionalWireHardening(unittest.TestCase):
    def test_data_before_ack_and_duplicate_batch_are_uncertain(self):
        for before_ack in (True, False):
            class OutOfOrder(Wire):
                def write(self, raw):
                    result = super().write(raw)
                    if raw[0] == 2 and parse_frame(raw).payload:
                        if before_ack:
                            self.pending.reverse()
                        else:
                            self.pending.append(self.pending[-1])
                    return result
            session = transport(OutOfOrder())
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=.01) if before_ack else session.request(b"\x14", 1, timeout=.01)
            self.assertTrue(session.uncertain)

    def test_tainted_cleanup_does_not_clear_uncertainty_or_log_password(self):
        class CleanupWire(Wire):
            def write(self, raw):
                result = super().write(raw)
                if raw[0] == 2 and parse_frame(raw).payload[:1] == b"\x7e":
                    self.pending[-1] = encode_data(b"\xfe\x001234", self.sequence-1, src=0x10, dst=0)
                return result
        session = transport(CleanupWire())
        session._uncertain = True
        response = session.request(b"\x7e1234\x00", 3, timeout=.01)
        self.assertEqual(response.tx, b"")
        self.assertTrue(session.uncertain)
        with self.assertRaises(TransportError):
            session.read_block(30, timeout=.01)

    def test_sync_requires_length_bound_ack(self):
        class WrongAck(Wire):
            def write(self, raw):
                result = super().write(raw)
                if raw[0] == 2:
                    self.pending[0] = encode_ack(parse_frame(encode_data(b"wrong-length", parse_frame(raw).packet)))
                return result
        session = transport(WrongAck())
        with self.assertRaises(TransportError):
            session.read_block(20, timeout=.01)


class LeaseErrorHardening(unittest.TestCase):
    server = WorkerHardening.server
    def test_dispatch_exception_deauths_before_next_client(self):
        physical = FakePhysicalSession()
        def fail_write(*args, **kwargs):
            physical.operations.append(("failed_write",))
            raise OSError("private 1234")
        physical.write_block = fail_write
        with self.server(physical) as (server, path, _):
            with self.assertRaises(RuntimeError):
                with SerialWorkerSession(path, 2) as client:
                    client.request(b"\x7e1234\x04", 1, timeout=.05)
                    client.read_block(50, timeout=.05)
                    client.write_block(50, bytes(70), timeout=.05)
            with SerialWorkerSession(path, 2) as client:
                status = client.ping()
            self.assertFalse(status["cleanup_uncertain"])
            self.assertNotIn("1234", json.dumps({"last_error": status.get("last_error")}))
            ops = [op[0] for op in physical.operations if op[0] != "next_packet"]
            self.assertEqual(ops, ["request", "read", "failed_write", "request"])

    def test_quiesced_rejects_reads_until_explicit_resume(self):
        with self.server() as (server, path, physical):
            with SerialWorkerSession(path, 2) as client:
                self.assertTrue(client.quiesce()["quiesced"])
            with self.assertRaises(TransportError):
                with SerialWorkerSession(path, 2) as client:
                    client.read_block(20, timeout=.05)
            self.assertFalse([op for op in physical.operations if op[0] == "read"])
            with SerialWorkerSession(path, 2) as client:
                client.resume()
                self.assertTrue(client.read_block(20, timeout=.05).ok)

class QuiescedBarrierTests(unittest.TestCase):
    def test_even_auth0_cannot_reopen_quiesced_device(self):
        with tempfile.TemporaryDirectory() as directory:
            physical = FakePhysicalSession()
            server = SerialWorkerServer(os.path.join(directory, 'worker.sock'), '/dev/fake', session_factory=lambda: physical)
            status = server._dispatch('quiesce', {}, 0)
            self.assertTrue(status['quiesced'])
            for method, params in [('request', {'payload_hex': '7e3132333400', 'packet': 1}), ('sync', {}), ('next_packet', {}), ('read_block', {'block': 20}), ('write_block', {'block': 50, 'payload_hex': '00'})]:
                with self.subTest(method=method), self.assertRaises(TransportError):
                    server._dispatch(method, params, 0)
            self.assertIsNone(server.physical_session)

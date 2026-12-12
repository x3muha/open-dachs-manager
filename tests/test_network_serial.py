"""Experimental network serial (socket://): port rules, transport and worker.

Hardware-free: real loopback TCP sockets against ``tcp_fake_msr2``; the
resolver is stubbed, nothing leaves 127.0.0.1.
"""
import argparse
import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import open_dachs_manager.transport as transport
from open_dachs_manager.mapping import PackRepository
from open_dachs_manager.serial_port import (
    SerialPortError, parse_serial_port, resolve_bridge_addresses, serial_port_argument,
)
from open_dachs_manager.serial_worker import SerialWorkerServer, SerialWorkerSession
from open_dachs_manager.service import DachsService
from open_dachs_manager.transport import SerialSession, TransportError
from tcp_fake_msr2 import FakeMSR2Bridge

FAST_QUIET = 0.05


def getaddrinfo_rows(*addresses):
    return lambda host, port, **kwargs: [
        (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
        for a in addresses
    ]


class PortSpecificationTests(unittest.TestCase):
    def test_device_paths_keep_their_meaning(self):
        for value in ("/dev/ttyUSB0", "/dev/serial/by-id/usb-FTDI_USB__-__Serial-if00-port0", "COM3", "fake"):
            spec = parse_serial_port(value)
            self.assertEqual((spec.kind, spec.value, spec.is_network), ("device", value, False))
            self.assertEqual(spec.label, value)

    def test_accepted_socket_urls_are_canonical(self):
        cases = {
            "socket://192.0.2.10:2323": "socket://192.0.2.10:2323",
            "SOCKET://192.0.2.10:2323": "socket://192.0.2.10:2323",
            "socket://10.1.2.3:1": "socket://10.1.2.3:1",
            "socket://172.16.0.9:65535": "socket://172.16.0.9:65535",
            "socket://127.0.0.1:9": "socket://127.0.0.1:9",
            "socket://169.254.3.4:80": "socket://169.254.3.4:80",
            "socket://[2001:db8::1]:9000": "socket://[2001:db8::1]:9000",
            "socket://[2001:0DB8:0:0:0:0:0:1]:9000": "socket://[2001:db8::1]:9000",
            "socket://[::1]:7": "socket://[::1]:7",
            "socket://[fe80::1]:80": "socket://[fe80::1]:80",
            "socket://[fd00::5]:80": "socket://[fd00::5]:80",
            "socket://Bridge-1.Example.Test:2323": "socket://bridge-1.example.test:2323",
            "socket://localhost:2323": "socket://localhost:2323",
        }
        for value, canonical in cases.items():
            with self.subTest(value=value):
                spec = parse_serial_port(value)
                self.assertEqual((spec.kind, spec.value), ("socket", canonical))
                self.assertTrue(spec.is_network)
                self.assertNotIn("192.0.2", spec.label)
                self.assertNotIn("bridge", spec.label)

    def test_rejected_urls_and_values(self):
        rejected = [
            "loop://", "loop://logging=debug", "spy:///dev/ttyUSB0", "alt://socket://192.0.2.1:5", "file:///dev/ttyUSB0",
            "hwgrep://0403", "cp2110://x", "rfc2217://192.0.2.1:2217", "RFC2217://192.0.2.1:2217?ign_set_control",
            "http://192.0.2.1:80", "://192.0.2.1:5",
            "socket://", "socket://192.0.2.1", "socket://192.0.2.1:", "socket://:2323", "socket://192.0.2.1:0",
            "socket://192.0.2.1:65536", "socket://192.0.2.1:99999999", "socket://192.0.2.1:abc",
            "socket://192.0.2.1:023", "socket://192.0.2.1:-5", "socket://192.0.2.1:+5", "socket://192.0.2.1:2323:1",
            "socket://192.0.2.1:2323?logging=debug", "socket://192.0.2.1:2323?", "socket://192.0.2.1:2323/",
            "socket://192.0.2.1:2323/x", "socket://192.0.2.1:2323#f", "socket://user@192.0.2.1:2323",
            "socket://user:pw@192.0.2.1:2323", "socket://192.0.2.1:2323\\x", "socket://192.0.2.1 :2323",
            "socket://192.0.2.1:2323 ", " socket://192.0.2.1:2323", "socket://192.0.2.1:2323\n", "socket://192.0.2.1:2323\x00",
            "socket://192.0.2.1:2323\t", "socket://b\u00fccke.test:2323", "socket://bridge.test:\u0661",
            "socket://::1:99", "socket://[::1]", "socket://[::1]:", "socket://[2001:db8::g]:5", "socket://[1.2.3.4]:5",
            "socket://[fe80::1%25eth0]:80", "socket://[fe80::1%eth0]:80", "socket://[::ffff:8.8.8.8]:80",
            "socket://127.1:23", "socket://0x7f.1:23", "socket://1.2.3:23", "socket://192.0.2.256:23",
            "socket://010.1.1.1:23", "socket://bridge.test.:23", "socket://-bridge.test:23", "socket://bridge_x.test:23",
            "socket://" + "a" * 64 + ".test:23", "socket://" + "a." * 130 + "test:23", "socket://" + "a" * 300 + ":23",
            "socket://0.0.0.0:23", "socket://[::]:23", "socket://224.0.0.1:23", "socket://[ff02::1]:23",
            "socket://8.8.8.8:23", "socket://[2606:4700::1111]:23", "socket://93.184.216.34:23",
            "", "socket://127.0.0.1:1\u2028", "/dev/tty\x00USB0", "/dev/ttyUSB0\n",
        ]
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(SerialPortError) as caught:
                    parse_serial_port(value)
                self.assertTrue(str(caught.exception))
        for value in (None, 5, b"/dev/ttyUSB0", ["x"]):
            with self.subTest(value=value):
                with self.assertRaises(SerialPortError):
                    parse_serial_port(value)

    def test_routable_target_needs_explicit_permission(self):
        value = "socket://93.184.216.34:23"
        with self.assertRaisesRegex(SerialPortError, "OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST"):
            parse_serial_port(value)
        self.assertEqual(parse_serial_port(value, allow_routable=True).host, "93.184.216.34")
        with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST": "1"}):
            self.assertTrue(parse_serial_port(value).is_network)
            with self.assertRaises(SerialPortError):  # the permission never opens non-unicast targets
                parse_serial_port("socket://224.0.0.1:23")
        for wrong in ("true", "yes", "0", "", "2"):
            with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST": wrong}):
                with self.assertRaises(SerialPortError):
                    parse_serial_port(value)

    def test_hostname_every_resolved_address_is_checked(self):
        spec = parse_serial_port("socket://bridge.example.test:2323")
        ok = getaddrinfo_rows("192.0.2.7", "2001:db8::7", "192.0.2.7")
        self.assertEqual(resolve_bridge_addresses(spec, resolver=ok), ["192.0.2.7", "2001:db8::7"])
        for rows in (("192.0.2.7", "93.184.216.34"), ("93.184.216.34",), ("2606:4700::1111", "10.0.0.1"),
                     ("::ffff:8.8.8.8",), ("0.0.0.0",)):
            with self.subTest(rows=rows):
                with self.assertRaises(SerialPortError):
                    resolve_bridge_addresses(spec, resolver=getaddrinfo_rows(*rows))
        with self.assertRaisesRegex(SerialPortError, "keine Adresse"):
            resolve_bridge_addresses(spec, resolver=lambda *a, **k: [])

        def failing(*a, **k):
            raise socket.gaierror("no such host")

        with self.assertRaisesRegex(SerialPortError, "nicht aufgelöst"):
            resolve_bridge_addresses(spec, resolver=failing)
        self.assertEqual(resolve_bridge_addresses(spec, resolver=getaddrinfo_rows("93.184.216.34"), allow_routable=True),
                         ["93.184.216.34"])
        literal = parse_serial_port("socket://192.0.2.9:5")
        self.assertEqual(resolve_bridge_addresses(literal, resolver=failing), ["192.0.2.9"])  # literal: no lookup

    def test_dns_rebinding_between_connects_is_caught(self):
        spec = parse_serial_port("socket://bridge.example.test:2323")
        self.assertEqual(resolve_bridge_addresses(spec, resolver=getaddrinfo_rows("192.0.2.7")), ["192.0.2.7"])
        with self.assertRaises(SerialPortError):
            resolve_bridge_addresses(spec, resolver=getaddrinfo_rows("93.184.216.34"))

    def test_argparse_type_gives_clean_german_error(self):
        self.assertEqual(serial_port_argument("/dev/ttyUSB0"), "/dev/ttyUSB0")
        self.assertEqual(serial_port_argument("SOCKET://192.0.2.1:5"), "socket://192.0.2.1:5")
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            serial_port_argument("loop://")
        self.assertIn("ungültiger serieller Anschluss", str(caught.exception))
        self.assertNotIn("Traceback", str(caught.exception))


class StartupValidationTests(unittest.TestCase):
    def _fails(self, build_parser, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            build_parser().parse_args(argv)
        self.assertEqual(caught.exception.code, 2)
        text = err.getvalue()
        self.assertIn("ungültiger serieller Anschluss", text)
        self.assertNotIn("Traceback", text)
        return text

    def test_worker_cli_and_web_reject_invalid_ports(self):
        from open_dachs_manager import cli, serial_worker, web
        for builder, argv in ((serial_worker.build_parser, lambda bad: ["--port", bad]),
                              (cli.build_parser, lambda bad: ["--port", bad, "doctor"]),
                              (web.build_parser, lambda bad: ["--serial-port", bad])):
            for bad in ("loop://x", "socket://user:secret@192.0.2.1:5", "socket://8.8.8.8:23", "rfc2217://192.0.2.1:5"):
                with self.subTest(builder=builder.__module__, bad=bad):
                    text = self._fails(builder, argv(bad))
                    self.assertNotIn("secret", text)
        self.assertEqual(serial_worker.build_parser().parse_args(["--port", "socket://192.0.2.1:2323"]).port,
                         "socket://192.0.2.1:2323")
        self.assertEqual(web.build_parser().parse_args(["--serial-port", "socket://192.0.2.1:2323"]).serial_port,
                         "socket://192.0.2.1:2323")

    def test_environment_default_is_validated_too(self):
        from open_dachs_manager import serial_worker
        with mock.patch.dict(os.environ, {"OPEN_DACHS_SERIAL_PORT": "alt://x"}):
            self._fails(serial_worker.build_parser, [])

    def test_doctor_checks_syntax_only_and_never_connects(self):
        from open_dachs_manager import cli
        bridge = FakeMSR2Bridge().start()
        self.addCleanup(bridge.stop)
        out = io.StringIO()
        args = cli.build_parser().parse_args(["--port", bridge.url, "--direct-serial", "doctor", "--json"])
        with contextlib.redirect_stdout(out):
            cli._run(args)
        report = json.loads(out.getvalue())
        self.assertEqual(report["serial_transport_kind"], "socket")
        self.assertTrue(report["serial_exists"])
        self.assertEqual(bridge.connections, 0)

    def test_worker_status_has_transport_kind_without_host(self):
        server = SerialWorkerServer(Path(tempfile.gettempdir()) / "unused.sock", "socket://192.0.2.50:2323")
        status = server._status(0.0)
        self.assertEqual(status["transport_kind"], "socket")
        self.assertNotIn("192.0.2.50", str(status))
        device = SerialWorkerServer(Path(tempfile.gettempdir()) / "unused.sock", "/dev/ttyUSB0")
        self.assertEqual(device._status(0.0)["port"], "/dev/ttyUSB0")
        self.assertEqual(device._status(0.0)["transport_kind"], "device")

    def test_backup_metadata_never_contains_the_bridge_address(self):
        service = DachsService("socket://192.0.2.50:2323", 19200, 0.9, PackRepository())
        self.assertEqual(service.port, "socket://192.0.2.50:2323")
        self.assertNotIn("192.0.2.50", service.port_spec.label)


class NetworkTransportTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(transport, "NETWORK_QUIET_SECONDS", FAST_QUIET)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bridge(self, **kwargs):
        bridge = FakeMSR2Bridge(**kwargs).start()
        self.addCleanup(bridge.stop)
        return bridge

    def test_normal_block_read_and_socket_options(self):
        block22 = bytearray(70)
        block22[23] = 7  # service code byte
        bridge = self.bridge(blocks={22: bytes(block22)})
        service = DachsService(bridge.url, 19200, 0.9, PackRepository())
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            result, fields = service.decoded_block(session, 22)
            self.assertTrue(result.ok)
            self.assertEqual(next(f for f in fields if f.key == "Hka_Bd.bStoerung").raw, 7)
            sock = session._serial._socket
            self.assertEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 1)
            self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 1)
            self.assertEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE), 30)
            for _ in range(5):
                self.assertTrue(session.read_block(20).ok)
            self.assertFalse(session.uncertain)
        self.assertEqual(bridge.mutating_frames(), [])

    def test_baudrate_is_not_passed_to_socket_handler(self):
        bridge = self.bridge()
        with mock.patch.object(transport.serial, "serial_for_url", wraps=transport.serial.serial_for_url) as spy:
            with SerialSession(bridge.url, baud=19200):
                pass
        self.assertEqual(set(spy.call_args.kwargs), {"timeout", "write_timeout"})
        self.assertTrue(spy.call_args.args[0].startswith("socket://127.0.0.1:"))

    def test_in_waiting_is_only_used_as_truth_value(self):
        import inspect
        for line in inspect.getsource(transport).splitlines():
            if "in_waiting" in line and "def " not in line and not line.strip().startswith(("#", '"""')):
                self.assertIn('getattr(self._serial, "in_waiting", 0)', line)
                self.assertTrue(line.strip().startswith(("if ", "or ")) or "not getattr" in line, line)
        bridge = self.bridge()
        with SerialSession(bridge.url) as session:  # pyserial reports 0/1 for sockets, never a byte count
            self.assertIn(session._serial.in_waiting, (0, 1))

    def test_fragmented_replies_do_not_latch(self):
        bridge = self.bridge(chunk=1, chunk_pause=0.002)
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            for block in (20, 22, 24):
                self.assertTrue(session.read_block(block, timeout=2.0).ok)
            self.assertFalse(session.uncertain)

    def test_latency_and_jitter_within_timeout_do_not_latch(self):
        jitter = [0.02, 0.15, 0.05, 0.1, 0.03, 0.12]
        bridge = self.bridge(latency=lambda index: jitter[index % len(jitter)])
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            for block in range(20, 26):
                self.assertTrue(session.read_block(block, timeout=0.9).ok)
            self.assertFalse(session.uncertain)

    def test_stall_beyond_timeout_latches_without_retry(self):
        for action, reason in (("silent", "ack_timeout"), ("ack_only", "data_timeout")):
            with self.subTest(action=action):
                bridge = self.bridge(script=lambda ctx, a=action: a if ctx.index == 2 or a == "silent" and ctx.index == 1 else None)
                with SerialSession(bridge.url, read_timeout=0.02) as session:
                    with self.assertRaises(TransportError):
                        session.read_block(20, timeout=0.2)
                    self.assertEqual(session.uncertain_reason, reason)
                    before = len(bridge.frames)
                    with self.assertRaisesRegex(TransportError, "uncertain"):
                        session.read_block(20, timeout=0.2)
                    self.assertEqual(len(bridge.frames), before)  # nothing was sent after the latch

    def test_peer_drop_mid_frame_latches_read_failed_and_never_writes_again(self):
        bridge = self.bridge(script=lambda ctx: "drop_mid_frame" if ctx.index == 2 else None)
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=0.5)
            self.assertEqual(session.uncertain_reason, "read_failed")
            sent = len(bridge.frames)
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=0.5)
            self.assertEqual(len(bridge.frames), sent)

    def test_peer_drop_between_exchanges_latches_before_any_write(self):
        for reset in (False, True):
            with self.subTest(reset=reset):
                bridge = self.bridge()
                with SerialSession(bridge.url, read_timeout=0.02) as session:
                    self.assertTrue(session.read_block(20).ok)
                    bridge.kick(reset=reset)
                    time.sleep(0.1)
                    sent = len(bridge.frames)
                    with self.assertRaises(TransportError):
                        session.read_block(20)
                    self.assertEqual(session.uncertain_reason, "read_failed")
                    self.assertEqual(len(bridge.frames), sent)

    def test_peer_drop_after_ack_before_reply_and_before_ack(self):
        for action in ("drop_after_ack", "reset_after_ack", "drop_before_ack", "reset_before_ack"):
            with self.subTest(action=action):
                bridge = self.bridge(script=lambda ctx, a=action: a if ctx.index == 2 else None)
                with SerialSession(bridge.url, read_timeout=0.02) as session:
                    with self.assertRaises(TransportError):
                        session.read_block(20, timeout=0.5)
                    self.assertIn(session.uncertain_reason, {"read_failed", "write_failed"})

    def test_stale_bytes_right_after_connect_are_discarded_by_settle_window(self):
        bridge = self.bridge(greeting=b"\x02garbage\x15\x00\xff" * 3)
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            self.assertTrue(session.read_block(20).ok)
            self.assertFalse(session.uncertain)

    def test_settle_window_uses_real_default_quiet_time(self):
        with mock.patch.object(transport, "NETWORK_QUIET_SECONDS", 0.5):
            bridge = self.bridge()
            started = time.monotonic()
            with SerialSession(bridge.url):
                self.assertGreaterEqual(time.monotonic() - started, 0.5)

    def test_endless_burst_after_connect_is_refused(self):
        bridge = self.bridge()
        stop = threading.Event()

        def flood():
            while not stop.is_set():
                with bridge._lock:
                    sockets = list(bridge._sockets)
                for sock in sockets:
                    with contextlib.suppress(OSError):
                        sock.sendall(b"xx")
                time.sleep(0.005)

        thread = threading.Thread(target=flood, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1.0)
        self.addCleanup(stop.set)
        with mock.patch.object(transport, "NETWORK_SETTLE_MAX_SECONDS", 0.3):
            with self.assertRaisesRegex(TransportError, "keeps sending"):
                SerialSession(bridge.url).__enter__()

    def test_stale_bytes_after_a_request_keep_the_existing_latch(self):
        bridge = self.bridge(script=lambda ctx: ("extra_after_reply", b"\x02late") if ctx.index == 2 else None)
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=0.5)
            self.assertTrue(session.uncertain)
            sent = len(bridge.frames)
            with self.assertRaisesRegex(TransportError, "uncertain"):
                session.read_block(20)
            self.assertEqual(len(bridge.frames), sent)
        bridge = self.bridge(script=lambda ctx: ("junk_before_ack", b"\x02\x01") if ctx.index == 1 else None)
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            with self.assertRaises(TransportError):
                session.read_block(20, timeout=0.5)
            self.assertTrue(session.uncertain)

    def test_pending_input_between_exchanges_is_still_pending_not_link_loss(self):
        bridge = self.bridge()
        with SerialSession(bridge.url, read_timeout=0.02) as session:
            self.assertTrue(session.read_block(20).ok)
            with bridge._lock:
                bridge._sockets[0].sendall(b"\x02x")
            time.sleep(0.05)
            with self.assertRaisesRegex(TransportError, "pending"):
                session.read_block(20)
            self.assertEqual(session.uncertain_reason, "pending_input")

    def test_open_failures_are_clean_transport_errors(self):
        bridge = FakeMSR2Bridge().start()
        port = bridge.port
        bridge.stop()
        with self.assertRaises(TransportError) as caught:
            SerialSession(f"socket://127.0.0.1:{port}").__enter__()
        self.assertIn("cannot connect to network serial", str(caught.exception))
        with mock.patch.object(transport.serial, "serial_for_url", side_effect=transport.serial.SerialException("timed out")):
            with self.assertRaisesRegex(TransportError, "timed out"):
                SerialSession("socket://192.0.2.1:2323").__enter__()
        with mock.patch("open_dachs_manager.serial_port.default_resolver", getaddrinfo_rows("93.184.216.34")):
            with self.assertRaisesRegex(TransportError, "öffentlich routbar"):
                SerialSession("socket://bridge.example.test:23").__enter__()

    def test_hostname_connects_to_the_checked_literal_only(self):
        bridge = self.bridge()
        resolver = mock.Mock(side_effect=getaddrinfo_rows("127.0.0.1"))
        with mock.patch("open_dachs_manager.serial_port.default_resolver", resolver), \
                mock.patch.object(transport.serial, "serial_for_url", wraps=transport.serial.serial_for_url) as spy:
            with SerialSession(f"socket://bridge.example.test:{bridge.port}") as session:
                self.assertTrue(session.read_block(20).ok)
        self.assertEqual(resolver.call_count, 1)
        self.assertEqual(spy.call_args.args[0], f"socket://127.0.0.1:{bridge.port}")

    def test_device_path_behaviour_is_untouched(self):
        with mock.patch.object(transport.serial, "Serial") as serial_class:
            session = SerialSession("/dev/ttyUSB0", baud=19200, read_timeout=0.02)
            session.__enter__()
        serial_class.assert_called_once_with(
            exclusive=True, port="/dev/ttyUSB0", baudrate=19200, bytesize=8, parity="N", stopbits=1,
            timeout=0.02, write_timeout=1.0)
        self.assertIsNone(session.settle_quiet)
        serial_class.return_value.reset_input_buffer.assert_not_called()


class NetworkWorkerTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(transport, "NETWORK_QUIET_SECONDS", FAST_QUIET)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def start_worker(self, bridge, **kwargs):
        sock = str(Path(self.dir.name) / "w.sock")
        server = SerialWorkerServer(sock, bridge.url, read_timeout=0.02, **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.assertTrue(server.ready_event.wait(5))
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.stop)
        return server, sock

    def test_worker_lease_reads_over_tcp_and_is_single_client_of_the_bridge(self):
        bridge = FakeMSR2Bridge().start()
        self.addCleanup(bridge.stop)
        server, sock = self.start_worker(bridge)
        for _ in range(3):
            with SerialWorkerSession(sock, queue_timeout=5) as lease:
                self.assertTrue(lease.read_block(20, timeout=0.9).ok)
                self.assertTrue(lease.read_block(22, timeout=0.9).ok)
        with SerialWorkerSession(sock, queue_timeout=5) as lease:
            status = lease.ping()
        self.assertEqual(status["transport_kind"], "socket")
        self.assertEqual(status["port"], "socket://(Adresse nicht angezeigt)")
        self.assertNotIn("127.0.0.1", str(status))
        self.assertTrue(status["serial_open"])
        self.assertFalse(status["transport_uncertain"])
        self.assertEqual(bridge.connections, 1)

    def test_lost_bridge_latches_worker_without_recovery_when_disabled(self):
        bridge = FakeMSR2Bridge().start()
        self.addCleanup(bridge.stop)
        server, sock = self.start_worker(bridge)
        with SerialWorkerSession(sock, queue_timeout=5) as lease:
            self.assertTrue(lease.read_block(20, timeout=0.9).ok)
        bridge.kick()
        time.sleep(0.1)
        with self.assertRaises(TransportError):
            with SerialWorkerSession(sock, queue_timeout=5) as lease:
                lease.read_block(20, timeout=0.9)
        sent = len(bridge.frames)
        with SerialWorkerSession(sock, queue_timeout=5) as lease:
            status = lease.ping()
        with self.assertRaises(TransportError):
            with SerialWorkerSession(sock, queue_timeout=5) as lease:
                lease.read_block(20, timeout=0.9)
        self.assertTrue(status["transport_uncertain"])
        self.assertEqual(status["origin_reason"]["reason"], "read_failed")
        self.assertEqual(len(bridge.frames), sent)
        self.assertEqual(bridge.connections, 1)
        self.assertEqual(status["reconnect_budget_remaining"], None)

    def test_unreachable_bridge_at_worker_start_is_a_clean_transport_error(self):
        bridge = FakeMSR2Bridge().start()
        url = bridge.url
        bridge.stop()
        server = SerialWorkerServer(str(Path(self.dir.name) / "x.sock"), url)
        with self.assertRaises(TransportError):
            server.serve_forever()
        from open_dachs_manager import serial_worker
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = serial_worker.main(["--socket", str(Path(self.dir.name) / "y.sock"), "--port", url,
                                       "--state-dir", self.dir.name])
        self.assertEqual(code, 1)
        self.assertIn("Netzwerk-Brücke nicht nutzbar", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()

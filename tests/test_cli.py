"""Hardware-free tests for the open-dachs command line (status, network, faults)."""

import io
import json
import os
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from open_dachs_manager import cli
from open_dachs_manager.cli_status import collect_status, format_seconds
from open_dachs_manager.mapping import PackRepository
from open_dachs_manager.transport import TransportError

PACK = PackRepository()


def wire_response(payload, positive=True):
    return SimpleNamespace(
        ack=SimpleNamespace(positive=positive),
        data=SimpleNamespace(payload=bytes(payload)),
        elapsed_ms=0.5,
        crc_errors=0,
        protocol_errors=0,
    )


def block22(service_raw=0, release_byte=0xFF):
    payload = bytearray(80)
    PACK.encode_value(payload, "Hka_Bd.bStoerung", str(service_raw), raw_mode=True, block=22)
    PACK.encode_value(
        payload, "Hka_Bd.UHka_Frei.usFreigabe", str(release_byte << 8 | 0xFF), raw_mode=True, block=22
    )
    return bytes(payload)


def block24(motor=16, engine_c=65):
    payload = bytearray(70)
    PACK.encode_value(payload, "Hka_Mw1.bMotorStatus", str(motor), raw_mode=True, block=24)
    PACK.encode_value(payload, "Hka_Mw1.Temp.sbMotor", str(engine_c), block=24)
    return bytes(payload)


class FakeSession:
    def __init__(self, fake):
        self.fake = fake
        self.packet = 0

    def next_packet(self):
        self.packet += 1
        return self.packet

    def request(self, payload, packet=None, timeout=0.9, cpu=0):
        payload = bytes(payload)
        self.fake.requests.append((payload, cpu))
        if payload[:1] != b"\x02":
            raise AssertionError("status must only read: " + payload.hex())
        if payload == bytes([0x02, 0x0E, 0xA1, 0x01]):
            return wire_response(bytes([0x82, 0x0E, 0xA1, 0x01, self.fake.ram_release]))
        if payload == bytes([0x02, 0x1B, 0x5A, 0x01]):
            return wire_response(bytes([0x82, 0x1B, 0x5A, 0x01, 0]))
        if payload == bytes([0x02, 0x0F, 0x0E, 0x04]):
            if self.fake.counter_error:
                raise TransportError("counter offline")
            return wire_response(
                bytes([0x82, 0x0F, 0x0E, 0x04]) + self.fake.counter.to_bytes(4, "little")
            )
        raise AssertionError("unexpected RAM read " + payload.hex())


class FakeService:
    def __init__(self):
        self.pack = PACK
        self.timeout = 0.9
        self.requests = []
        self.reads = []
        self.ram_release = 0xFF
        self.block22_release = None  # None = same as RAM byte
        self.counter = 3 * 3600 + 5 * 60 + 7
        self.counter_error = False
        self.service_raw = 0
        self.block22_ok = True
        self.network_fail_cpu = None
        self.sessions = 0

    @contextmanager
    def session(self):
        self.sessions += 1
        yield FakeSession(self)

    def read_block(self, _session, block, cpu=0):
        self.reads.append((cpu, block))
        if block == 22:
            payload = block22(
                self.service_raw,
                self.ram_release if self.block22_release is None else self.block22_release,
            )
        elif block == 24:
            payload = block24()
        elif cpu and block in (16, 20, 21):
            payload = bytes({16: 18, 20: 59, 21: 56}[block])
        else:
            raise AssertionError(f"unexpected block {block}")
        ok = not (block == 22 and not self.block22_ok) and cpu != self.network_fail_cpu
        data = SimpleNamespace(payload=payload) if ok else None
        response = SimpleNamespace(data=data, elapsed_ms=1.0, crc_errors=0, protocol_errors=0)
        return SimpleNamespace(
            block=block, cpu=cpu, ok=ok, status=payload[0] if ok else None,
            payload=payload if ok else b"", response=response, packet=0,
        )

    def decoded_block(self, session, block, cpu=0):
        result = self.read_block(session, block, cpu)
        return result, (self.pack.display_fields(block, result.payload) if result.ok else [])


def run_cli(argv, service=None):
    out, err = io.StringIO(), io.StringIO()
    patcher = patch.object(cli, "_service", return_value=service) if service else patch.object(cli, "_service")
    with patcher, redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:  # argparse usage errors
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class StatusTests(unittest.TestCase):
    def test_status_json_reports_all_sections_read_only(self):
        service = FakeService()
        code, out, _err = run_cli(["status", "--json"], service)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["schema"], "open-dachs-cli-status/v1")
        self.assertTrue(data["complete"])
        self.assertEqual(data["service_code"]["code"], 0)
        self.assertEqual(data["motor_status"]["raw"], 16)
        self.assertTrue(data["run_release"]["enabled"])
        self.assertTrue(data["run_release"]["block22_consistent"])
        self.assertEqual(data["runtime_counter"]["counter_text"], "3:05:07")
        self.assertEqual(data["runtime_counter"]["semantics"], "active_runtime_seconds")
        self.assertEqual(data["temperatures"]["items"][0]["value_c"], 65.0)
        self.assertNotIn("network_protection", data)
        self.assertTrue(service.requests)
        self.assertTrue(all(request[0][:1] == b"\x02" and request[1] == 0 for request in service.requests))
        self.assertEqual(service.sessions, 1)

    def test_status_text_shows_service_code_plain_text_and_off_state(self):
        service = FakeService()
        service.service_raw = 23
        service.ram_release = 0x00
        service.block22_release = 0x40
        code, out, _err = run_cli(["status"], service)
        self.assertEqual(code, 0)
        self.assertIn("SC 123", out)
        self.assertIn("Abgastemperatur am Dachs-Austritt", out)
        self.assertEqual(out.count("Abgastemperatur am Dachs-Austritt"), 1)
        self.assertIn("AUS (Byte 0x00)", out)
        self.assertIn("WARNUNG: RAM 0x0ea1 und Block 22 widersprechen sich", out)
        self.assertIn("Laufzeitzähler", out)

    def test_status_section_failure_is_failed_closed_with_exit_three(self):
        service = FakeService()
        service.counter_error = True
        service.block22_ok = False
        code, out, _err = run_cli(["status", "--json"], service)
        self.assertEqual(code, 3)
        data = json.loads(out)
        self.assertFalse(data["complete"])
        self.assertFalse(data["runtime_counter"]["available"])
        self.assertIn("counter offline", data["runtime_counter"]["error"])
        self.assertFalse(data["service_code"]["available"])
        # Without block 22 the cross-check cannot be made, but the RAM byte is still shown.
        self.assertIsNone(data["run_release"]["block22_consistent"])
        self.assertTrue(data["motor_status"]["available"])

    def test_status_rejects_negative_ack_for_release_byte(self):
        service = FakeService()
        session = FakeSession(service)
        original = session.request

        def request(payload, *args, **kwargs):
            if bytes(payload) == bytes([0x02, 0x0E, 0xA1, 0x01]):
                return wire_response(bytes([0x82, 0x0E, 0xA1, 0x01, 0xFF]), positive=False)
            return original(payload, *args, **kwargs)

        session.request = request
        snapshot = collect_status(service, session)
        self.assertFalse(snapshot["run_release"]["available"])
        self.assertIn("ACK", snapshot["run_release"]["error"])

    def test_status_network_adds_block21_summary_for_both_cpus(self):
        service = FakeService()
        code, out, _err = run_cli(["status", "--network", "--json"], service)
        self.assertEqual(code, 0)
        targets = json.loads(out)["network_protection"]["targets"]
        self.assertEqual([t["cpu"] for t in targets], [1, 2])
        self.assertIn((1, 21), service.reads)
        self.assertEqual(len(targets[0]["fields"]), 9)

    def test_format_seconds_does_not_wrap_at_24_hours(self):
        self.assertEqual(format_seconds(25 * 3600 + 61), "25:01:01")
        self.assertEqual(format_seconds(-5), "0:00:00")


class NetworkCommandTests(unittest.TestCase):
    def test_network_reads_requested_targets_only(self):
        service = FakeService()
        code, out, _err = run_cli(["network", "--cpu", "2", "--blocks", "16,21", "--json"], service)
        self.assertEqual(code, 0)
        self.assertEqual(service.reads, [(2, 16), (2, 21)])
        records = json.loads(out)
        self.assertEqual([(r["cpu"], r["block"]) for r in records], [(2, 16), (2, 21)])
        self.assertTrue(all(r["fields"] for r in records))

    def test_network_text_and_partial_failure(self):
        service = FakeService()
        service.network_fail_cpu = 1
        code, out, _err = run_cli(["network"], service)
        self.assertEqual(code, 3)
        self.assertIn("[CPU 1 · Block 21]", out)
        self.assertIn("nicht verfügbar", out)
        self.assertIn("[CPU 2 · Block 21]", out)

    def test_network_rejects_unreviewed_cpu_and_block_before_serial_access(self):
        for argv in (["network", "--cpu", "0"], ["network", "--cpu", "3"],
                     ["network", "--blocks", "17"], ["network", "--blocks", "256"],
                     ["network", "--blocks", "0x15,abc"]):
            service = FakeService()
            code, _out, err = run_cli(argv, service)
            self.assertEqual(code, 2, argv)
            self.assertIn("ERROR", err)
            self.assertEqual(service.sessions, 0)


class FaultsTests(unittest.TestCase):
    def test_faults_code_lookup_is_offline_and_exact(self):
        code, out, _err = run_cli(["faults", "--code", "123"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines()[0].split(":")[0], "SC 123")
        code, out, _err = run_cli(["faults", "--code", "123", "--json"])
        items = json.loads(out)["items"]
        self.assertEqual([item["code"] for item in items], [123])

    def test_faults_search_limit_and_empty_result(self):
        code, out, _err = run_cli(["faults", "--search", "abgas", "--limit", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(len([line for line in out.splitlines() if line.startswith("SC ")]), 2)
        self.assertIn("--limit erhöhen", out)
        code, out, _err = run_cli(["faults", "--search", "qqqqnichtvorhanden"])
        self.assertEqual(code, 3)
        self.assertIn("keine Treffer", out)

    def test_faults_validation(self):
        for argv in (["faults", "--code", "0"], ["faults", "--code", "70000"],
                     ["faults", "--limit", "0"], ["faults", "--limit", "501"]):
            code, _out, err = run_cli(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("ERROR", err)


class ExitCodeAndHelpTests(unittest.TestCase):
    def test_every_command_has_working_help(self):
        commands = ["doctor", "list-blocks", "list-keys", "watch", "status", "network", "faults",
                    "read block", "read decoded", "auth", "backup create", "write set",
                    "write plan", "write apply", "tui"]
        for command in commands:
            code, out, _err = run_cli([*command.split(), "--help"])
            self.assertEqual(code, 0, command)
            self.assertIn("usage: open-dachs", out)
        code, out, _err = run_cli(["--help"])
        self.assertIn("Exit-Codes", out)
        self.assertIn("OPEN_DACHS_PASS4", out)

    def test_usage_errors_exit_two(self):
        for argv in ([], ["bogus"], ["read", "block"], ["status", "--nope"]):
            code, _out, _err = run_cli(argv)
            self.assertEqual(code, 2, argv)

    def test_value_errors_exit_two_and_runtime_errors_exit_one(self):
        code, _out, err = run_cli(["read", "block", "--block", "256"], FakeService())
        self.assertEqual(code, 2)
        self.assertIn("ERROR", err)
        code, _out, err = run_cli(["write", "apply", "--key", "x", "--value", "1"], FakeService())
        self.assertEqual(code, 2)
        self.assertIn("--write-enabled", err)
        service = FakeService()
        service.session = lambda: (_ for _ in ()).throw(TransportError("worker down"))
        code, _out, err = run_cli(["status"], service)
        self.assertEqual(code, 1)
        self.assertIn("worker down", err)
        service.session = lambda: (_ for _ in ()).throw(PermissionError("nope"))
        code, _out, _err = run_cli(["status"], service)
        self.assertEqual(code, 1)

    def test_block_numbers_above_255_are_rejected_everywhere(self):
        for argv in (["read", "block", "--block", "256"], ["read", "decoded", "--blocks", "20,256"],
                     ["backup", "create", "--blocks", "300"], ["list-keys", "--block", "256"]):
            service = FakeService()
            code, _out, err = run_cli(argv, service)
            self.assertEqual(code, 2, argv)
            self.assertIn("ERROR", err)
            self.assertEqual(service.sessions, 0)

    def test_keyboard_interrupt_exits_130(self):
        with patch.object(cli, "_run", side_effect=KeyboardInterrupt), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["doctor"]), 130)


class Pass4EnvTests(unittest.TestCase):
    def test_pass4_falls_back_to_environment_without_printing_it(self):
        args = cli.build_parser().parse_args(["auth", "--level", "3"])
        seen = {}

        def fake_auth(service, session, level, pass4):
            seen["pass4"] = pass4

            @contextmanager
            def manager():
                yield SimpleNamespace(ok=True, as_dict=lambda reveal=False: {"ok": True, "pass4": "****"})
            return manager()

        out = io.StringIO()
        with patch.dict(os.environ, {cli.PASS4_ENV: "4711"}), \
                patch.object(cli, "_service", return_value=FakeService()), \
                patch.object(cli, "authenticated_session", fake_auth), redirect_stdout(out):
            self.assertEqual(cli._run(args), 0)
        self.assertEqual(seen["pass4"], "4711")
        self.assertNotIn("4711", out.getvalue())

    def test_explicit_pass4_wins_over_environment(self):
        args = cli.build_parser().parse_args(["auth", "--level", "3", "--pass4", "1111"])
        seen = {}

        def fake_auth(service, session, level, pass4):
            seen["pass4"] = pass4

            @contextmanager
            def manager():
                yield SimpleNamespace(ok=True, as_dict=lambda reveal=False: {"ok": True})
            return manager()

        with patch.dict(os.environ, {cli.PASS4_ENV: "4711"}), \
                patch.object(cli, "_service", return_value=FakeService()), \
                patch.object(cli, "authenticated_session", fake_auth), redirect_stdout(io.StringIO()):
            cli._run(args)
        self.assertEqual(seen["pass4"], "1111")


class WatchAndBackupJsonTests(unittest.TestCase):
    def test_watch_json_emits_one_object_per_line(self):
        class WatchSession:
            def request(self, payload, packet, timeout):
                return SimpleNamespace(
                    ack=SimpleNamespace(positive=True), elapsed_ms=2.0, crc_errors=0, protocol_errors=0
                )

        class WatchService(FakeService):
            @contextmanager
            def session(self):
                yield WatchSession()

        code, out, _err = run_cli(["watch", "--count", "2", "--interval", "0", "--json"], WatchService())
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual([row["packet"] for row in rows], [0, 1])
        self.assertTrue(all(row["ack"] is True for row in rows))

    def test_backup_json_summary(self):
        import tempfile

        class BackupService(FakeService):
            def backup(self, _session, blocks, decode=True):
                return {"successful_blocks": len(blocks), "requested_blocks": len(blocks), "failed_blocks": 0}

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "b.json")
            code, out, _err = run_cli(
                ["backup", "create", "--blocks", "20,22", "--output", target, "--json"], BackupService()
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["successful_blocks"], 2)
            self.assertTrue(os.path.exists(target))


class DoctorExitTests(unittest.TestCase):
    def test_doctor_reports_failure_with_exit_one_when_worker_is_missing(self):
        code, out, _err = run_cli(["--serial-socket", "/nonexistent/odm.sock", "doctor", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["serial_worker"])


if __name__ == "__main__":
    unittest.main()

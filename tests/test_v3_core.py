import json
import http.client
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from open_dachs_manager import __version__
from open_dachs_manager.mapping import PackRepository, WriteAllowlist
from open_dachs_manager.auth import AuthResult, authenticate, calculate_pw4
from open_dachs_manager.service import (
    BACKUP_PAYLOAD_LENGTHS,
    BACKUP_TARGETS,
    DachsService,
    protected_sc123_write_offsets,
    write_json_atomic,
)
from open_dachs_manager.maintenance import (
    MAINTENANCE_CONFIRMATION,
    MAINTENANCE_DEMO_CONFIRMATION,
    checklist_definition,
    fuel_type_from_block24,
    maintenance_fuel_check,
    maintenance_status,
    report_comparison,
    report_html,
    report_pdf,
    report_text_lines,
    supplemental_definition,
    validate_protocol,
)
from open_dachs_manager.web import (
    APIRequestConflictError,
    DASHBOARD_OPERATING_HOURS_PER_START_KEY,
    DASHBOARD_RUNTIME_24H_KEY,
    DEFAULT_DASHBOARD_SERIES,
    DEFAULT_FAST_MONITOR_BLOCKS,
    DEFAULT_HISTORY_SAMPLE_INTERVAL,
    DEFAULT_SLOW_MONITOR_BLOCKS,
    OPERATING_HOURS_PER_START_BLOCK,
    OPERATING_HOURS_PER_START_KEY,
    DachsHTTPServer,
    DachsWebApp,
    DachsStore,
    HISTORY_MEASUREMENT_KEYS,
    HISTORY_SERIES,
    POWER_TARGET_LIMITS_KW,
    RAM_TELEMETRY_FIELDS,
    DASHBOARD_RAM_TELEMETRY_KEY,
    DASHBOARD_SOOT_REGENERATION_KEY,
    SOOT_REGENERATION_FIELDS,
    SOOT_REGENERATION_TYPE_BLOCK,
    SOOT_REGENERATION_TYPE_KEY,
    soot_regeneration_status,
    soot_regeneration_supported,
    RUNTIME_24H_REQUEST,
    RUNTIME_24H_SHUTDOWN_SECONDS,
    PowerTargetRangeError,
    init_users,
    normalize_base_path,
    operating_hours_per_start,
    ram_telemetry_request,
    ram_telemetry_status,
    ram_telemetry_unavailable,
    runtime_24h_status,
    soot_filter_estimate,
    controller_clock_status,
    web_monitor_field_visible,
)
from open_dachs_manager.transport import (
    BlockResult,
    Frame,
    Response,
    SerialSession,
    TransportError,
    encode_ack,
    encode_data,
    parse_frame,
)


class FakeSerial:
    def __init__(self):
        self.is_open = True
        self.writes = []
        self.read_queue = deque()

    def write(self, data):
        self.writes.append(bytes(data))
        if not data or data[0] != 0x02:
            return len(data)
        request = parse_frame(bytes(data))
        self.read_queue.append(encode_ack(request))
        if request.payload:
            # Status 0 followed by a small deterministic block payload.
            self.read_queue.append(encode_data(
                b"\x00\xAA",
                request.packet,
                src=request.raw[2],
                dst=request.raw[1],
            ))
        return len(data)

    def read(self, _size):
        return self.read_queue.popleft() if self.read_queue else b""

    def close(self):
        self.is_open = False


class NoisySerial(FakeSerial):
    def write(self, data):
        self.writes.append(bytes(data))
        if not data or data[0] != 0x02:
            return len(data)
        request = parse_frame(bytes(data))
        self.read_queue.append(encode_ack(request))
        if request.payload:
            invalid = bytearray(encode_data(
                b"\x00\xAA",
                request.packet,
                src=request.raw[2],
                dst=request.raw[1],
            ))
            invalid[-1] ^= 1
            self.read_queue.append(bytes(invalid))
            self.read_queue.append(encode_data(
                b"\x00\xAA",
                request.packet,
                src=request.raw[2],
                dst=request.raw[1],
            ))
        return len(data)


class SyntheticMaintenanceService(DachsService):
    """Deterministic, hardware-free service for the 42-target maintenance flow."""

    def __init__(self, pack, *, failed=(), fuel_raw=8):
        super().__init__("synthetic", 19200, 0.9, pack)
        self.failed = set(failed)
        self.fuel_raw = fuel_raw
        self.sessions = 0
        self.reads = []
        self.writes = []

    @contextmanager
    def session(self):
        self.sessions += 1
        yield object()

    def read_block(self, _session, block, cpu=0):
        target = (cpu, block)
        self.reads.append(target)
        payload = bytearray(BACKUP_PAYLOAD_LENGTHS.get(target, 70))
        if target == (0, 20):
            self.pack.encode_value(
                payload, "Hka_Bd_Stat.uchSeriennummer", "1234567890", block=20
            )
        elif target == (0, 22):
            self.pack.encode_value(
                payload,
                "Hka_Bd.ulBetriebssekunden",
                str(1234 * 3600),
                raw_mode=True,
                block=22,
            )
        elif target == (0, 24):
            self.pack.encode_value(
                payload,
                "Hka_Mw1.bKraftstofftyp",
                str(self.fuel_raw),
                raw_mode=True,
                block=24,
            )
        elif target == (0, 100):
            payload[34] = 0xA8
            payload[36] = 0xA1
            payload[37] = 0x5A
        elif target == (0, 104):
            payload[0] = 0xA1
        ok = target not in self.failed
        response = SimpleNamespace(
            elapsed_ms=1.25, crc_errors=0, protocol_errors=0
        )
        return SimpleNamespace(
            ok=ok,
            payload=bytes(payload) if ok else b"",
            status=0 if ok else None,
            response=response,
        )

    def authenticate(self, _session, level, _pass4):
        return SimpleNamespace(
            ok=True,
            granted_level=level,
            serial_number="1234567890",
        )

    def write_payload(
        self, _session, block, before, after, changed_keys, _allowlist, dry_run
    ):
        self.writes.append(
            (block, bytes(before), bytes(after), tuple(changed_keys), dry_run)
        )
        return SimpleNamespace(
            as_dict=lambda: {
                "block": block,
                "written": True,
                "write_attempted": True,
                "readback_ok": True,
                "ack_positive": True,
                "changed_keys": list(changed_keys),
            }
        )


class CoreTests(unittest.TestCase):
    def test_generator_target_is_a_slow_polled_writable_startpage_value(self):
        pack = PackRepository(service_codes_file="")
        payload = bytearray(70)
        pack.encode_value(payload, "Hka_Ew.usSollGenerator", "5.2", block=50)

        self.assertEqual(payload[8:10], (5200).to_bytes(2, "little"))
        values = {field.key: field.value for field in pack.decode(50, bytes(payload))}
        self.assertEqual(values["Hka_Ew.usSollGenerator"], 5.2)
        self.assertIn(50, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertIn(
            ("wirkleistung_soll", "Wirkleistung Soll", 50, "Hka_Ew.usSollGenerator", "kW", "#d97706"),
            DEFAULT_DASHBOARD_SERIES,
        )
        self.assertTrue(web_monitor_field_visible(50, "Hka_Ew.usSollGenerator"))
        self.assertFalse(web_monitor_field_visible(50, "Hka_Ew.Res[0]"))

    def test_dashboard_generator_target_always_uses_checked_live_write(self):
        class RecordingApp:
            def write_block(self, *args):
                self.args = args
                return {"written": True}

        app = RecordingApp()
        result = DachsWebApp.write_power_target(app, "admin", "5.2")

        self.assertTrue(result["written"])
        self.assertEqual(app.args, (
            "admin",
            50,
            [{"key": "Hka_Ew.usSollGenerator", "value": "5.2"}],
            4,
            "",
            True,
        ))

    def test_operating_hours_per_start_uses_native_block_38_value(self):
        recorded_at = "2026-11-24T09:30:00+00:00"

        def metric(raw=38, value=3.8, *, timestamp=recorded_at, block=38, key=None):
            return operating_hours_per_start([
                {
                    "block": block,
                    "key": key or OPERATING_HOURS_PER_START_KEY,
                    "raw": raw,
                    "value": value,
                    "unit": "Bh/Start",
                    "recorded_at": timestamp,
                },
                # Former Block-22 inputs must never influence the native value.
                {"block": 22, "key": "Hka_Bd.ulBetriebssekunden", "raw": 999999},
                {"block": 22, "key": "Hka_Bd.ulAnzahlStarts", "raw": 1},
            ])

        result = metric()
        self.assertTrue(result["available"])
        self.assertEqual(result["value"], 3.8)
        self.assertEqual(result["raw"], 38)
        self.assertEqual(result["source_block"], OPERATING_HOURS_PER_START_BLOCK)
        self.assertEqual(result["source_key"], OPERATING_HOURS_PER_START_KEY)
        self.assertEqual(result["recorded_at"], recorded_at)
        for kwargs in (
            {"raw": -1, "value": -0.1},
            {"raw": 256, "value": 25.6},
            {"raw": True, "value": 0.1},
            {"raw": 38, "value": 3.9},
            {"raw": 38, "value": float("nan")},
            {"timestamp": ""},
            {"block": 22},
            {"key": "Motbel250[0].bFehlstartfaktor"},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(metric(**kwargs)["available"])
        self.assertFalse(operating_hours_per_start([])["available"])
        self.assertIn(OPERATING_HOURS_PER_START_BLOCK, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertTrue(
            web_monitor_field_visible(
                OPERATING_HOURS_PER_START_BLOCK, OPERATING_HOURS_PER_START_KEY
            )
        )
        self.assertFalse(
            web_monitor_field_visible(
                OPERATING_HOURS_PER_START_BLOCK,
                "Motbel250[0].bFehlstartfaktor",
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            row = {
                "block": OPERATING_HOURS_PER_START_BLOCK,
                "key": OPERATING_HOURS_PER_START_KEY,
                "label": "Betriebsstunden je Start",
                "raw": 38,
                "value": 3.8,
                "unit": "Bh/Start",
                "recorded_at": recorded_at,
            }
            app.live_values[(
                OPERATING_HOURS_PER_START_BLOCK, OPERATING_HOURS_PER_START_KEY
            )] = row
            live = app.live()
            self.assertEqual(live["operating_hours_per_start"]["value"], 3.8)
            self.assertIn(row, live["values"])

    def test_runtime_24h_counter_is_exactly_validated_and_remaining_time_is_clamped(self):
        def response(counter, *, prefix=b"\x82\x0f\x0e\x04", positive=True):
            return Response(
                tx=b"",
                ack=Frame("ack", 1, b"", positive=positive),
                data=Frame(
                    "data", 1, b"", prefix + int(counter).to_bytes(4, "little")
                ),
                elapsed_ms=61.27,
            )

        status = runtime_24h_status(response(1739), "2026-10-24T07:00:00+00:00")
        self.assertEqual(status["counter_seconds"], 1739)
        self.assertEqual(status["remaining_run_seconds"], 84631)
        self.assertEqual(status["shutdown_threshold_seconds"], 86370)
        self.assertEqual(status["counter_address"], "0x0f0e")
        self.assertFalse(status["wall_clock_countdown"])
        self.assertFalse(status["threshold_reached"])
        self.assertEqual(status["night_shutdown_gate_seconds"], 21600)
        self.assertEqual(status["remaining_to_night_gate_seconds"], 19861)
        self.assertFalse(status["night_shutdown_gate_reached"])
        self.assertEqual(status["rtt_ms"], 61.3)

        reached = runtime_24h_status(
            response(RUNTIME_24H_SHUTDOWN_SECONDS + 10),
            "2026-10-24T07:00:01+00:00",
        )
        self.assertEqual(reached["remaining_run_seconds"], 0)
        self.assertTrue(reached["threshold_reached"])
        self.assertEqual(reached["remaining_to_night_gate_seconds"], 0)
        self.assertTrue(reached["night_shutdown_gate_reached"])
        for invalid in (
            response(1, positive=False),
            response(1, prefix=b"\x82\x0f\x0f\x04"),
        ):
            with self.assertRaises(TransportError):
                runtime_24h_status(invalid, "2026-10-24T07:00:00+00:00")

    def test_runtime_24h_reader_retries_one_torn_sample_and_uses_cpu_zero(self):
        class Session:
            def __init__(self, values=(255, 0, 256)):
                self.values = iter(values)
                self.packet = 0
                self.calls = []

            def next_packet(self):
                self.packet += 1
                return self.packet

            def request(self, payload, packet, timeout, cpu):
                self.calls.append((payload, packet, timeout, cpu))
                counter = next(self.values)
                return Response(
                    tx=b"",
                    ack=Frame("ack", packet, b"", positive=True),
                    data=Frame(
                        "data", packet, b"",
                        b"\x82\x0f\x0e\x04" + counter.to_bytes(4, "little"),
                    ),
                    elapsed_ms=1.0,
                )

        session = Session()
        status = DachsWebApp._read_runtime_24h(
            session, "2026-10-24T07:00:00+00:00"
        )
        self.assertEqual(status["counter_seconds"], 256)
        self.assertEqual(status["validated_samples"], 3)
        self.assertEqual(
            session.calls,
            [
                (RUNTIME_24H_REQUEST, 1, 0.9, 0),
                (RUNTIME_24H_REQUEST, 2, 0.9, 0),
                (RUNTIME_24H_REQUEST, 3, 0.9, 0),
            ],
        )

        reset = DachsWebApp._read_runtime_24h(
            Session((1739, 0, 0)), "2026-10-24T07:00:01+00:00"
        )
        self.assertEqual(reset["counter_seconds"], 0)
        self.assertEqual(reset["validated_samples"], 3)

    def test_ram_telemetry_allowlist_is_exactly_three_read_only_cpu0_fields(self):
        self.assertEqual(
            [field["key"] for field in RAM_TELEMETRY_FIELDS],
            ["CPU0.RAM.0x00222e", "CPU0.RAM.0x000dca", "CPU0.RAM.0x001ad4"],
        )
        by_key = {field["key"]: field for field in RAM_TELEMETRY_FIELDS}
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x00222e"]), b"\x02\x22\x2e\x02")
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x000dca"]), b"\x02\x0d\xca\x02")
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x001ad4"]), b"\x02\x1a\xd4\x02")
        self.assertTrue(by_key["CPU0.RAM.0x000dca"]["signed"])
        self.assertFalse(by_key["CPU0.RAM.0x00222e"]["signed"])
        self.assertFalse(by_key["CPU0.RAM.0x001ad4"]["signed"])
        self.assertEqual(by_key["CPU0.RAM.0x000dca"]["confidence"], "mittel")
        for field in RAM_TELEMETRY_FIELDS:
            self.assertEqual(field["length"], 2)
            self.assertEqual(field["unit"], "W")
            # Service 0x02 is a pure RAM read; no write service is ever built.
            self.assertEqual(ram_telemetry_request(field)[0], 0x02)
        with self.assertRaises(ValueError):
            ram_telemetry_request({"key": "x", "address": 0x10000, "length": 2})
        with self.assertRaises(ValueError):
            ram_telemetry_request({"key": "x", "address": 0x10, "length": 65})

    def test_ram_telemetry_decodes_signed_and_unsigned_and_fails_closed(self):
        by_key = {field["key"]: field for field in RAM_TELEMETRY_FIELDS}

        def response(payload, *, positive=True):
            return Response(
                tx=b"",
                ack=Frame("ack", 1, b"", positive=positive),
                data=Frame("data", 1, b"", payload),
                elapsed_ms=42.26,
            )

        target = ram_telemetry_status(
            by_key["CPU0.RAM.0x00222e"],
            response(b"\x82\x22\x2e\x02" + (5000).to_bytes(2, "little")),
            "2026-10-24T16:00:00+00:00",
        )
        self.assertTrue(target["available"])
        self.assertEqual(target["value"], 5000)
        self.assertEqual(target["raw"], 5000)
        self.assertEqual(target["unit"], "W")
        self.assertEqual(target["address"], "0x00222e")
        self.assertEqual(target["rtt_ms"], 42.3)
        self.assertEqual(target["recorded_at"], "2026-10-24T16:00:00+00:00")
        self.assertIsNone(target["error"])

        negative = ram_telemetry_status(
            by_key["CPU0.RAM.0x000dca"],
            response(b"\x82\x0d\xca\x02" + (-300).to_bytes(2, "little", signed=True)),
            "2026-10-24T16:00:00+00:00",
        )
        self.assertEqual(negative["value"], -300)
        self.assertEqual(negative["raw"], 0xFED4)
        self.assertTrue(negative["signed"])
        self.assertEqual(negative["confidence"], "mittel")

        # The unsigned fields never flip sign for high raw values.
        high = ram_telemetry_status(
            by_key["CPU0.RAM.0x001ad4"],
            response(b"\x82\x1a\xd4\x02\xd4\xfe"),
            "2026-10-24T16:00:00+00:00",
        )
        self.assertEqual(high["value"], 0xFED4)

        for invalid in (
            response(b"\x82\x22\x2e\x02\x88\x13", positive=False),
            response(b"\x82\x22\x2f\x02\x88\x13"),
            response(b"\x82\x22\x2e\x04\x88\x13\x00\x00"),
            response(b"\x82\x22\x2e\x02\x88"),
            response(b"\x82\x22\x2e\x02\x88\x13\x00"),
            response(b""),
        ):
            with self.assertRaises(TransportError):
                ram_telemetry_status(by_key["CPU0.RAM.0x00222e"], invalid, "2026-10-24T16:00:00+00:00")

        unavailable = ram_telemetry_unavailable(by_key["CPU0.RAM.0x00222e"], error="timeout")
        self.assertFalse(unavailable["available"])
        self.assertIsNone(unavailable["value"])
        self.assertEqual(unavailable["error"], "timeout")

    def test_ram_telemetry_reader_isolates_failures_and_live_api_exposes_fields(self):
        class Session:
            def __init__(self):
                self.packet = 0
                self.calls = []

            def next_packet(self):
                self.packet += 1
                return self.packet

            def request(self, payload, packet, timeout, cpu):
                self.calls.append((payload, packet, timeout, cpu))
                if payload == b"\x02\x0d\xca\x02":
                    raise TransportError("Timeout")
                if payload == b"\x02\x1a\xd4\x02":
                    body = b"\x82\x1a\xd4\x02\x7c\x15"  # 5500 W
                else:
                    body = b"\x82\x22\x2e\x02\x88\x13"  # 5000 W
                return Response(
                    tx=b"",
                    ack=Frame("ack", packet, b"", positive=True),
                    data=Frame("data", packet, b"", body),
                    elapsed_ms=1.0,
                )

        session = Session()
        results = DachsWebApp._read_ram_telemetry(session, "2026-10-24T16:00:00+00:00")
        self.assertEqual(
            [call[0] for call in session.calls],
            [b"\x02\x22\x2e\x02", b"\x02\x0d\xca\x02", b"\x02\x1a\xd4\x02"],
        )
        self.assertTrue(all(call[3] == 0 and call[2] == 0.9 for call in session.calls))
        self.assertEqual(results["CPU0.RAM.0x00222e"]["value"], 5000)
        self.assertEqual(results["CPU0.RAM.0x001ad4"]["value"], 5500)
        failed = results["CPU0.RAM.0x000dca"]
        self.assertFalse(failed["available"])
        self.assertIsNone(failed["value"])
        self.assertIn("Timeout", failed["error"])
        self.assertEqual(failed["recorded_at"], "2026-10-24T16:00:00+00:00")

        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            live = app.live()
            self.assertEqual(
                [item["key"] for item in live["ram_telemetry"]],
                ["CPU0.RAM.0x00222e", "CPU0.RAM.0x000dca", "CPU0.RAM.0x001ad4"],
            )
            self.assertTrue(all(item["available"] is False for item in live["ram_telemetry"]))
            self.assertTrue(all(item["value"] is None for item in live["ram_telemetry"]))
            # A stale/failed read never resurfaces an older value.
            with app.state_lock:
                app.ram_telemetry = results
            stale = app.live()["ram_telemetry"]
            self.assertEqual(stale[0]["value"], 5000)
            self.assertIsNone(stale[1]["value"])
            self.assertEqual(stale[1]["label"], "Abgas-Regelkorrektur")

    def test_soot_regeneration_allowlist_and_type_gate(self):
        self.assertEqual(
            [field["key"] for field in SOOT_REGENERATION_FIELDS],
            ["CPU0.RAM.0x000db3", "CPU0.RAM.0x000de6", "CPU0.RAM.0x000d82"],
        )
        by_key = {field["key"]: field for field in SOOT_REGENERATION_FIELDS}
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x000db3"]), b"\x02\x0d\xb3\x01")
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x000de6"]), b"\x02\x0d\xe6\x02")
        self.assertEqual(ram_telemetry_request(by_key["CPU0.RAM.0x000d82"]), b"\x02\x0d\x82\x01")
        for field in SOOT_REGENERATION_FIELDS:
            self.assertEqual(ram_telemetry_request(field)[0], 0x02)
            self.assertFalse(field["signed"])
        # Gate: the mapped Block-24 type byte (RAM 0x000f0a) bit 3.
        self.assertEqual(SOOT_REGENERATION_TYPE_KEY, "Hka_Mw1.bKraftstofftyp")
        self.assertEqual(SOOT_REGENERATION_TYPE_BLOCK, 24)
        for oil in (0x08, 0x0A, 0x09, 0x0B):
            self.assertTrue(soot_regeneration_supported(oil))
        for other in (0x00, 0xC0, 0xD0, 0x80, 0x07, 0xFF & ~0x08):
            self.assertFalse(soot_regeneration_supported(other))
        for unknown in (None, "", "x", -1, 256, True):
            self.assertIsNone(soot_regeneration_supported(unknown))

    def test_soot_regeneration_decodes_all_states_and_fails_closed(self):
        def fields(state, since, during, counter):
            packed = since | (during << 8)
            return {
                "CPU0.RAM.0x000db3": {"available": True, "raw": state},
                "CPU0.RAM.0x000de6": {"available": True, "raw": packed},
                "CPU0.RAM.0x000d82": {"available": True, "raw": counter},
            }

        at = "2026-10-24T16:00:00+00:00"
        idle = soot_regeneration_status(0x08, fields(0, 150, 0, 2), at)
        self.assertTrue(idle["available"])
        self.assertTrue(idle["supported"])
        self.assertEqual(idle["type_code"], 0x08)
        self.assertEqual(idle["state"], 0)
        self.assertEqual(idle["state_label"], "inaktiv")
        self.assertEqual(idle["minutes_since_regeneration"], 150)
        self.assertEqual(idle["minutes_until_next"], 30)
        self.assertFalse(idle["regeneration_due"])
        self.assertEqual(idle["minutes_in_regeneration"], 0)
        self.assertEqual(idle["minutes_remaining"], 12)
        self.assertEqual(idle["interruptions"], 2)
        self.assertFalse(idle["interruption_latched"])
        self.assertEqual(idle["interval_minutes"], 180)
        self.assertEqual(idle["duration_minutes"], 12)
        self.assertEqual(idle["interruption_limit"], 5)
        self.assertEqual(idle["semantics"], "active_runtime_minutes")
        self.assertEqual(
            idle["raw"],
            {"0x000db3": 0, "0x000de6": 150, "0x000de7": 0, "0x000d82": 2},
        )
        self.assertEqual(idle["recorded_at"], at)
        self.assertIsNone(idle["error"])

        due = soot_regeneration_status(0x0A, fields(0, 200, 0, 0), at)
        self.assertTrue(due["regeneration_due"])
        self.assertEqual(due["minutes_until_next"], 0)
        boundary = soot_regeneration_status(0x0A, fields(0, 180, 0, 0), at)
        self.assertTrue(boundary["regeneration_due"])

        running = soot_regeneration_status(0x08, fields(1, 0, 7, 0x84), at)
        self.assertEqual(running["state"], 1)
        self.assertEqual(running["state_label"], "Regeneration läuft")
        self.assertEqual(running["minutes_in_regeneration"], 7)
        self.assertEqual(running["minutes_remaining"], 5)
        # Bit 7 is the per-standstill latch, bits 0..6 the counter.
        self.assertEqual(running["interruptions"], 4)
        self.assertTrue(running["interruption_latched"])
        self.assertEqual(running["raw"]["0x000d82"], 0x84)
        over = soot_regeneration_status(0x08, fields(1, 0, 20, 0x7F), at)
        self.assertEqual(over["minutes_remaining"], 0)
        self.assertEqual(over["interruptions"], 127)
        self.assertFalse(over["interruption_latched"])

        interrupted = soot_regeneration_status(0x08, fields(2, 0, 0, 5), at)
        self.assertEqual(interrupted["state"], 2)
        self.assertIn("unterbrochen", interrupted["state_label"])
        self.assertEqual(interrupted["interruptions"], 5)

        # Fail closed: unknown state byte, unsupported type, unreadable type,
        # or any single missing/failed read -> no derived values at all.
        unknown_state = soot_regeneration_status(0x08, fields(3, 10, 0, 0), at)
        self.assertFalse(unknown_state["available"])
        self.assertIsNone(unknown_state["state"])
        self.assertIsNone(unknown_state["minutes_until_next"])
        self.assertIn("nicht belegt", unknown_state["error"])
        self.assertEqual(unknown_state["raw"]["0x000db3"], 3)

        gas = soot_regeneration_status(0xC0, fields(1, 0, 7, 0), at)
        self.assertFalse(gas["available"])
        self.assertFalse(gas["supported"])
        self.assertEqual(gas["type_code"], 0xC0)
        self.assertIsNone(gas["state"])
        self.assertIn("nicht unterstützt", gas["error"])

        no_type = soot_regeneration_status(None, fields(1, 0, 7, 0), at)
        self.assertFalse(no_type["available"])
        self.assertIsNone(no_type["supported"])
        self.assertIsNone(no_type["type_code"])
        self.assertIn("Typcode", no_type["error"])

        partial = fields(1, 0, 7, 0)
        partial["CPU0.RAM.0x000d82"] = {"available": False, "raw": None, "error": "Timeout"}
        failed = soot_regeneration_status(0x08, partial, at)
        self.assertFalse(failed["available"])
        self.assertTrue(failed["supported"])
        self.assertIsNone(failed["state"])
        self.assertIsNone(failed["minutes_remaining"])
        self.assertIn("Unterbrechungszähler", failed["error"])
        self.assertIn("Timeout", failed["error"])
        self.assertEqual(failed["raw"], {})
        missing = soot_regeneration_status(0x08, {}, at)
        self.assertFalse(missing["available"])
        self.assertIn("nicht gelesen", missing["error"])

    def test_soot_regeneration_reader_gates_on_live_type_code_and_live_api(self):
        class Session:
            def __init__(self):
                self.packet = 0
                self.calls = []

            def next_packet(self):
                self.packet += 1
                return self.packet

            def request(self, payload, packet, timeout, cpu):
                self.calls.append((payload, packet, timeout, cpu))
                bodies = {
                    b"\x02\x0d\xb3\x01": b"\x82\x0d\xb3\x01\x01",
                    b"\x02\x0d\xe6\x02": b"\x82\x0d\xe6\x02\x00\x09",
                    b"\x02\x0d\x82\x01": b"\x82\x0d\x82\x01\x81",
                }
                return Response(
                    tx=b"",
                    ack=Frame("ack", packet, b"", positive=True),
                    data=Frame("data", packet, b"", bodies[payload]),
                    elapsed_ms=1.0,
                )

        at = "2026-10-24T16:00:00+00:00"
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            initial = app.live()["soot_filter_regeneration"]
            self.assertFalse(initial["available"])
            self.assertIsNone(initial["supported"])
            self.assertIsNone(initial["state"])

            # No type code in the live cache: no RAM read is issued.
            session = Session()
            status = app._read_soot_regeneration(session, at)
            self.assertEqual(session.calls, [])
            self.assertIsNone(status["supported"])
            self.assertFalse(status["available"])

            # Gas type code: still no RAM read, explicit "unsupported".
            with app.state_lock:
                app.live_values[(24, "Hka_Mw1.bKraftstofftyp")] = {
                    "block": 24, "key": "Hka_Mw1.bKraftstofftyp", "raw": 0xC0,
                }
            status = app._read_soot_regeneration(session, at)
            self.assertEqual(session.calls, [])
            self.assertFalse(status["supported"])
            self.assertFalse(status["available"])
            self.assertEqual(status["type_code"], 0xC0)

            # Oil type with soot filter bit: exactly the three reads, CPU 0.
            with app.state_lock:
                app.live_values[(24, "Hka_Mw1.bKraftstofftyp")]["raw"] = 0x0A
            status = app._read_soot_regeneration(session, at)
            self.assertEqual(
                [call[0] for call in session.calls],
                [b"\x02\x0d\xb3\x01", b"\x02\x0d\xe6\x02", b"\x02\x0d\x82\x01"],
            )
            self.assertTrue(all(call[3] == 0 and call[2] == 0.9 for call in session.calls))
            self.assertTrue(status["available"])
            self.assertEqual(status["state"], 1)
            self.assertEqual(status["minutes_in_regeneration"], 9)
            self.assertEqual(status["minutes_remaining"], 3)
            self.assertEqual(status["minutes_since_regeneration"], 0)
            self.assertEqual(status["interruptions"], 1)
            self.assertTrue(status["interruption_latched"])

            with app.state_lock:
                app.soot_regeneration = status
            live = app.live()["soot_filter_regeneration"]
            self.assertEqual(live["state_label"], "Regeneration läuft")
            self.assertEqual(live["raw"]["0x000de7"], 9)
            json.dumps(live)
            # The estimated exhaust-temperature soot_filter field stays separate.
            self.assertIn("soot_filter", app.live())
            self.assertIn("percent", app.live()["soot_filter"])

    def test_generator_target_uses_source_ranges_for_known_fuel_types(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)

            class FuelService:
                fuel_raw = 8
                ok = True

                def read_block(self, _session, block):
                    self.last_block = block
                    payload = bytearray(70)
                    payload[54] = self.fuel_raw
                    return SimpleNamespace(ok=self.ok, payload=bytes(payload))

            service = FuelService()
            app.service = service

            def encoded_target(value):
                payload = bytearray(70)
                app.pack.encode_value(payload, "Hka_Ew.usSollGenerator", str(value), block=50)
                return bytes(payload)

            for fuel_raw, (minimum, maximum) in POWER_TARGET_LIMITS_KW.items():
                service.fuel_raw = fuel_raw
                for accepted in (minimum, maximum):
                    with self.subTest(fuel_raw=fuel_raw, accepted=accepted):
                        app._validate_power_target_changes(
                            object(), 50,
                            [{"key": "Hka_Ew.usSollGenerator", "value": accepted}],
                            encoded_target(accepted),
                        )
                        self.assertEqual(service.last_block, 24)
                for rejected in (minimum - 0.1, maximum + 0.1):
                    with self.subTest(fuel_raw=fuel_raw, rejected=rejected):
                        with self.assertRaises(PowerTargetRangeError):
                            app._validate_power_target_changes(
                                object(), 50,
                                [{"key": "Hka_Ew.usSollGenerator", "value": rejected}],
                                encoded_target(rejected),
                            )

            for unbounded in (0, 9, 11, 176, 192, 208, 77):
                service.fuel_raw = unbounded
                with self.subTest(unbounded=unbounded):
                    app._validate_power_target_changes(
                        object(), 50,
                        [{"key": "Hka_Ew.usSollGenerator", "value": 5.7}],
                        encoded_target(5.7),
                    )

            service.ok = False
            with self.assertRaisesRegex(RuntimeError, "konnte nicht gelesen werden"):
                app._validate_power_target_changes(
                    object(), 50,
                    [{"key": "Hka_Ew.usSollGenerator", "value": 5.0}],
                    encoded_target(5.0),
                )
            service.ok = True
            original_decode = app.pack.decode
            app.pack.decode = lambda block, payload: (
                [] if block == 24 else original_decode(block, payload)
            )
            try:
                with self.assertRaisesRegex(RuntimeError, "nicht dekodiert"):
                    app._validate_power_target_changes(
                        object(), 50,
                        [{"key": "Hka_Ew.usSollGenerator", "value": 5.0}],
                        encoded_target(5.0),
                    )
            finally:
                app.pack.decode = original_decode

    def test_generator_target_is_validated_before_auth_and_write(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            target_payload = bytearray(70)
            app.pack.encode_value(target_payload, "Hka_Ew.usSollGenerator", "4.7", block=50)

            class RecordingService:
                def __init__(self):
                    self.calls = []
                    self.fuel_ok = True

                @contextmanager
                def session(self):
                    yield object()

                def read_block(self, _session, block):
                    self.calls.append(("read", block))
                    if block == 50:
                        return SimpleNamespace(ok=True, payload=bytes(target_payload))
                    payload = bytearray(70)
                    payload[54] = 8
                    return SimpleNamespace(ok=self.fuel_ok, payload=bytes(payload))

                def authenticate(self, _session, level, _pass4):
                    self.calls.append(("auth", level))
                    return SimpleNamespace(ok=True, granted_level=level)

                def write_payload(self, *_args, **_kwargs):
                    self.calls.append(("write", 50))
                    return SimpleNamespace(as_dict=lambda: {
                        "written": True,
                        "readback_ok": True,
                        "error": None,
                    })

            service = RecordingService()
            app.service = service
            created = app.store.create_api_token("admin", "EDOMI Leistung", ["write"])
            principal = app.store.authenticate_api_token(created["token"])
            app.set_api_settings({"write_enabled": True, "auth_level": 4})
            with self.assertRaises(PowerTargetRangeError):
                app.execute_api_set_value(principal, {
                    "block": 50,
                    "key": "Hka_Ew.usSollGenerator",
                    "value": 5.7,
                    "request_id": "oil-too-high",
                })
            self.assertEqual(service.calls, [("read", 50), ("read", 24)])
            self.assertEqual(app.store.audits(), [])
            with app.store.database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0], 1)

            service.calls.clear()
            result = app.execute_api_set_value(principal, {
                "block": 50,
                "key": "Hka_Ew.usSollGenerator",
                "value": 5.3,
                "request_id": "oil-valid",
            })
            self.assertTrue(result["ok"])
            self.assertEqual(
                service.calls,
                [("read", 50), ("read", 24), ("auth", 4), ("write", 50)],
            )

            service.calls.clear()
            service.fuel_ok = False
            with self.assertRaisesRegex(RuntimeError, "konnte nicht gelesen werden"):
                app.write_block(
                    "api:test", 50,
                    [{"key": "Hka_Ew.usSollGenerator", "value": 5.0}],
                    4, "", True,
                )
            self.assertEqual(service.calls, [("read", 50), ("read", 24)])

    def test_multiple_users_roles_passwords_and_sessions_are_managed(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(
                directory,
                admin_password="AdminPasswort123",
                guest_password="GastPasswort123",
            )
            app = DachsWebApp(data_dir=directory, interval=60)
            admin_token = app.login("admin", "AdminPasswort123")[0]
            guest_token = app.login("gast", "GastPasswort123")[0]

            app.change_password("gast", "GastPasswort123", "EigenesPasswort456")
            self.assertIsNone(app.session_user(guest_token))
            self.assertIsNotNone(app.login("gast", "EigenesPasswort456"))
            with self.assertRaises(PermissionError):
                app.change_guest_password("admin", "falsch", "NeuesGastPasswort456")

            app.change_guest_password("admin", "AdminPasswort123", "NeuesGastPasswort456")
            created = app.create_user("edomi", "EDOMIStartPasswort123", "guest")
            self.assertEqual(created["role"], "guest")
            updated = app.update_user("admin", "edomi", {
                "role": "admin", "enabled": True, "password": "EDOMINeuesPasswort456",
            })
            self.assertEqual(updated["role"], "admin")
            self.assertIsNotNone(app.login("edomi", "EDOMINeuesPasswort456"))
            app.delete_user("admin", "edomi")
            self.assertIsNone(app.login("edomi", "EDOMINeuesPasswort456"))

            self.assertIsNone(app.login("gast", "GastPasswort123"))
            self.assertIsNotNone(app.login("gast", "NeuesGastPasswort456"))
            self.assertEqual(app.session_user(admin_token)["role"], "admin")
            with self.assertRaises(PermissionError):
                app.delete_user("admin", "admin")

    def test_maintenance_test_mode_is_safe_and_persistent(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            self.assertEqual(app.maintenance_settings(), {
                "test_mode": True,
                "maintenance_live_writes_enabled": False,
            })

            enabled = app.set_maintenance_test_mode(False)
            self.assertFalse(enabled["test_mode"])
            self.assertTrue(enabled["maintenance_live_writes_enabled"])
            saved = json.loads((Path(directory) / "maintenance_settings.json").read_text())
            self.assertEqual(saved, {"version": 1, "test_mode": False})

            restarted = DachsWebApp(data_dir=directory, interval=60, maintenance_live_writes=False)
            self.assertFalse(restarted.maintenance_settings()["test_mode"])
            restarted.set_maintenance_test_mode(True)

            safe_restart = DachsWebApp(data_dir=directory, interval=60, maintenance_live_writes=True)
            self.assertTrue(safe_restart.maintenance_settings()["test_mode"])
            self.assertFalse(safe_restart.maintenance_settings()["maintenance_live_writes_enabled"])
            with self.assertRaises(ValueError):
                safe_restart.set_maintenance_test_mode("false")

    def test_maintenance_mode_http_is_admin_only_and_base_path_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(
                directory,
                admin_password="AdminPasswort123",
                guest_password="GastPasswort123",
            )
            app = DachsWebApp(data_dir=directory, interval=60)
            admin_token = app.login("admin", "AdminPasswort123")[0]
            guest_token = app.login("gast", "GastPasswort123")[0]
            server = DachsHTTPServer(("127.0.0.1", 0), app, base_path="/dachs")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(method, token, payload=None):
                connection = http.client.HTTPConnection(*server.server_address, timeout=2)
                body = json.dumps(payload) if payload is not None else None
                headers = {
                    "Cookie": f"open_dachs_session={token}",
                    "Content-Type": "application/json",
                }
                connection.request(method, "/dachs/api/settings/maintenance", body=body, headers={"Origin": f"http://{connection.host}:{connection.port}", "X-Open-Dachs-Request": "1", **(headers)} )
                response = connection.getresponse()
                data = json.loads(response.read().decode("utf-8"))
                connection.close()
                return response.status, data

            try:
                self.assertEqual(request("GET", guest_token)[0], 403)
                self.assertEqual(request("POST", guest_token, {"test_mode": False})[0], 403)
                status, settings = request("GET", admin_token)
                self.assertEqual(status, 200)
                self.assertTrue(settings["test_mode"])
                status, settings = request("POST", admin_token, {"test_mode": False})
                self.assertEqual(status, 200)
                self.assertFalse(settings["test_mode"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_dashboard_cards_are_validated_and_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            settings = app.dashboard_settings()
            defaults = settings["cards"]
            self.assertGreater(len(defaults), 10)
            self.assertIn({"block": 24, "key": "Hka_Mw1.Temp.sbMotor"}, defaults)
            retired_ratio = {
                "block": 22, "key": DASHBOARD_OPERATING_HOURS_PER_START_KEY
            }
            native_ratio = {
                "block": OPERATING_HOURS_PER_START_BLOCK,
                "key": OPERATING_HOURS_PER_START_KEY,
            }
            runtime_24h = {"block": 22, "key": DASHBOARD_RUNTIME_24H_KEY}
            self.assertNotIn(retired_ratio, defaults)
            self.assertNotIn(native_ratio, defaults)
            self.assertIn(runtime_24h, defaults)
            self.assertIn(
                OPERATING_HOURS_PER_START_KEY,
                app._dashboard_available_keys(OPERATING_HOURS_PER_START_BLOCK),
            )
            self.assertNotIn(
                DASHBOARD_OPERATING_HOURS_PER_START_KEY,
                app._dashboard_available_keys(22),
            )
            # The real runtime is the main value of the runtime tile; the
            # former separate tile and the raw 0x0f0e tile are no defaults.
            self.assertNotIn({"block": 24, "key": "derived.real_runtime"}, defaults)
            self.assertNotIn({"block": 24, "key": "Hka_Mw1.ulMotorlaufsekunden"}, defaults)
            self.assertNotIn("derived.real_runtime", app._dashboard_available_keys(24))
            soot_tile = {"block": 24, "key": DASHBOARD_SOOT_REGENERATION_KEY}
            ram_tile = {"block": 24, "key": DASHBOARD_RAM_TELEMETRY_KEY}
            # Both new tiles are selectable but off by default.
            self.assertNotIn(soot_tile, defaults)
            self.assertNotIn(ram_tile, defaults)
            self.assertIn(DASHBOARD_SOOT_REGENERATION_KEY, app._dashboard_available_keys(24))
            self.assertIn(DASHBOARD_RAM_TELEMETRY_KEY, app._dashboard_available_keys(24))
            self.assertEqual(settings["derived_fields"], [
                {
                    "source": "runtime_24h_shutdown",
                    "label": "Laufzeit seit Start",
                    "block": 22,
                    "key": DASHBOARD_RUNTIME_24H_KEY,
                    "unit": "",
                    "derived": True,
                },
                {
                    "source": "soot_filter_regeneration",
                    "label": "Rußfilterregeneration",
                    "block": 24,
                    "key": DASHBOARD_SOOT_REGENERATION_KEY,
                    "unit": "",
                    "derived": True,
                },
                {
                    "source": "ram_telemetry",
                    "label": "Interne Reglerwerte",
                    "block": 24,
                    "key": DASHBOARD_RAM_TELEMETRY_KEY,
                    "unit": "",
                    "derived": True,
                },
                {
                    "source": "display_status",
                    "label": "Display-Status",
                    "block": 22,
                    "key": "derived.display_status",
                    "unit": "",
                    "derived": True,
                },
            ])
            self.assertEqual(
                app.schema()["dashboard"]["derived_fields"],
                settings["derived_fields"],
            )
            self.assertFalse(any(
                key == DASHBOARD_OPERATING_HOURS_PER_START_KEY
                for _series_id, _title, _block, key, _unit, _color in DEFAULT_DASHBOARD_SERIES
            ))
            self.assertNotIn(
                (22, DASHBOARD_OPERATING_HOURS_PER_START_KEY),
                HISTORY_MEASUREMENT_KEYS,
            )
            self.assertNotIn(
                (OPERATING_HOURS_PER_START_BLOCK, OPERATING_HOURS_PER_START_KEY),
                HISTORY_MEASUREMENT_KEYS,
            )

            cards = [
                native_ratio,
                soot_tile,
                ram_tile,
                {"block": 24, "key": "Hka_Mw1.sWirkleistung"},
                {"block": 110, "key": next(iter(app._dashboard_available_keys(110)))},
            ]
            saved = app.set_dashboard_settings(cards)
            self.assertEqual(saved["cards"], cards)
            self.assertEqual(
                json.loads((Path(directory) / "dashboard_settings.json").read_text())["cards"],
                cards,
            )
            restarted = DachsWebApp(data_dir=directory, interval=60)
            self.assertEqual(restarted.dashboard_settings()["cards"], cards)
            with self.assertRaises(KeyError):
                app.set_dashboard_settings([{"block": 24, "key": "Gibt.Es.Nicht"}])
            with self.assertRaises(KeyError):
                app.set_dashboard_settings([{"block": 22, "key": "derived.gibt_es_nicht"}])

    def test_dashboard_migrates_retired_calculated_ratio_to_native_block38(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dashboard_settings.json"
            path.write_text(json.dumps({
                "version": 2,
                "cards": [
                    {
                        "block": 22,
                        "key": DASHBOARD_OPERATING_HOURS_PER_START_KEY,
                    },
                    {"block": 24, "key": "Hka_Mw1.sWirkleistung"},
                ],
            }))
            app = DachsWebApp(data_dir=directory, interval=60)
            expected = [
                {
                    "block": OPERATING_HOURS_PER_START_BLOCK,
                    "key": OPERATING_HOURS_PER_START_KEY,
                },
                {"block": 24, "key": "Hka_Mw1.sWirkleistung"},
            ]
            self.assertEqual(app.dashboard_settings()["cards"], expected)
            self.assertEqual(json.loads(path.read_text())["cards"], expected)

    def test_dashboard_v1_settings_gain_runtime_tile_once_and_preserve_user_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dashboard_settings.json"
            original = [{"block": 24, "key": "Hka_Mw1.sWirkleistung"}]
            path.write_text(json.dumps({"version": 1, "cards": original}))

            migrated = DachsWebApp(data_dir=directory, interval=60)
            runtime_card = {"block": 22, "key": DASHBOARD_RUNTIME_24H_KEY}
            self.assertEqual(migrated.dashboard_settings()["cards"], original + [runtime_card])
            persisted = json.loads(path.read_text())
            self.assertEqual(persisted["version"], 2)
            self.assertEqual(persisted["cards"], original + [runtime_card])

            migrated.set_dashboard_settings(original)
            restarted = DachsWebApp(data_dir=directory, interval=60)
            self.assertEqual(restarted.dashboard_settings()["cards"], original)
            # Current-version settings are never touched: the optional soot
            # and RAM tiles are not injected into an existing selection.
            persisted = json.loads(path.read_text())
            self.assertEqual(persisted["version"], 2)
            self.assertEqual(persisted["cards"], original)
            self.assertEqual(DachsWebApp(data_dir=directory, interval=60).dashboard_settings()["cards"], original)

    def test_soot_filter_estimate_uses_requested_curve_and_colours(self):
        self.assertEqual(soot_filter_estimate(419)["percent"], 0)
        self.assertEqual(soot_filter_estimate(479)["level"], "green")
        self.assertEqual(soot_filter_estimate(480), {
            "available": True,
            "percent": 60,
            "level": "orange",
            "source_temperature_c": 480.0,
            "zero_temperature_c": 420.0,
            "full_temperature_c": 520.0,
        })
        self.assertEqual(soot_filter_estimate(509)["level"], "orange")
        self.assertEqual(soot_filter_estimate(510)["level"], "red")
        self.assertEqual(soot_filter_estimate(521)["percent"], 100)
        self.assertFalse(soot_filter_estimate(None)["available"])

    def test_soot_filter_settings_are_safe_persistent_and_feed_live_estimate(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            self.assertEqual(app.soot_filter_settings()["zero_temperature_c"], 420)
            self.assertEqual(app.soot_filter_settings()["full_temperature_c"], 520)
            app.live_values[(24, "Hka_Mw1.Temp.sAbgasMotor")] = {
                "block": 24,
                "key": "Hka_Mw1.Temp.sAbgasMotor",
                "value": 470,
            }
            self.assertEqual(app.live()["soot_filter"]["percent"], 50)

            saved = app.set_soot_filter_settings({
                "zero_temperature_c": 400,
                "full_temperature_c": 500,
            })
            self.assertEqual(saved["source"], "Motorabgastemperatur")
            self.assertEqual(app.live()["soot_filter"]["percent"], 70)
            self.assertEqual(app.live()["soot_filter"]["level"], "orange")
            self.assertEqual(
                json.loads((Path(directory) / "soot_filter_settings.json").read_text()),
                {"version": 1, "zero_temperature_c": 400, "full_temperature_c": 500},
            )
            restarted = DachsWebApp(data_dir=directory, interval=60)
            self.assertEqual(restarted.soot_filter_settings()["full_temperature_c"], 500)
            with self.assertRaisesRegex(ValueError, "mindestens 10"):
                restarted.set_soot_filter_settings({
                    "zero_temperature_c": 500,
                    "full_temperature_c": 505,
                })

    def test_external_service_catalog_resolves_code_163_with_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            catalogue = Path(directory) / "Servicecodes_de.properties"
            catalogue.write_bytes(
                "sc.163=Leistung zu klein\n"
                "sc.163.uc=1028\n"
                "uc.1028=Generatorleistung pruefen\n"
                "uc.1028.mc=2001\n"
                "mc.2001=Messung kontrollieren\n".encode("latin-1")
            )
            pack = PackRepository(service_codes_file=catalogue)
            result = pack.service_catalog("163")
            self.assertTrue(result["available"])
            self.assertGreaterEqual(result["count"], 222)
            self.assertTrue(result["details_available"])
            self.assertEqual(result["items"][0]["text"], "Leistung zu klein")
            self.assertEqual(result["items"][0]["causes"][0]["code"], "1028")
            self.assertEqual(result["items"][0]["measures"][0]["code"], "2001")

            payload = bytearray(70)
            pack.encode_value(payload, "Hka_Bd.bStoerung", "163", block=22)
            field = next(item for item in pack.decode(22, bytes(payload)) if item.key == "Hka_Bd.bStoerung")
            self.assertIn("Leistung zu klein", str(field.value))

    def test_bundled_fault_catalog_resolves_live_error_and_warning(self):
        pack = PackRepository(service_codes_file="")
        result = pack.service_catalog("163")
        self.assertTrue(result["available"])
        self.assertEqual(result["schema"], "open-dachs-manager/fault-catalog/v1")
        self.assertEqual(result["count"], 222)
        self.assertFalse(result["details_available"])
        self.assertEqual(result["items"], [{
            "code": 163,
            "text": "Leistung zu klein",
            "causes": [],
            "measures": [],
        }])

        payload = bytearray(70)
        pack.encode_value(payload, "Hka_Bd.bStoerung", "163", block=22)
        fields = {item.key: item for item in pack.decode(22, bytes(payload))}
        self.assertEqual(fields["Hka_Bd.bStoerung"].value, "SC 163 · Leistung zu klein")

        pack.encode_value(payload, "Hka_Bd.bWarnung", "610", block=22)
        fields = {item.key: item for item in pack.decode(22, bytes(payload))}
        self.assertEqual(fields["Hka_Bd.bWarnung"].value, "WARN 610 · Zusatzbrenner startet nicht")

    def test_configurable_base_path_routes_health_and_static_files(self):
        self.assertEqual(normalize_base_path("dachs/"), "/dachs")
        self.assertEqual(normalize_base_path("/"), "")
        with self.assertRaises(ValueError):
            normalize_base_path("/dachs/../admin")

        app = SimpleNamespace(serial_health=lambda: {"ok": False, "status": "stale"})
        server = DachsHTTPServer(("127.0.0.1", 0), app, base_path="/dachs")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request("GET", "/dachs/healthz")
            response = connection.getresponse()
            health = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(health["base_path"], "/dachs")
            self.assertEqual(health["version"], __version__)
            connection.close()

            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request("GET", "/dachs/")
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn('content="/dachs"', body)
            self.assertIn('href="static/style.css', body)
            self.assertIn(f">V3 {__version__}</button>", body)
            self.assertNotIn("__OPEN_DACHS_VERSION__", body)
            connection.close()

            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request("GET", "/dachs/static/dachs-generator-motor.png")
            response = connection.getresponse()
            generator_png = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "image/png")
            self.assertEqual(generator_png[:8], b"\x89PNG\r\n\x1a\n")
            connection.close()

            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 404)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_block18_history_decodes_packed_entries_and_message_id(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[0] = 1
        payload[10] = 5
        payload[11] = 0x01  # type 0 (Störung), module 1 (Dachs)
        payload[12:16] = (86400).to_bytes(4, "little")
        payload[16] = 7
        payload[17] = 0x20  # type 2 (Wartung nach Betriebsstunden), kein Modul
        payload[18:22] = (172800).to_bytes(4, "little")

        history = pack.meldehist(bytes(payload))
        first, second = history["entries"][:2]

        self.assertEqual(history["current_ring"], 1)
        self.assertTrue(first["active"] is False)
        self.assertTrue(second["active"])
        self.assertEqual(first["timestamp_text"], "02.01.2000 00:00:00 (!)")
        self.assertFalse(first["timestamp_plausible"])
        self.assertEqual(first["type_label"], "Störung")
        self.assertEqual(first["module_label"], "Dachs")
        self.assertEqual(first["message_id"], 105)
        self.assertEqual(first["message"], "Vorlauftemperaturfühler fehlerhaft")
        self.assertIsNone(first["raw_value_label"])
        self.assertEqual(second["message_id"], 14)
        self.assertEqual(pack.field_map(18)["MeldeHIST.bWert[1]"]["offset"], 16)
        self.assertEqual(pack.field_map(18)["MeldeHIST.bMeldecodeTypModul[1]"]["offset"], 17)
        self.assertEqual(pack.field_map(18)["MeldeHIST.ulZeitstempel[1]"]["offset"], 18)

    def test_block18_history_accepts_msr_and_unix_epoch_entries(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[10] = 120
        payload[11] = 0xA1
        payload[12:16] = (1732429589).to_bytes(4, "little")
        payload[16] = 120
        payload[17] = 0xA1
        payload[18:22] = (787899872).to_bytes(4, "little")

        first, second = pack.meldehist(bytes(payload))["entries"][:2]
        self.assertEqual(first["timestamp_text"], "24.11.2024 06:26:29")
        self.assertEqual(second["timestamp_text"], "19.12.2024 05:04:32")
        self.assertTrue(first["timestamp_plausible"])
        self.assertTrue(second["timestamp_plausible"])

    def test_service_and_warning_histories_keep_status_bytes(self):
        pack = PackRepository()
        block80 = bytes.fromhex(
            "0200000400007400BB6331310002740035B432310000"
            "0200FB274531FF02740020DF0D310002740013B419310002"
            "7400F6541C3100027400E4FC1E3100027400058529310002"
        )
        block82 = bytes.fromhex(
            "7400D8D22A310002FF00139A2B310000FF00C49A2B310000"
            "74000F0D2F31000274001C1930310002E5414C45BE2EE541"
            "BA45BE2ED2419583D52ED241FA16F02ED241E065F62E"
        )
        values80 = {item.key: item.raw for item in pack.decode(80, block80)}
        values82 = {item.key: item.raw for item in pack.decode(82, block82)}
        self.assertEqual(values80["Hka_BZbeiSC_Hist_1L.bStoercode"], 116)
        self.assertEqual(values80["Hka_BZbeiSC_Hist_2L.bStoercode"], 116)
        self.assertEqual(values80["Hka_BZbeiSC_Hist_2L.ulZeitstempel"], 825406517)
        self.assertEqual(values80["Hka_BZbeiSC_Hist_3L.bStoercode"], 2)
        self.assertEqual(values82["Hka_BZbeiSC_Hist_10L.bStoercode"], 255)
        self.assertEqual(values80["Hka_BZbeiSC_Hist_1L.bStatusFlags"], 2)
        self.assertEqual(values82["Hka_BzbeiWarnHist_1L.bWarncode"], 229)
        self.assertEqual(values82["Hka_BzbeiWarnHist_1L.bWarntypModul"], 0x41)
        self.assertEqual(values82["Hka_BzbeiWarnHist_1L.ulZeitstempel"], 784221516)
        self.assertEqual(pack.field_map(80)["Hka_BZbeiSC_Hist_2L.bStoercode"]["offset"], 14)
        self.assertEqual(pack.field_map(82)["Hka_BzbeiWarnHist_1L.bWarncode"]["offset"], 40)
        self.assertEqual(pack.field_map(82)["Hka_BzbeiWarnHist_1L.ulZeitstempel"]["offset"], 42)

        changed80 = bytearray(block80)
        pack.encode_value(changed80, "Hka_BZbeiSC_Hist_2L.bStoercode", "7", block=80)
        self.assertEqual(changed80[14], 7)
        changed82 = bytearray(block82)
        pack.encode_value(changed82, "Hka_BzbeiWarnHist_1L.bWarncode", "9", block=82)
        self.assertEqual(changed82[40], 9)
        pack.encode_value(changed82, "Hka_BzbeiWarnHist_1L.bWarntypModul", "33", block=82, raw_mode=True)
        self.assertEqual(changed82[41], 0x21)

        history = pack.service_history({80: block80, 82: block82})
        self.assertEqual(history["service_ring"], 2)
        self.assertEqual(history["snapshot_ring"], 0)
        self.assertEqual(history["warning_ring"], 0)
        newest = history["services"][0]
        self.assertEqual((newest["slot"], newest["recency"], newest["code"]), (1, 1, 216))
        self.assertEqual(newest["text"], "Spannung über 280 V")
        self.assertTrue(newest["active"])
        self.assertTrue(newest["auto_reset"])
        warning = next(entry for entry in history["warnings"] if entry["slot"] == 1)
        self.assertEqual(warning["code"], 829)
        self.assertEqual(warning["module_label"], "Dachs")
        self.assertEqual(warning["type_label"], "Wartung ausgeführt")

    def test_motor_service_snapshot_uses_sections_and_ring_context(self):
        pack = PackRepository()
        payload = bytearray(70)
        pack.encode_value(payload, "Hka_BZbeiSC_Mw1_1L.bMotorStatus", "32", raw_mode=True, block=84)
        pack.encode_value(payload, "Hka_BZbeiSC_Mw1_1L.usDrehzahl", "1500", raw_mode=True, block=84)
        pack.encode_value(payload, "Hka_BZbeiSC_Mw1_1L.sWirkleistung", "5.3", block=84)
        pack.encode_value(payload, "Hka_BZbeiSC_Mw1_1L.Temp.sbMotor", "80", block=84)
        pack.encode_value(payload, "Hka_BZbeiSC_Mw1_1L.Temp.sbGen", "70", block=84)
        history = {
            "snapshot_ring": 2,
            "services": [{"recency": 1, "slot": 7, "code": 216, "text": "Spannung > 280V", "timestamp_text": "01.08.2026 12:00:00"}],
        }

        snapshot = pack.motor_snapshot(84, bytes(payload), history)
        self.assertEqual(snapshot["slot"], 1)
        self.assertEqual(snapshot["paired_mc_block"], 86)
        self.assertEqual(snapshot["service_context"]["code"], 216)
        by_label = {
            item["label"]: item
            for section in snapshot["sections"]
            for item in section["items"]
        }
        self.assertEqual(by_label["Motordrehzahl"]["value"], 1500)
        self.assertEqual(by_label["Elektrische Generatorleistung"]["value"], 5.3)
        self.assertEqual(by_label["Dachs-Austritt (aus Kühlwasser Motor + 3 K)"]["value"], 83)
        self.assertTrue(by_label["Dachs-Austritt (aus Kühlwasser Motor + 3 K)"]["derived"])

    def test_version_fields_are_grouped_but_expand_back_to_writable_bytes(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[26:30] = bytes((1, 2, 3, 4))

        fields = pack.display_fields(20, bytes(payload))
        version = next(field for field in fields if field.key == "Hka_Bd_Stat.bSoftwareVersionUeberw")
        self.assertEqual(version.value, "U 12.003.004")
        self.assertEqual(version.metadata["components"], [
            "Hka_Bd_Stat.bSoftwareVersionUeberw[0]",
            "Hka_Bd_Stat.bSoftwareVersionUeberw[1]",
            "Hka_Bd_Stat.bSoftwareVersionUeberw[2]",
            "Hka_Bd_Stat.bSoftwareVersionUeberw[3]",
        ])

        pack.encode_value(payload, version.key, "U 56.007.008", block=20)
        self.assertEqual(bytes(payload[26:30]), bytes((5, 6, 7, 8)))
        pack.encode_value(payload, version.key, "9.10.11.12", block=20)
        self.assertEqual(bytes(payload[26:30]), bytes((9, 10, 11, 12)))
        block, key, metadata = pack.resolve_key("Hka_Bd_Stat.bSoftwareVersionUeberw", 20)
        self.assertEqual((block, key), (20, "Hka_Bd_Stat.bSoftwareVersionUeberw"))
        self.assertEqual(metadata["type"], "version")

    def test_all_version_styles_are_consistent_and_remain_writable(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[26:30] = bytes((0, 0, 0, 3))
        payload[30:34] = bytes((50, 0, 0, 2))
        payload[34:39] = bytes((5, 0, 48, 48, 4))

        fields = {field.key: field for field in pack.display_fields(20, bytes(payload))}
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionUeberw"].value, "U 00.000.003")
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionMessen"].value, "M 0.000.002")
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionRegler"].value, "R 500.048.004")

        pack.encode_value(payload, "Hka_Bd_Stat.bSoftwareVersionRegler", "R 501.049.005", block=20)
        self.assertEqual(bytes(payload[34:39]), bytes((5, 0, 49, 49, 5)))
        pack.encode_value(payload, "Hka_Bd_Stat.bSoftwareVersionMessen", "M 1.001.003", block=20)
        self.assertEqual(bytes(payload[30:34]), bytes((50, 1, 1, 3)))

    def test_hydraulic_code_is_one_grouped_writable_field(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[14:18] = bytes((5, 1, 2, 0))

        fields = {field.key: field for field in pack.display_fields(50, bytes(payload))}
        hydraulic = fields["Hka_Ew.HydraulikNr"]
        self.assertEqual(hydraulic.value, "5.1.2.0")
        self.assertEqual(hydraulic.metadata["type"], "hydraulik-code")
        self.assertNotIn("Hka_Ew.HydraulikNr.bSpeicherArt", fields)

        pack.encode_value(payload, hydraulic.key, "1.2.3.4", block=50)
        self.assertEqual(bytes(payload[14:18]), bytes((1, 2, 3, 4)))
        with self.assertRaisesRegex(ValueError, "vier Ziffern"):
            pack.encode_value(payload, hydraulic.key, "1.2.3", block=50)
        with self.assertRaisesRegex(ValueError, "zwischen 0 und 8"):
            pack.encode_value(payload, hydraulic.key, "1.2.3.9", block=50)

    def test_block50_choices_keep_manual_raw_writes_available(self):
        pack = PackRepository()
        payload = bytearray(75)
        payload[2] = 65
        payload[4] = 1
        payload[6] = 2
        payload[12:14] = (1).to_bytes(2, "little")
        payload[48] = 1

        fields = {field.key: field for field in pack.display_fields(50, bytes(payload))}
        self.assertEqual(
            fields["Hka_Ew.uchProgrammwahl"].metadata["choices"],
            [
                {"value": 65, "label": "A"},
                {"value": 66, "label": "B"},
                {"value": 83, "label": "S"},
                {"value": 69, "label": "E"},
            ],
        )
        self.assertEqual(fields["Hka_Ew.uchProgrammwahl"].value, "65 (A)")
        self.assertEqual(fields["Hka_Ew.bMaxlaufzeit"].value, "1 (Ja)")
        self.assertEqual(fields["Hka_Ew.bFuehrungHKA"].value, "2 (Wärme und Strom)")
        self.assertEqual(fields["Hka_Ew.usSprache"].value, "1 (englisch)")
        self.assertIn("SW15", fields["Hka_Ew.bFuehlerAbgasMotorTyp"].value)
        self.assertNotIn("choices", fields["Hka_Ew.bLaenderkonfiguration"].metadata)
        self.assertEqual(fields["Hka_Ew.bMindestlaufzeit"].metadata["min"], 30)
        self.assertEqual(fields["Hka_Ew.bMaxRuecklaufTempHKA"].metadata["max"], 73)
        self.assertEqual(fields["Hka_Ew.usAufstellhoehe"].metadata["step"], 100)
        field_map = pack.field_map(50)
        self.assertEqual(field_map["Hka_Ew.Reserve_2"]["offset"], 31)
        self.assertEqual(field_map["Hka_Ew.ulSystemTime"]["offset"], 36)
        self.assertEqual(field_map["Hka_Ew.bStartverzoegerung"]["offset"], 47)
        self.assertEqual(field_map["Hka_Ew.bFuehlerAbgasMotorTyp"]["offset"], 48)
        self.assertEqual(field_map["Hka_Ew.usFuehlerAbgasMotorBasisRegelung"]["offset"], 50)
        self.assertEqual(field_map["Hka_Ew.Res[15]"]["offset"], 69)

        # Dropdown selections and the manual raw fallback use the same safe
        # numeric write path; no special or restricted enum encoder exists.
        pack.encode_value(payload, "Hka_Ew.uchProgrammwahl", "83", block=50)
        pack.encode_value(payload, "Hka_Ew.bFuehrungHKA", "9", block=50)
        self.assertEqual(payload[2], 83)
        self.assertEqual(payload[6], 9)

    def test_generated_dropdowns_use_the_normal_raw_capable_write_path(self):
        pack = PackRepository()

        heating = bytearray(70)
        key = "Hk_Ew.Heizkreis1.bVorlaufanstieg"
        offset = pack.field_map(70)[key]["offset"]
        pack.encode_value(heating, key, "4", block=70)
        self.assertEqual(heating[offset], 4)
        pack.encode_value(heating, key, "9", block=70)
        self.assertEqual(heating[offset], 9)

        information = bytearray(70)
        part_key = "Hka_Bd_Stat.uchTeilenummer"
        part_offset = pack.field_map(20)[part_key]["offset"]
        pack.encode_value(information, part_key, "4700107000", block=20)
        self.assertEqual(bytes(information[part_offset:part_offset + 10]), b"4700107000")

    def test_mc_layout_and_status_bits_use_reviewed_physical_offsets(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[20] = 0b00000001
        payload[28] = 0b00000010
        payload[38] = 0b00000011
        payload[46:52] = bytes((7, 8, 9, 10, 1, 2))

        for block in (26, 86, 90, 94):
            fields = pack.field_map(block)
            prefix = "Hka_Mw2" if block == 26 else f"Hka_BZbeiSC_Mw2_{(block - 82) // 4}L"
            self.assertEqual(fields[f"{prefix}.Hka_UC.FlagsMc1[0]"]["offset"], 20)
            self.assertEqual(fields[f"{prefix}.Hka_UC.FlagsMc2[7]"]["offset"], 35)
            self.assertEqual(fields[f"{prefix}.Hka_UC.ubFehlerGrundMc1"]["offset"], 46)
            self.assertEqual(fields[f"{prefix}.Hka_UC.ubSchutzartMc2"]["offset"], 51)

        status = pack.mc_status(bytes(payload))
        self.assertEqual(status["controllers"][0]["error_reason"], 7)
        self.assertEqual(status["controllers"][1]["error_code"], 10)
        self.assertEqual(status["flags"][0]["mc1"]["text"], "OK")
        self.assertEqual(status["flags"][0]["mc2"]["text"], "Fehler")
        self.assertTrue(status["controllers"][0]["actors"][0]["active"])

    def test_motor_measurement_layout_includes_packed_status_bytes(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[54] = 8
        payload[55] = 17
        payload[56] = 5
        payload[58:62] = (3600).to_bytes(4, "little")

        decoded = {field.key: field for field in pack.decode(24, bytes(payload))}
        self.assertEqual(pack.field_map(24)["Hka_Mw1.bKraftstofftyp"]["offset"], 54)
        self.assertEqual(decoded["Hka_Mw1.bKraftstofftyp"].raw, 8)
        self.assertEqual(decoded["Hka_Mw1.bCodierstecker"].raw, 17)
        self.assertEqual(decoded["Hka_Mw1.bZusatzplatinen"].raw, 5)
        self.assertEqual(decoded["Hka_Mw1.ulMotorlaufsekunden"].raw, 3600)

    def test_block20_offsets_include_original_genehmigung_byte(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[24] = 0b00000001
        payload[39:42] = bytes((30, 51, 1))
        payload = bytes(payload)
        fields = pack.field_map(20)
        decoded = {field.key: field for field in pack.decode(20, payload)}

        self.assertEqual(len(payload), 70)
        self.assertEqual(fields["Hka_Bd_Stat.Reserve1"]["offset"], 25)
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionUeberw[0]"]["offset"], 26)
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionMessen[0]"]["offset"], 30)
        self.assertEqual(fields["Hka_Bd_Stat.bSoftwareVersionRegler[0]"]["offset"], 34)
        self.assertEqual(decoded["Hka_Bd_Stat.bDispHelligkeit"].raw, 30)
        self.assertEqual(decoded["Hka_Bd_Stat.bDispKontrast"].raw, 51)
        self.assertEqual(decoded["Hka_Bd_Stat.bZeitsyncAktiv"].raw, 1)
        self.assertEqual(decoded["Hka_Bd_Stat.bZeitsyncAktiv"].value, "1 (aktiv)")
        self.assertEqual(decoded["Hka_Bd_Stat.bZeitsyncAktiv"].label, "Zeitsynchronisierung aktiv")
        self.assertEqual(fields["Hka_Bd_Stat.bRes[27]"]["offset"], 69)

    def test_fuel_type_uses_exact_original_labels(self):
        pack = PackRepository()
        expected = {
            0: "unbekannt",
            8: "Heizöl EL",
            9: "Rapsester",
            10: "Rapsöl",
            11: "Heizöl EL",
            128: "Gas",
            144: "Gas",
            160: "Biogas",
            176: "Erdgas",
            192: "Flüssiggas (Propan)",
            208: "Erdgas",
        }
        for raw, text in expected.items():
            with self.subTest(raw=raw):
                payload = bytearray(70)
                payload[54] = raw
                field = {item.key: item for item in pack.decode(24, bytes(payload))}["Hka_Mw1.bKraftstofftyp"]
                self.assertEqual(field.label, "Kraftstofftyp")
                self.assertEqual(field.value, f"{raw} ({text})")
        payload = bytearray(70)
        payload[54] = 77
        unknown = {item.key: item for item in pack.decode(24, bytes(payload))}["Hka_Mw1.bKraftstofftyp"]
        self.assertEqual(unknown.value, "77 (unbekannter Rohwert)")
        self.assertEqual(pack.label("Hka_Mw1.Temp.sKapsel", 24), "Kapseltemperatur")

    def test_oil_refill_history_is_an_array_of_ten_byte_records(self):
        pack = PackRepository()
        payload = bytearray(70)
        for index, (timestamp, seconds, amount) in enumerate(((86400, 3600, 2), (172800, 7200, 3), (259200, 10800, 4))):
            offset = index * 10
            payload[offset:offset + 4] = timestamp.to_bytes(4, "little")
            payload[offset + 4:offset + 8] = seconds.to_bytes(4, "little")
            payload[offset + 8] = amount
        payload[30] = 3

        field_map = pack.field_map(102)
        self.assertEqual(field_map["Wartung_Ew2.aNachfuellOel.ulZeitstempel[2]"]["offset"], 20)
        self.assertEqual(field_map["Wartung_Ew2.aNachfuellOel.ulBetriebssekundenBei[1]"]["offset"], 14)
        self.assertEqual(field_map["Wartung_Ew2.aNachfuellOel.bMenge[2]"]["offset"], 28)
        history = pack.oil_refill_history(bytes(payload))
        self.assertEqual(history["counter"], 3)
        self.assertEqual(history["entries"][1]["operating_hours"], 2.0)
        self.assertEqual(history["entries"][2]["amount"], 4)

        pack.encode_value(payload, "Wartung_Ew2.aNachfuellOel.bMenge[1]", "7", raw_mode=True, block=102)
        self.assertEqual(payload[18], 7)

    def test_run_history_combines_all_four_blocks(self):
        pack = PackRepository()
        p28, p30, p31, p32 = (bytearray(70), bytearray(70), bytearray(14), bytearray(70))
        p28[0] = 0
        p28[9] = 3  # starts for physical ring slot 7
        p30[12] = 0b11000000  # slot 7, 00:00 and 00:15 active (MSB first)
        p30[26:28] = (0xBFFF).to_bytes(2, "little")
        p30[28:32] = (787899872).to_bytes(4, "little")
        for offset, value in ((0, 7200), (4, 8), (8, 123000), (12, 456000), (16, 789000), (20, 1_500_000)):
            p32[offset:offset + 4] = value.to_bytes(4, "little")

        history = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        self.assertTrue(history["available"])
        self.assertEqual(history["days"][1]["ring_slot"], 7)
        self.assertEqual(history["days"][1]["runtime_hours"], 0.5)
        self.assertEqual(history["days"][1]["starts"], 3)
        self.assertEqual(history["summary"]["electric_work_kwh"], 123.0)
        self.assertEqual(history["summary"]["thermal_work_condenser_kwh"], 789.0)
        self.assertEqual(history["shutdowns"][0]["code"], 0xBFFF)
        self.assertEqual(history["shutdowns"][0]["code_hex"], "0xBFFF")
        self.assertEqual(history["shutdowns"][0]["reason"], "Dachs ausgeschaltet")

        p30[26:28] = (0xFFEF).to_bytes(2, "little")
        fault = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        self.assertEqual(fault["shutdowns"][0]["reason"], "Anlagenstörung")

        p30[26:28] = (0xEFFF).to_bytes(2, "little")
        external = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        self.assertEqual(external["shutdowns"][0]["reason"], "Keine Modulfreigabe extern")

        p30[26:28] = (0xBFEF).to_bytes(2, "little")
        combined = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        self.assertEqual(combined["shutdowns"][0]["reason"], "Anlagenstörung; Dachs ausgeschaltet")

    def test_run_history_marks_safety_and_fault_shutdowns_on_their_quarter(self):
        pack = PackRepository()
        p28, p30, p31, p32 = (bytearray(70), bytearray(70), bytearray(14), bytearray(70))
        yesterday = (datetime.now() - timedelta(days=1)).replace(second=0, microsecond=0)

        def msr_seconds(hour, minute):
            moment = yesterday.replace(hour=hour, minute=minute)
            return int((moment - datetime(2000, 1, 1)).total_seconds())

        entries = (
            (0xFFF7, msr_seconds(10, 20)),  # bit 3: Sicherheitsabschaltung nach 24h bzw. Nachtabschaltung
            (0xFFEF, msr_seconds(18, 5)),   # bit 4: Anlagenstörung
            (0xFFFE, msr_seconds(12, 0)),   # bit 0: Keine Anforderung (normal)
            (0xFFE7, msr_seconds(10, 29)),  # bits 3+4 in the same quarter: fault wins
        )
        for (code, seconds), offset in zip(entries, (26, 32, 38, 44)):
            p30[offset:offset + 2] = code.to_bytes(2, "little")
            p30[offset + 2:offset + 6] = seconds.to_bytes(4, "little")

        history = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        severities = [entry["severity"] for entry in history["shutdowns"]]
        self.assertEqual(severities, ["safety", "fault", "normal", "fault", None])
        self.assertEqual(history["shutdowns"][0]["reason"], "Sicherheitsabschaltung nach 24h bzw. tägliche Nachtabschaltung nach ≥ 6 h Lauf")
        self.assertEqual(history["shutdowns"][0]["quarter"], 41)
        self.assertEqual(history["shutdowns"][0]["date"], yesterday.date().isoformat())
        marks = history["days"][1]["shutdown_marks"]
        self.assertEqual([(mark["quarter"], mark["severity"]) for mark in marks], [(41, "fault"), (72, "fault")])
        self.assertEqual(history["days"][0]["shutdown_marks"], [])

        p30[44:50] = bytes(6)
        history = pack.run_history({28: bytes(p28), 30: bytes(p30), 31: bytes(p31), 32: bytes(p32)})
        marks = history["days"][1]["shutdown_marks"]
        self.assertEqual([(mark["quarter"], mark["severity"]) for mark in marks], [(41, "safety"), (72, "fault")])
        self.assertEqual(marks[0]["reason"], "Sicherheitsabschaltung nach 24h bzw. tägliche Nachtabschaltung nach ≥ 6 h Lauf")

        app = (Path(__file__).resolve().parents[1] / "src/open_dachs_manager/web/app.js").read_text(encoding="utf-8")
        style = (Path(__file__).resolve().parents[1] / "src/open_dachs_manager/web/style.css").read_text(encoding="utf-8")
        render = app[app.index("function runShutdownClass(severity)"):app.index("function renderFieldEditor(")]
        self.assertIn("day.shutdown_marks", render)
        self.assertIn('"shutdown-fault"', render)
        self.assertIn('"shutdown-safety"', render)
        self.assertIn("runShutdownClass(entry.severity)", render)
        self.assertIn(".run-raster i.shutdown-safety { background:#dc9216; }", style)
        self.assertIn(".run-raster i.shutdown-fault { background:#d13e4b; }", style)

    def test_service_history_codes_use_bundled_fault_catalogue(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[0] = 5
        payload[2:6] = (86400).to_bytes(4, "little")

        fields = {field.key: field for field in pack.decode(82, bytes(payload))}
        self.assertEqual(
            fields["Hka_BZbeiSC_Hist_9L.bStoercode"].value,
            "SC 105 · Vorlauftemperaturfühler fehlerhaft",
        )

        pack.encode_value(payload, "Hka_BZbeiSC_Hist_9L.bStoercode", "7", block=82)
        self.assertEqual(payload[0], 7)
        pack.encode_value(payload, "Hka_Bd.bStoerung", "105", block=22)
        self.assertEqual(payload[23], 5)

    def test_multi_module_codes_use_reviewed_offsets(self):
        pack = PackRepository()
        payload = bytearray(70)
        payload[20] = 5
        payload[30] = 10

        fields = {field.key: field for field in pack.decode(34, bytes(payload))}
        self.assertEqual(fields["Mm.ModulDaten.bStoerung[0]"].value, "SC 105 · Vorlauftemperaturfühler fehlerhaft")
        self.assertEqual(fields["Mm.ModulDaten.bWarnung[0]"].value, "WARN 610 · Zusatzbrenner startet nicht")

    def test_decoder_uses_explicit_offsets_for_block_22_variants(self):
        pack = PackRepository()
        values = {item.key: item.raw for item in pack.decode(22, bytes(range(74)))}

        self.assertEqual(values["Hka_Bd.Anforderung.ModulAnzahl"], 44)
        self.assertEqual(values["Hka_Bd.Anforderung.bDauer"], 45)
        self.assertEqual(values["Hka_Bd.Anforderung.Reserve"], 46)
        self.assertEqual(values["Hka_Bd.UStromF_Frei.bFreigabe"], 47)
        self.assertEqual(values["Hka_Bd.sbMittelTempAussen"], 51)

    def test_decoder_and_write_map_use_explicit_offsets_for_block_114(self):
        pack = PackRepository()
        payload = bytearray(range(70))
        values = {item.key: item.raw for item in pack.decode(114, bytes(payload))}

        self.assertEqual(values["Adresse3.aModemTelLegacy"], bytes(range(17)).decode("latin1"))
        self.assertEqual(values["Adresse3.aServiceTel1"], bytes(range(17, 34)).decode("latin1"))
        self.assertEqual(values["Adresse3.aPLZ"], bytes(range(51, 61)).decode("latin1"))
        self.assertEqual(pack.field_map(114)["Adresse3.aModemTelLegacy"]["offset"], 0)

        pack.encode_value(payload, "Adresse3.aModemTelLegacy", "MODEM", block=114)
        self.assertEqual(bytes(payload[:5]), b"MODEM")
        self.assertEqual(bytes(payload[17:34]), bytes(range(17, 34)))

    def test_fixed_strings_preserve_their_existing_padding_style(self):
        pack = PackRepository()

        block50 = bytearray(70)
        block50[45:47] = b"0 "
        before50 = bytes(block50)
        pack.encode_value(block50, "Hka_Ew.ModemKonfigLegacy.uchAmtsholung", "0", block=50)
        self.assertEqual(bytes(block50), before50)
        pack.encode_value(block50, "Hka_Ew.ModemKonfigLegacy.uchAmtsholung", "9", block=50)
        self.assertEqual(block50[45:47], b"9 ")

        block112 = bytearray(70)
        block112[20:55] = b" " * 35
        before112 = bytes(block112)
        pack.encode_value(block112, "Adresse2.aEmail", "", block=112)
        self.assertEqual(bytes(block112), before112)
        pack.encode_value(block112, "Adresse2.aEmail", "mail@example.test", block=112)
        self.assertEqual(block112[20:55], b"mail@example.test" + b" " * 18)

        block114 = bytearray(70)
        block114[0:17] = b" " * 17
        block114[17:34] = b"123" + b"\x00" * 14
        block114[34:51] = b" " * 17
        block114[51:61] = b"11111" + b" " * 5
        before114 = bytes(block114)
        for key, value in (
            ("Adresse3.aModemTelLegacy", ""),
            ("Adresse3.aServiceTel2", ""),
            ("Adresse3.aPLZ", "11111"),
        ):
            pack.encode_value(block114, key, value, block=114)
        self.assertEqual(bytes(block114), before114)
        pack.encode_value(block114, "Adresse3.aServiceTel1", "456", block=114)
        self.assertEqual(block114[17:34], b"456" + b"\x00" * 14)
        pack.encode_value(block114, "Adresse3.aPLZ", "22222", block=114)
        self.assertEqual(block114[51:61], b"22222" + b" " * 5)

    def test_motor_diagnostic_pad_is_preserved_with_explicit_offsets(self):
        pack = PackRepository()
        payload = bytearray(64)
        payload[0] = 32
        payload[1] = 0xEE  # unmapped DIAGFLAGS byte
        payload[2:4] = (2448).to_bytes(2, "little")
        payload[4:6] = (5200).to_bytes(2, "little", signed=True)

        values = {item.key: item.raw for item in pack.decode(24, bytes(payload))}
        self.assertEqual(values["Hka_Mw1.bMotorStatus"], 32)
        self.assertEqual(values["Hka_Mw1.usDrehzahl"], 2448)
        self.assertEqual(values["Hka_Mw1.sWirkleistung"], 5200)
        self.assertEqual(pack.field_map(24)["Hka_Mw1.usDrehzahl"]["offset"], 2)

    def test_session_advances_packet_numbers_and_does_not_wait_for_sync_timeout(self):
        fake = FakeSerial()
        session = SerialSession(read_timeout=0.001)
        session._serial = fake

        first = session.read_block(20, packet=None, timeout=0.05)
        second = session.read_block(22, packet=None, timeout=0.05)

        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertEqual(first.packet, 1)
        self.assertEqual(second.packet, 3)
        frames = [parse_frame(item) for item in fake.writes if item and item[0] == 0x02]
        self.assertEqual([frame.packet for frame in frames], [0, 1, 2, 3])

    def test_session_crc_failure_taints_link_without_accepting_following_frame(self):
        session = SerialSession(read_timeout=0.001)
        session._serial = NoisySerial()
        with self.assertRaisesRegex(TransportError, "CRC"):
            session.read_block(20, packet=None, timeout=0.05)
        self.assertTrue(session.uncertain)
        with self.assertRaises(TransportError):
            session.read_block(22, packet=None, timeout=0.05)

    def test_encode_value_honours_explicit_addressable_legacy_block(self):
        pack = PackRepository()
        key = "Motbel250[4].bQuotientBh_Start"
        block_38 = bytearray(57)

        pack.encode_value(block_38, key, "7", raw_mode=True, block=38)

        self.assertEqual(block_38[56], 7)

    def test_block_38_operating_hours_per_start_uses_original_tenth_scale(self):
        pack = PackRepository()
        payload = bytearray(57)
        payload[0] = 38

        first = next(
            field
            for field in pack.decode(38, payload)
            if field.key == "Motbel250[0].bQuotientBh_Start"
        )

        self.assertEqual(first.raw, 38)
        self.assertEqual(first.value, 3.8)
        self.assertEqual(first.unit, "Bh/Start")
        self.assertEqual(first.label, "Betriebsstunden je Start")

        # Exact read-only payload observed through the live serial worker on
        # 2026-11-24: 0x26 = 38 -> 3.8 Bh/Start, 0x01 = factor 1.
        live = pack.decode(38, bytes.fromhex("2601"))
        self.assertEqual(
            [(field.key, field.raw, field.value) for field in live],
            [
                ("Motbel250[0].bQuotientBh_Start", 38, 3.8),
                ("Motbel250[0].bFehlstartfaktor", 1, 1),
            ],
        )

        pack.encode_value(
            payload,
            "Motbel250[0].bQuotientBh_Start",
            "4.2",
            block=38,
        )
        self.assertEqual(payload[0], 42)

    def test_write_service_dry_run_and_allowlist_are_auditable(self):
        service = DachsService("/dev/null", 19200, 0.1, PackRepository())
        before = b"\x01\x02"
        after = b"\x01\x03"
        path = _write_allowlist("field.a")
        try:
            allowlist = WriteAllowlist(path)
            audit = service.write_payload(object(), 20, before, after, ["field.a", "field.b"], allowlist, True)
            self.assertTrue(audit.dry_run)
            self.assertFalse(audit.written)
            self.assertEqual(audit.as_dict()["changed_keys"], ["field.a", "field.b"])

            denied = service.write_payload(object(), 20, before, after, ["field.b"], allowlist, True)
            self.assertIn("not allowlisted", denied.error)
        finally:
            os.unlink(path)

    def test_generic_write_service_rejects_every_firmware_owned_sc123_byte(self):
        service = DachsService("/dev/null", 19200, 0.1, PackRepository())
        cases = ((50, (31,)), (60, tuple(range(40, 46))))
        for block, offsets in cases:
            for offset in offsets:
                with self.subTest(block=block, offset=offset):
                    before = bytes(70)
                    after = bytearray(before)
                    after[offset] = 1
                    self.assertEqual(
                        protected_sc123_write_offsets(0, block, before, bytes(after)),
                        (offset,),
                    )
                    audit = service.write_payload(
                        object(),
                        block,
                        before,
                        bytes(after),
                        ["Hka_Ew.usSollGenerator"],
                        WriteAllowlist(),
                        False,
                    )
                    self.assertFalse(audit.written)
                    self.assertFalse(audit.write_attempted)
                    self.assertIsNone(audit.readback_ok)
                    self.assertIn("dedizierten SC123-Pfad", audit.error)
                    self.assertIn(f"Offset(s) {offset}", audit.error)

        before = bytes(70)
        after = bytearray(before)
        after[2] = 1
        allowed = service.write_payload(
            object(), 60, before, bytes(after), ["benign.key"],
            WriteAllowlist(), True,
        )
        self.assertIsNone(allowed.error)
        self.assertFalse(allowed.written)

    def test_auth_uses_dynamic_pw4_and_next_packet(self):
        pack = PackRepository()
        block20_payload = bytearray(10)
        block20_payload[:10] = b"1234567890"
        block22_payload = bytearray((123456 * 3600).to_bytes(4, "little"))
        class AuthSession:
            def __init__(self):
                self.calls = []

            def read_block(self, block, packet=None, timeout=0.9):
                payload = block20_payload if block == 20 else block22_payload
                frame = Frame("data", 1, encode_data(b"\x00" + bytes(payload), 1), payload=b"\x00" + bytes(payload))
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, bytes(payload))

            def next_packet(self):
                return 4

            def request(self, payload, packet, timeout):
                self.calls.append((payload, packet))
                return response

        for level in (4, 5):
            with self.subTest(level=level):
                response_payload = bytes((0xFE, level))
                response = Response(
                    b"",
                    Frame("ack", 4, b"", positive=True),
                    Frame(
                        "data",
                        4,
                        encode_data(response_payload, 4),
                        payload=response_payload,
                    ),
                    1.0,
                )
                session = AuthSession()
                result = authenticate(session, pack, level)
                self.assertEqual(result.granted_level, level)
                self.assertTrue(result.ok)
                self.assertEqual(result.pw4, calculate_pw4("1234567890", 123456))
                self.assertEqual(
                    session.calls[0][0],
                    bytes([0x7E]) + result.pw4.encode() + bytes([level]),
                )
                self.assertEqual(session.calls[0][1], 4)

    def test_auth_rejects_out_of_range_or_coerced_levels_before_any_read(self):
        class NoReadSession:
            def read_block(self, *_args, **_kwargs):
                raise AssertionError("invalid auth level reached the serial read")

        for level in (0, 6, 255, 99999, True, "5", 5.0):
            with self.subTest(level=level), self.assertRaises(ValueError):
                authenticate(NoReadSession(), PackRepository(), level)

    def test_auth_grant_must_match_requested_level_exactly(self):
        self.assertFalse(AuthResult("test", 0, 2, 3, "0000", None).ok)
        self.assertFalse(AuthResult("test", 0, 4, 3, "0000", None).ok)
        self.assertTrue(AuthResult("test", 0, 3, 3, "0000", None).ok)

    def test_live_write_requires_stable_before_and_confirms_readback(self):
        service = DachsService("/dev/null", 19200, 0.1, PackRepository())
        before = b"\x01\x02"
        after = b"\x01\x03"
        frame = Frame("data", 1, encode_data(b"\x00" + before, 1), payload=b"\x00" + before)
        after_frame = Frame("data", 3, encode_data(b"\x00" + after, 3), payload=b"\x00" + after)
        reads = [
            BlockResult(20, 1, Response(b"", None, frame, 1.0), 0, before),
            BlockResult(20, 3, Response(b"", None, after_frame, 1.0), 0, after),
        ]
        ack = Frame("ack", 2, b"", positive=True)

        class WriteSession:
            def __init__(self):
                self.written = None

            def read_block(self, block, packet=None, timeout=0.9):
                return reads.pop(0)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = WriteSession()
        audit = service.write_payload(session, 20, before, after, ["field.a"], WriteAllowlist(), False)
        self.assertTrue(audit.written)
        self.assertTrue(audit.readback_ok)
        self.assertTrue(audit.ack_positive)
        self.assertEqual(audit.readback_scope, "block")
        self.assertEqual(audit.readback_attempts, 1)
        self.assertEqual(session.written, after)

    def test_live_write_verifies_changed_field_when_an_unrelated_counter_moves(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=3, readback_delay=0
        )
        before = bytearray(70)
        pack.encode_value(before, "Hka_Ew.usSollGenerator", "5.3", block=50)
        after = bytearray(before)
        pack.encode_value(after, "Hka_Ew.usSollGenerator", "4.7", block=50)
        readback = bytearray(after)
        readback[36:40] = bytes.fromhex("12 34 56 78")
        ack = Frame("ack", 2, b"", positive=True)
        reads = deque([bytes(before), bytes(readback)])

        class WriteSession:
            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, payload)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                return Response(b"", ack, None, 1.0)

        audit = service.write_payload(
            WriteSession(), 50, bytes(before), bytes(after),
            ["Hka_Ew.usSollGenerator"], WriteAllowlist(), False,
        )

        self.assertTrue(audit.written)
        self.assertTrue(audit.readback_ok)
        self.assertTrue(audit.ack_positive)
        self.assertEqual(audit.readback_scope, "changed-fields")
        self.assertEqual(audit.readback_attempts, 1)

    def test_live_write_rebases_block50_only_across_fresh_system_time(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=2, readback_delay=0
        )
        before = bytearray(70)
        pack.encode_value(before, "Hka_Ew.usSollGenerator", "5.3", block=50)
        before[36:40] = bytes.fromhex("01 02 03 04")
        requested = bytearray(before)
        pack.encode_value(requested, "Hka_Ew.usSollGenerator", "4.7", block=50)
        fresh = bytearray(before)
        fresh[36:40] = bytes.fromhex("11 22 33 44")
        expected_wire = bytearray(fresh)
        pack.encode_value(expected_wire, "Hka_Ew.usSollGenerator", "4.7", block=50)
        readback = bytearray(expected_wire)
        readback[36:40] = bytes.fromhex("55 66 77 88")
        reads = deque([bytes(fresh), bytes(readback)])
        ack = Frame("ack", 2, b"", positive=True)

        class WriteSession:
            written = None

            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, payload)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = WriteSession()
        audit = service.write_payload(
            session,
            50,
            bytes(before),
            bytes(requested),
            ["Hka_Ew.usSollGenerator"],
            WriteAllowlist(),
            False,
        )

        self.assertTrue(audit.written)
        self.assertEqual(session.written, bytes(expected_wire))
        self.assertEqual(bytes.fromhex(audit.before_hex), bytes(fresh))
        self.assertEqual(bytes.fromhex(audit.after_hex), bytes(expected_wire))
        self.assertEqual(
            [index for index, (left, right) in enumerate(zip(bytes.fromhex(audit.before_hex), bytes.fromhex(audit.after_hex))) if left != right],
            [8, 9],
        )
        self.assertEqual(audit.prewrite_scope, "stable-fields")
        self.assertEqual(audit.rebased_volatile_keys, ("Hka_Ew.ulSystemTime",))
        self.assertEqual(audit.readback_scope, "changed-fields")
        self.assertEqual(audit.readback_attempts, 1)

    def test_live_write_rebases_optional_sc123_heartbeat_without_overwriting_it(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=1, readback_delay=0
        )
        before = bytearray(70)
        before[31] = 10
        pack.encode_value(before, "Hka_Ew.usSollGenerator", "5.3", block=50)
        requested = bytearray(before)
        pack.encode_value(requested, "Hka_Ew.usSollGenerator", "4.7", block=50)
        fresh = bytearray(before)
        fresh[31] = 11
        expected_wire = bytearray(fresh)
        pack.encode_value(expected_wire, "Hka_Ew.usSollGenerator", "4.7", block=50)
        readback = bytearray(expected_wire)
        readback[31] = 12
        reads = deque([bytes(fresh), bytes(readback)])
        ack = Frame("ack", 2, b"", positive=True)

        class WriteSession:
            written = None

            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, payload)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = WriteSession()
        audit = service.write_payload(
            session,
            50,
            bytes(before),
            bytes(requested),
            ["Hka_Ew.usSollGenerator"],
            WriteAllowlist(),
            False,
        )

        self.assertTrue(audit.written and audit.readback_ok)
        self.assertEqual(session.written, bytes(expected_wire))
        self.assertEqual(session.written[31], 11)
        self.assertEqual(
            audit.rebased_volatile_keys,
            ("Hka_Ew.Reserve_2",),
        )

    def test_restore_block50_rebases_and_ignores_only_sc123_heartbeat(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=1, readback_delay=0
        )
        before = bytearray(70)
        before[1] = 200
        before[31] = 10
        target = bytearray(before)
        target[1] = 220
        current = bytearray(before)
        current[31] = 11
        expected_wire = bytearray(target)
        expected_wire[31] = 11
        readback = bytearray(expected_wire)
        readback[31] = 12
        reads = deque([bytes(current), bytes(readback)])
        ack = Frame("ack", 2, b"", positive=True)

        class RestoreSession:
            written = None

            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, payload)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = RestoreSession()
        audit = service.restore_payload(
            session, 50, bytes(before), bytes(target), False
        )

        self.assertTrue(audit.written and audit.readback_ok)
        self.assertEqual(
            audit.readback_scope,
            "stable-block-excluding-sc123-heartbeat",
        )
        self.assertEqual(session.written, bytes(expected_wire))
        self.assertEqual(session.written[1], 220)
        self.assertEqual(session.written[31], 11)

    def test_restore_block60_preserves_firmware_owned_sc123_record(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=1, readback_delay=0
        )
        before = bytearray(70)
        before[2] = 10
        before[40:46] = bytes.fromhex("53 43 31 01 C8 37")
        target = bytearray(before)
        target[2] = 11
        # A backup must not own or restore the firmware record.
        target[40:46] = bytes.fromhex("53 43 31 01 DC 23")
        current = bytearray(before)
        current[40:46] = bytes.fromhex("53 43 31 01 D2 2D")
        expected_wire = bytearray(target)
        expected_wire[40:46] = current[40:46]
        reads = deque([bytes(current), bytes(expected_wire)])
        ack = Frame("ack", 2, b"", positive=True)

        class RestoreSession:
            written = None

            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(
                    block, 1, Response(b"", None, frame, 1.0), 0, payload
                )

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = RestoreSession()
        audit = service.restore_payload(
            session, 60, bytes(before), bytes(target), False
        )

        self.assertTrue(audit.written and audit.readback_ok)
        self.assertEqual(
            audit.readback_scope,
            "full-block-including-preserved-sc123-record",
        )
        self.assertEqual(session.written, bytes(expected_wire))
        self.assertEqual(session.written[2], 11)
        self.assertEqual(session.written[40:46], current[40:46])

        record_only_target = bytearray(current)
        record_only_target[40:46] = bytes.fromhex("53 43 31 01 DC 23")
        record_only = service.restore_payload(
            session, 60, bytes(current), bytes(record_only_target), False
        )
        self.assertFalse(record_only.written)
        self.assertFalse(record_only.write_attempted)
        self.assertTrue(record_only.readback_ok)

    def test_restore_block60_fails_if_preserved_record_changes_on_readback(self):
        service = DachsService(
            "/dev/null", 19200, 0.1, PackRepository(),
            readback_attempts=1, readback_delay=0,
        )
        before = bytearray(70)
        before[2] = 10
        before[40:46] = bytes.fromhex("53 43 31 01 C8 37")
        target = bytearray(before)
        target[2] = 11
        target[40:46] = bytes.fromhex("53 43 31 01 DC 23")
        expected_wire = bytearray(target)
        expected_wire[40:46] = before[40:46]
        corrupt_readback = bytearray(expected_wire)
        corrupt_readback[44] ^= 1
        reads = deque([bytes(before), bytes(corrupt_readback)])
        ack = Frame("ack", 2, b"", positive=True)

        class RestoreSession:
            written = None

            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(
                    block, 1, Response(b"", None, frame, 1.0), 0, payload
                )

            def write_block(self, block, payload, packet=None, timeout=0.9):
                self.written = bytes(payload)
                return Response(b"", ack, None, 1.0)

        session = RestoreSession()
        audit = service.restore_payload(
            session, 60, bytes(before), bytes(target), False
        )
        self.assertEqual(session.written, bytes(expected_wire))
        self.assertTrue(audit.write_attempted)
        self.assertTrue(audit.ack_positive)
        self.assertFalse(audit.written)
        self.assertFalse(audit.readback_ok)
        self.assertIn("full-block readback mismatch", audit.error)

    def test_live_write_rebase_rejects_nonvolatile_and_target_races(self):
        pack = PackRepository()
        service = DachsService("/dev/null", 19200, 0.1, pack)
        before = bytearray(70)
        pack.encode_value(before, "Hka_Ew.usSollGenerator", "5.3", block=50)
        requested = bytearray(before)
        pack.encode_value(requested, "Hka_Ew.usSollGenerator", "4.7", block=50)
        cases = {}
        for name, offset in (("day-byte", 35), ("neighbor-byte", 40), ("other-setting", 10)):
            current = bytearray(before)
            current[36:40] = bytes.fromhex("11 22 33 44")
            current[offset] ^= 0x01
            cases[name] = (current, bytes(requested), ["Hka_Ew.usSollGenerator"])
        target_race = bytearray(before)
        target_race[36:40] = bytes.fromhex("11 22 33 44")
        target_race[8:10] = requested[8:10]
        cases["target-race"] = (
            target_race,
            bytes(requested),
            ["Hka_Ew.usSollGenerator"],
        )
        time_requested = bytearray(before)
        time_requested[36:40] = bytes.fromhex("AA BB CC DD")
        time_race = bytearray(before)
        time_race[36:40] = bytes.fromhex("11 22 33 44")
        cases["time-is-target"] = (
            time_race,
            bytes(time_requested),
            ["Hka_Ew.ulSystemTime"],
        )
        undeclared_encoder_change = bytearray(requested)
        undeclared_encoder_change[10] ^= 0x01
        time_only_current = bytearray(before)
        time_only_current[36:40] = bytes.fromhex("11 22 33 44")
        cases["undeclared-encoder-change"] = (
            time_only_current,
            bytes(undeclared_encoder_change),
            ["Hka_Ew.usSollGenerator"],
        )

        for name, (current, after, keys) in cases.items():
            with self.subTest(name=name):
                frame = Frame("data", 1, b"", payload=b"\x00" + bytes(current))

                class ChangedSession:
                    def read_block(
                        self,
                        block,
                        packet=None,
                        timeout=0.9,
                        response_frame=frame,
                        current_payload=bytes(current),
                    ):
                        return BlockResult(
                            block,
                            1,
                            Response(b"", None, response_frame, 1.0),
                            0,
                            current_payload,
                        )

                    def write_block(self, *args, **kwargs):
                        raise AssertionError("unsafe rebased write must not happen")

                audit = service.write_payload(
                    ChangedSession(),
                    50,
                    bytes(before),
                    after,
                    keys,
                    WriteAllowlist(),
                    False,
                )
                self.assertFalse(audit.written)
                self.assertFalse(audit.write_attempted)
                self.assertIsNone(audit.ack_positive)
                self.assertEqual(audit.readback_attempts, 0)
                self.assertIn("changed since", audit.error)

    def test_live_write_rebase_requires_exact_block50_contract(self):
        pack = PackRepository()
        service = DachsService("/dev/null", 19200, 0.1, pack)
        for length in (40, 69, 71):
            with self.subTest(length=length):
                before = bytearray(length)
                after = bytearray(before)
                after[8:10] = (4700).to_bytes(2, "little")
                current = bytearray(before)
                current[36:40] = bytes.fromhex("11 22 33 44")
                frame = Frame("data", 1, b"", payload=b"\x00" + bytes(current))

                class WrongLengthSession:
                    def read_block(
                        self,
                        block,
                        packet=None,
                        timeout=0.9,
                        response_frame=frame,
                        current_payload=bytes(current),
                    ):
                        return BlockResult(
                            block,
                            1,
                            Response(b"", None, response_frame, 1.0),
                            0,
                            current_payload,
                        )

                    def write_block(self, *args, **kwargs):
                        raise AssertionError("wrong-length block must not be written")

                audit = service.write_payload(
                    WrongLengthSession(),
                    50,
                    bytes(before),
                    bytes(after),
                    ["Hka_Ew.usSollGenerator"],
                    WriteAllowlist(),
                    False,
                )
                self.assertFalse(audit.written)
                self.assertFalse(audit.write_attempted)
                self.assertIn("changed since", audit.error)

    def test_live_write_rebase_requires_canonical_system_time_mapping(self):
        for name, metadata_override in (
            ("wrong-offset", {"offset": 35}),
            ("wrong-size", {"size": 2}),
            ("packed", {"packed": True, "bit_offset": 0, "bit_length": 1}),
        ):
            with self.subTest(name=name):
                pack = PackRepository()
                before = bytearray(70)
                pack.encode_value(
                    before, "Hka_Ew.usSollGenerator", "5.3", block=50
                )
                after = bytearray(before)
                pack.encode_value(
                    after, "Hka_Ew.usSollGenerator", "4.7", block=50
                )
                current = bytearray(before)
                current[36:40] = bytes.fromhex("11 22 33 44")
                original_field_map = pack.field_map

                def wrong_field_map(
                    block,
                    override=metadata_override,
                    original=original_field_map,
                ):
                    fields = {
                        key: dict(metadata)
                        for key, metadata in original(block).items()
                    }
                    if int(block) == 50:
                        fields["Hka_Ew.ulSystemTime"].update(override)
                    return fields

                pack.field_map = wrong_field_map
                service = DachsService("/dev/null", 19200, 0.1, pack)
                frame = Frame(
                    "data", 1, b"", payload=b"\x00" + bytes(current)
                )

                class ChangedSession:
                    def read_block(
                        self,
                        block,
                        packet=None,
                        timeout=0.9,
                        response_frame=frame,
                        current_payload=bytes(current),
                    ):
                        return BlockResult(
                            block,
                            1,
                            Response(b"", None, response_frame, 1.0),
                            0,
                            current_payload,
                        )

                    def write_block(self, *args, **kwargs):
                        raise AssertionError(
                            "non-canonical system-time mapping must not be written"
                        )

                audit = service.write_payload(
                    ChangedSession(),
                    50,
                    bytes(before),
                    bytes(after),
                    ["Hka_Ew.usSollGenerator"],
                    WriteAllowlist(),
                    False,
                )

                self.assertFalse(audit.written)
                self.assertFalse(audit.write_attempted)
                self.assertIsNone(audit.prewrite_scope)
                self.assertIn("changed since", audit.error)

    def test_field_masks_cover_only_the_real_packed_field_bits(self):
        pack = PackRepository()
        service = DachsService("/dev/null", 19200, 0.1, pack)
        key = "Wartung_Ew1.Dicht_Wart.bGeraeusch"

        masks = service._field_masks(100, [key], 70)

        self.assertIsNotNone(masks)
        self.assertEqual(masks[32], 0b00000011)
        self.assertEqual(
            [index for index, mask in enumerate(masks) if mask],
            [32],
        )
        expected = bytearray(70)
        expected[32] = 0b01010101
        neighbor_bits_changed = bytearray(expected)
        neighbor_bits_changed[32] ^= 0b11111100
        target_bit_changed = bytearray(expected)
        target_bit_changed[32] ^= 0b00000001
        self.assertTrue(
            service._changed_fields_match(
                100, bytes(expected), bytes(neighbor_bits_changed), [key]
            )
        )
        self.assertFalse(
            service._changed_fields_match(
                100, bytes(expected), bytes(target_bit_changed), [key]
            )
        )

    def test_system_time_like_drift_is_strict_on_other_cpu_or_block(self):
        pack = PackRepository()
        cpu_one_before = bytearray(70)
        pack.encode_value(
            cpu_one_before, "Hka_Ew.usSollGenerator", "5.3", block=50
        )
        cpu_one_after = bytearray(cpu_one_before)
        pack.encode_value(
            cpu_one_after, "Hka_Ew.usSollGenerator", "4.7", block=50
        )
        cpu_one_current = bytearray(cpu_one_before)
        cpu_one_current[36:40] = bytes.fromhex("11 22 33 44")

        other_block_before = bytearray(70)
        other_block_after = bytearray(other_block_before)
        pack.encode_value(
            other_block_after,
            "Wartung_Ew1.Dicht_Wart.bGeraeusch",
            "2",
            raw_mode=True,
            block=100,
        )
        other_block_current = bytearray(other_block_before)
        other_block_current[36:40] = bytes.fromhex("11 22 33 44")

        for name, cpu, block, before, after, current, key in (
            (
                "other-cpu",
                1,
                50,
                cpu_one_before,
                cpu_one_after,
                cpu_one_current,
                "Hka_Ew.usSollGenerator",
            ),
            (
                "other-block",
                0,
                100,
                other_block_before,
                other_block_after,
                other_block_current,
                "Wartung_Ew1.Dicht_Wart.bGeraeusch",
            ),
        ):
            with self.subTest(name=name):
                frame = Frame(
                    "data", 1, b"", payload=b"\x00" + bytes(current)
                )

                class ChangedSession:
                    def read_block(
                        self,
                        requested_block,
                        packet=None,
                        timeout=0.9,
                        cpu=0,
                        response_frame=frame,
                        current_payload=bytes(current),
                    ):
                        return BlockResult(
                            requested_block,
                            1,
                            Response(b"", None, response_frame, 1.0),
                            0,
                            current_payload,
                        )

                    def write_block(self, *args, **kwargs):
                        raise AssertionError(
                            "system-time drift outside CPU 0/block 50 must not be written"
                        )

                audit = DachsService(
                    "/dev/null", 19200, 0.1, pack
                ).write_payload(
                    ChangedSession(),
                    block,
                    bytes(before),
                    bytes(after),
                    [key],
                    WriteAllowlist(),
                    False,
                    cpu=cpu,
                )

                self.assertFalse(audit.written)
                self.assertFalse(audit.write_attempted)
                self.assertIsNone(audit.prewrite_scope)
                self.assertIn("changed since", audit.error)

    def test_live_write_retries_a_stale_changed_field_readback(self):
        pack = PackRepository()
        service = DachsService(
            "/dev/null", 19200, 0.1, pack, readback_attempts=3, readback_delay=0
        )
        before = bytearray(70)
        pack.encode_value(before, "Hka_Ew.usSollGenerator", "5.3", block=50)
        after = bytearray(before)
        pack.encode_value(after, "Hka_Ew.usSollGenerator", "4.7", block=50)
        ack = Frame("ack", 2, b"", positive=True)
        reads = deque([bytes(before), bytes(before), bytes(after)])

        class WriteSession:
            def read_block(self, block, packet=None, timeout=0.9):
                payload = reads.popleft()
                frame = Frame("data", 1, b"", payload=b"\x00" + payload)
                return BlockResult(block, 1, Response(b"", None, frame, 1.0), 0, payload)

            def write_block(self, block, payload, packet=None, timeout=0.9):
                return Response(b"", ack, None, 1.0)

        audit = service.write_payload(
            WriteSession(), 50, bytes(before), bytes(after),
            ["Hka_Ew.usSollGenerator"], WriteAllowlist(), False,
        )

        self.assertTrue(audit.written)
        self.assertEqual(audit.readback_scope, "block")
        self.assertEqual(audit.readback_attempts, 2)

    def test_live_write_stops_when_block_changed(self):
        service = DachsService("/dev/null", 19200, 0.1, PackRepository())
        frame = Frame("data", 1, encode_data(b"\x00\x09", 1), payload=b"\x00\x09")

        class ChangedSession:
            def read_block(self, block, packet=None, timeout=0.9):
                return BlockResult(20, 1, Response(b"", None, frame, 1.0), 0, b"\x09")

            def write_block(self, *args, **kwargs):
                raise AssertionError("write must not happen after a changed-block check")

        audit = service.write_payload(ChangedSession(), 20, b"\x01", b"\x02", ["field.a"], WriteAllowlist(), False)
        self.assertFalse(audit.written)
        self.assertIn("changed since", audit.error)

    def test_atomic_json_write_replaces_destination_and_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "nested" / "backup.json"
            write_json_atomic(destination, {"ok": True})
            self.assertEqual(json.loads(destination.read_text()), {"ok": True})
            self.assertEqual(list(destination.parent.glob("*.tmp")), [])

    def test_history_batch_preserves_series_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            now = datetime.now(timezone.utc)
            store.record(now.isoformat(), [
                {"block": 24, "key": "field.a", "label": "A", "raw": 1, "value": 1, "unit": "°C", "rtt_ms": 1},
                {"block": 24, "key": "field.b", "label": "B", "raw": 2, "value": 2, "unit": "°C", "rtt_ms": 1},
            ])

            rows = store.measurements_batch(
                [("first", 24, "field.a"), ("second", 24, "field.b")],
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                100,
            )

            self.assertEqual(rows["first"][0]["field_key"], "field.a")
            self.assertEqual(rows["second"][0]["field_key"], "field.b")

    def test_history_batch_seeks_snapshot_buckets_once_and_fans_out_all_series(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime(2026, 8, 19, 10, 0, tzinfo=timezone.utc)
            values_by_row = []
            for row_index in range(4):
                values = [
                    [row_index * 100 + series_index, row_index + series_index / 10, 1.5]
                    for series_index in range(len(HISTORY_SERIES))
                ]
                values_by_row.append((
                    (start + timedelta(seconds=5 + row_index * 20)).isoformat(),
                    json.dumps({"values": values}),
                ))
            with store.database() as db:
                db.executemany(
                    "INSERT INTO history_samples(recorded_at,sample_json) VALUES(?,?)",
                    values_by_row,
                )

            statements = []
            original_connect = store._history_connect

            def traced_connect():
                db = original_connect()
                db.set_trace_callback(statements.append)
                return db

            store._history_connect = traced_connect
            first = HISTORY_SERIES[0]
            second = HISTORY_SERIES[1]
            original_json_loads = json.loads
            with patch("open_dachs_manager.web.json.loads", wraps=original_json_loads) as loads:
                result = store.measurements_batch(
                    [(first[0], first[2], first[3]), (second[0], second[2], second[3])],
                    start,
                    start + timedelta(seconds=80),
                    4,
                )

            self.assertEqual([row["value"] for row in result[first[0]]], [0.0, 3.0])
            self.assertEqual([row["value"] for row in result[second[0]]], [0.1, 3.1])
            self.assertEqual(loads.call_count, 4)
            snapshot_seeks = [
                statement for statement in statements
                if "FROM history_samples" in statement
                and "ORDER BY recorded_at" in statement
            ]
            # One bounded timestamp-only size probe, then one exact snapshot fanout.
            self.assertEqual(len(snapshot_seeks), 2)
            self.assertTrue(any("OFFSET 4096" in query for query in snapshot_seeks))

    def test_history_persists_selected_poll_fields_as_one_snapshot_per_cycle(self):
        self.assertEqual(DEFAULT_FAST_MONITOR_BLOCKS, (22, 24, 26))
        self.assertIn(20, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertIn(38, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertNotIn(26, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertEqual(DEFAULT_HISTORY_SAMPLE_INTERVAL, 0.0)
        self.assertEqual(len(HISTORY_SERIES), 22)
        self.assertEqual({block for block, _key in HISTORY_MEASUREMENT_KEYS}, {22, 24, 26})
        self.assertIn((22, "Hka_Bd.ulBetriebssekunden"), HISTORY_MEASUREMENT_KEYS)
        self.assertIn((24, "Hka_Mw1.sWirkleistung"), HISTORY_MEASUREMENT_KEYS)
        self.assertIn((26, "Hka_Mw2.Hka_UC.usFrequency1"), HISTORY_MEASUREMENT_KEYS)
        app = object.__new__(DachsWebApp)
        app.history_interval = DEFAULT_HISTORY_SAMPLE_INTERVAL
        app._last_history_sample = 100.0
        self.assertTrue(app._history_sample_due(100.0))
        app.history_interval = 0.75
        self.assertFalse(app._history_sample_due(100.749))
        self.assertTrue(app._history_sample_due(100.75))

        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            now = datetime.now(timezone.utc)
            snapshot_rows = [
                {
                    "block": block,
                    "key": key,
                    "label": title,
                    "raw": index,
                    "value": index / 10,
                    "unit": unit,
                    "rtt_ms": 1.5,
                }
                for index, (_series_id, title, block, key, unit, _color) in enumerate(HISTORY_SERIES)
            ]
            store.record_history_snapshot(now.isoformat(), snapshot_rows)
            with store.database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM history_samples").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0], 0)
            store.record((now - timedelta(seconds=10)).isoformat(), [{
                "block": 22,
                "key": "Hka_Bd.ulBetriebssekunden",
                "label": "Betriebsstunden gesamt",
                "raw": 1,
                "value": 1,
                "unit": "h",
                "rtt_ms": 1,
            }])
            rows = store.measurements_batch(
                [
                    ("hours", 22, "Hka_Bd.ulBetriebssekunden"),
                    ("power", 24, "Hka_Mw1.sWirkleistung"),
                    ("frequency", 26, "Hka_Mw2.Hka_UC.usFrequency1"),
                ],
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                100,
            )
            self.assertEqual(len(rows["hours"]), 2)
            self.assertEqual(rows["hours"][0]["field_key"], "Hka_Bd.ulBetriebssekunden")
            self.assertEqual(rows["power"][0]["field_key"], "Hka_Mw1.sWirkleistung")
            self.assertEqual(
                rows["frequency"][0]["field_key"],
                "Hka_Mw2.Hka_UC.usFrequency1",
            )

    def test_motor_status_history_records_transitions_and_sparse_heartbeats(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)

            def record(offset, status):
                store.record_history_snapshot(
                    (start + timedelta(seconds=offset)).isoformat(),
                    [{
                        "block": 24,
                        "key": "Hka_Mw1.bMotorStatus",
                        "label": "Motorstatus",
                        "raw": status,
                        "value": f"{status} (Status)",
                        "unit": "",
                        "rtt_ms": 1,
                    }],
                )

            for second in range(32):
                record(second, 16)
            record(32, 20)
            with store.database() as db:
                points = db.execute(
                    "SELECT recorded_at,status FROM motor_status_points ORDER BY recorded_at"
                ).fetchall()
            self.assertEqual([row["status"] for row in points], [16, 16, 20])
            self.assertEqual(
                [row["recorded_at"] for row in points],
                [
                    start.isoformat(),
                    (start + timedelta(seconds=30)).isoformat(),
                    (start + timedelta(seconds=32)).isoformat(),
                ],
            )
            segments = store.motor_status_segments(start, start + timedelta(seconds=60))
            self.assertEqual([segment["status"] for segment in segments], [16, 20])
            self.assertEqual(segments[0]["to"], (start + timedelta(seconds=32)).isoformat())

    def test_motor_status_observation_marks_short_recorder_outages_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)
            self.assertTrue(store.record_motor_status_observation(start.isoformat(), 35))
            self.assertTrue(store.record_motor_status_observation(
                (start + timedelta(seconds=10)).isoformat(),
                35,
            ))
            with store.database() as db:
                points = db.execute(
                    "SELECT recorded_at,status FROM motor_status_points ORDER BY recorded_at"
                ).fetchall()
            self.assertEqual(
                [(row["recorded_at"], row["status"]) for row in points],
                [
                    (start.isoformat(), 35),
                    ((start + timedelta(seconds=5)).isoformat(), None),
                    ((start + timedelta(seconds=10)).isoformat(), 35),
                ],
            )
            segments = store.motor_status_segments(start, start + timedelta(seconds=20))
            self.assertEqual(
                [(item["from"], item["to"], item["status"]) for item in segments],
                [
                    (start.isoformat(), (start + timedelta(seconds=5)).isoformat(), 35),
                    ((start + timedelta(seconds=10)).isoformat(), (start + timedelta(seconds=20)).isoformat(), 35),
                ],
            )

    def test_motor_status_restart_recovers_the_last_real_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            store = DachsStore(path)
            start = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)

            def snapshot(offset):
                store.record_history_snapshot(
                    (start + timedelta(seconds=offset)).isoformat(),
                    [{
                        "block": 24,
                        "key": "Hka_Mw1.bMotorStatus",
                        "label": "Motorstatus",
                        "raw": 35,
                        "value": "35 (KEINE Stellmotorbewegung)",
                        "unit": "",
                        "rtt_ms": 1,
                    }],
                )

            for second in range(21):
                snapshot(second)
            store.record_history_snapshot(
                (start + timedelta(seconds=20.75)).isoformat(),
                [{
                    "block": 22,
                    "key": "Hka_Bd.ulBetriebssekunden",
                    "label": "Betriebssekunden",
                    "raw": 123,
                    "value": 123,
                    "unit": "s",
                    "rtt_ms": 1,
                }],
            )
            restarted = DachsStore(path)
            self.assertFalse(restarted.record_motor_status_observation(
                (start + timedelta(seconds=23)).isoformat(),
                35,
            ))
            with restarted.database() as db:
                points = db.execute(
                    "SELECT recorded_at,status FROM motor_status_points ORDER BY recorded_at"
                ).fetchall()
            self.assertEqual(
                [(row["recorded_at"], row["status"]) for row in points],
                [(start.isoformat(), 35)],
            )

    def test_motor_status_current_outage_is_closed_without_waiting_for_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)
            self.assertTrue(store.record_motor_status_observation(start.isoformat(), 35))
            self.assertFalse(store.record_motor_status_missing(
                (start + timedelta(seconds=5)).isoformat()
            ))
            self.assertTrue(store.record_motor_status_missing(
                (start + timedelta(seconds=6)).isoformat()
            ))
            self.assertFalse(store.record_motor_status_missing(
                (start + timedelta(seconds=20)).isoformat()
            ))
            with store.database() as db:
                points = db.execute(
                    "SELECT recorded_at,status FROM motor_status_points ORDER BY recorded_at"
                ).fetchall()
            self.assertEqual(
                [(row["recorded_at"], row["status"]) for row in points],
                [
                    (start.isoformat(), 35),
                    ((start + timedelta(seconds=5)).isoformat(), None),
                ],
            )
            self.assertEqual(
                store.motor_status_segments(start, start + timedelta(seconds=20)),
                [{
                    "from": start.isoformat(),
                    "to": (start + timedelta(seconds=5)).isoformat(),
                    "status": 35,
                }],
            )

    def test_motor_status_backfill_completion_is_bound_to_its_database(self):
        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.db"
            first = DachsStore(first_path)
            self.assertIsNone(first.history_migration("motor-status-v1"))
            first.complete_history_migration("motor-status-v1", {"inserted": 12})
            self.assertEqual(
                DachsStore(first_path).history_migration("motor-status-v1")["details"],
                {"inserted": 12},
            )
            second = DachsStore(Path(directory) / "restored.db")
            self.assertIsNone(second.history_migration("motor-status-v1"))

    def test_motor_status_segments_leave_recording_outages_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)
            with store.database() as db:
                db.executemany(
                    "INSERT INTO motor_status_points(recorded_at,status) VALUES(?,?)",
                    [
                        (start.isoformat(), 35),
                        ((start + timedelta(seconds=30)).isoformat(), 35),
                        ((start + timedelta(seconds=300)).isoformat(), 35),
                    ],
                )
            segments = store.motor_status_segments(start, start + timedelta(seconds=330))
            self.assertEqual([segment["status"] for segment in segments], [35, 35])
            self.assertEqual(segments[0]["to"], (start + timedelta(seconds=60)).isoformat())
            self.assertEqual(segments[1]["from"], (start + timedelta(seconds=300)).isoformat())

    def test_motor_status_backfill_keeps_every_short_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime.now(timezone.utc) - timedelta(hours=1)
            status_index = next(
                index
                for index, item in enumerate(HISTORY_SERIES)
                if item[2:4] == (24, "Hka_Mw1.bMotorStatus")
            )
            snapshots = []
            for offset, status in enumerate((16, 20, 21, 22, 35)):
                values = [None] * len(HISTORY_SERIES)
                values[status_index] = [status, f"{status} (Status)", 1]
                snapshots.append((
                    (start + timedelta(milliseconds=750 * offset)).isoformat(),
                    json.dumps({"version": 1, "values": values}),
                ))
            with store.database() as db:
                db.executemany(
                    "INSERT INTO history_samples(recorded_at,sample_json) VALUES(?,?)",
                    snapshots,
                )

            result = store.backfill_motor_status_points()

            self.assertTrue(result["complete"])
            self.assertEqual(result["scanned"], 5)
            with store.database() as db:
                statuses = [
                    row["status"]
                    for row in db.execute(
                        "SELECT status FROM motor_status_points ORDER BY recorded_at"
                    )
                ]
            self.assertEqual(statuses, [16, 20, 21, 22, 35])
            self.assertFalse(store.record_motor_status_observation(
                (start + timedelta(seconds=4)).isoformat(),
                35,
            ))

    def test_motor_status_backfill_preserves_a_newer_in_memory_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            start = datetime.now(timezone.utc) - timedelta(hours=1)
            self.assertTrue(store.record_motor_status_observation(start.isoformat(), 35))
            self.assertFalse(store.record_motor_status_observation(
                (start + timedelta(seconds=3)).isoformat(),
                35,
            ))

            result = store.backfill_motor_status_points()

            self.assertTrue(result["complete"])
            self.assertFalse(store.record_motor_status_observation(
                (start + timedelta(seconds=7)).isoformat(),
                35,
            ))
            with store.database() as db:
                points = db.execute(
                    "SELECT recorded_at,status FROM motor_status_points ORDER BY recorded_at"
                ).fetchall()
            self.assertEqual(
                [(row["recorded_at"], row["status"]) for row in points],
                [(start.isoformat(), 35)],
            )

    def test_motor_status_history_endpoint_is_authenticated_and_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(
                directory,
                admin_password="AdminPasswort123",
                guest_password="GastPasswort123",
            )
            app = DachsWebApp(data_dir=directory, interval=60)
            token = app.login("gast", "GastPasswort123")[0]
            start = datetime.now(timezone.utc) - timedelta(minutes=5)
            with app.store.database() as db:
                db.executemany(
                    "INSERT INTO motor_status_points(recorded_at,status) VALUES(?,?)",
                    [
                        (start.isoformat(), 20),
                        ((start + timedelta(seconds=5)).isoformat(), 21),
                        ((start + timedelta(seconds=10)).isoformat(), 22),
                    ],
                )
            server = DachsHTTPServer(("127.0.0.1", 0), app)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            path = "/api/motor-status-history?" + urlencode({
                "from": start.isoformat(),
                "to": (start + timedelta(seconds=20)).isoformat(),
            })

            def request(cookie=None):
                connection = http.client.HTTPConnection(*server.server_address, timeout=2)
                headers = {"Cookie": f"open_dachs_session={cookie}"} if cookie else {}
                connection.request("GET", path, headers={"Origin": f"http://{connection.host}:{connection.port}", "X-Open-Dachs-Request": "1", **(headers)} )
                response = connection.getresponse()
                payload = json.loads(response.read().decode("utf-8"))
                connection.close()
                return response.status, payload

            try:
                self.assertEqual(request()[0], 401)
                status, payload = request(token)
                self.assertEqual(status, 200)
                self.assertEqual(
                    [segment["status"] for segment in payload["segments"]],
                    [20, 21, 22],
                )
                self.assertFalse(payload["backfill_complete"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_adaptive_history_keeps_motor_window_and_rolls_idle_data(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            now = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)

            def rows(rpm, temperature):
                return [
                    {"block": 24, "key": "Hka_Mw1.usDrehzahl", "label": "Drehzahl", "raw": rpm, "value": rpm, "unit": "1/min", "type": "u16"},
                    {"block": 24, "key": "Hka_Mw1.Temp.sbMotor", "label": "Motortemperatur", "raw": temperature, "value": temperature, "unit": "°C", "type": "s8"},
                ]

            far_idle = now - timedelta(hours=27)
            pre_start = now - timedelta(hours=25, minutes=15)
            motor_start = now - timedelta(hours=24, minutes=30)
            motor_stop = now - timedelta(hours=24, minutes=20)
            store.record_adaptive_snapshot(far_idle.isoformat(), rows(0, 42))
            store.record_adaptive_snapshot(pre_start.isoformat(), rows(0, 44))
            store.record_adaptive_snapshot(motor_start.isoformat(), rows(1500, 78))
            store.record_adaptive_snapshot(motor_stop.isoformat(), rows(0, 75))

            with store.database() as db:
                preserved = db.execute(
                    "SELECT preserve FROM adaptive_raw_samples WHERE recorded_at=?", (pre_start.isoformat(),)
                ).fetchone()[0]
            self.assertEqual(preserved, 1)

            result = store.compact_adaptive_history(now, max_buckets=16)
            self.assertGreaterEqual(result["compacted_rows"], 1)
            with store.database() as db:
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM adaptive_raw_samples WHERE recorded_at=?", (far_idle.isoformat(),)
                ).fetchone())
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM adaptive_raw_samples WHERE recorded_at=?", (pre_start.isoformat(),)
                ).fetchone())
                self.assertGreater(db.execute("SELECT COUNT(*) FROM adaptive_rollups").fetchone()[0], 0)

            points = store.adaptive_history_between(
                24,
                "Hka_Mw1.Temp.sbMotor",
                now - timedelta(hours=28),
                now,
                100,
            )
            self.assertIn("rollup", {item["kind"] for item in points})
            self.assertIn("raw", {item["kind"] for item in points})
            rollup = next(item for item in points if item["kind"] == "rollup")
            self.assertEqual(rollup["first"], 42)
            self.assertEqual(rollup["last"], 42)

    def test_api_tokens_are_hashed_scoped_revocable_and_settings_are_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            created = app.store.create_api_token("admin", "EDOMI Heizung", ["read", "history", "write"])
            self.assertTrue(created["token"].startswith("odm_"))
            listed = app.store.api_tokens()[0]
            self.assertNotIn("token", listed)
            self.assertEqual(listed["scopes"], ["history", "read", "write"])
            principal = app.store.authenticate_api_token(created["token"])
            self.assertEqual(principal["name"], "EDOMI Heizung")
            self.assertFalse(app.api_settings()["write_enabled"])
            enabled = app.set_api_settings({"write_enabled": True, "auth_level": 5})
            self.assertTrue(enabled["write_enabled"])
            self.assertEqual(enabled["auth_level"], 5)
            app.store.update_api_token(created["id"], scopes=["read"], enabled=False)
            self.assertIsNone(app.store.authenticate_api_token(created["token"]))
            app.store.delete_api_token(created["id"])
            self.assertEqual(app.store.api_tokens(), [])

    def test_api_request_id_is_atomic_payload_bound_and_replayable(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            created = app.store.create_api_token("admin", "EDOMI Idempotenz", ["write"])
            principal = app.store.authenticate_api_token(created["token"])
            app.set_api_settings({"write_enabled": True, "auth_level": 4})
            started = threading.Event()
            release = threading.Event()
            writes = []

            def slow_write(*args):
                writes.append(args)
                started.set()
                release.wait(timeout=2)
                return {"written": True, "readback_ok": True, "error": None}

            app.write_block = slow_write
            payload = {
                "block": 50,
                "key": "Hka_Ew.usAufstellhoehe",
                "value": 100,
                "request_id": "parallel-1",
            }
            first = {}

            def execute_first():
                try:
                    first["result"] = app.execute_api_set_value(principal, payload)
                except Exception as exc:  # pragma: no cover - asserted below
                    first["error"] = exc

            thread = threading.Thread(target=execute_first)
            thread.start()
            self.assertTrue(started.wait(timeout=1))

            before = time.monotonic()
            self.assertEqual(len(app.store.api_tokens()), 1)
            self.assertLess(time.monotonic() - before, 0.5)
            with self.assertRaises(APIRequestConflictError):
                app.store.delete_api_token(created["id"])
            with self.assertRaises(APIRequestConflictError):
                app.execute_api_set_value(principal, payload)

            release.set()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", first)
            self.assertEqual(len(writes), 1)

            replay = app.execute_api_set_value(principal, payload)
            self.assertTrue(replay["replayed"])
            self.assertEqual(len(writes), 1)
            with self.assertRaises(APIRequestConflictError):
                app.execute_api_set_value(principal, {**payload, "value": 200})
            self.assertEqual(len(writes), 1)

    def test_legacy_api_request_schema_is_migrated_conservatively(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "legacy.db"
            db = sqlite3.connect(database)
            try:
                db.execute(
                    "CREATE TABLE api_requests ("
                    "token_id INTEGER NOT NULL, request_id TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, response_json TEXT NOT NULL, "
                    "PRIMARY KEY(token_id, request_id))"
                )
                db.execute(
                    "INSERT INTO api_requests(token_id,request_id,created_at,response_json) "
                    "VALUES(1,'legacy-1','2026-08-10T00:00:00+00:00','{\"ok\":true}')"
                )
                db.commit()
            finally:
                db.close()

            store = DachsStore(database)
            with store.database() as db:
                columns = {
                    row["name"]: row for row in db.execute("PRAGMA table_info(api_requests)")
                }
                migrated = db.execute(
                    "SELECT request_hash,status FROM api_requests WHERE request_id='legacy-1'"
                ).fetchone()
            self.assertIn("request_hash", columns)
            self.assertIn("status", columns)
            self.assertEqual(migrated["request_hash"], "")
            self.assertEqual(migrated["status"], "completed")
            with self.assertRaises(APIRequestConflictError):
                store.reserve_api_request(1, "legacy-1", "new-fingerprint")

    def test_api_offline_validation_uses_the_complete_block_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            key = "Hka_Bd.MaxTemp.sbRaumKreis2"
            metadata = app.pack.field_map(22)[key]
            self.assertGreater(int(metadata["offset"]) + int(metadata["size"]), 70)
            app._validate_api_value_offline(22, 0, key, 42)

    def test_edomi_api_requires_bearer_scope_and_keeps_writes_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            created = app.store.create_api_token("admin", "EDOMI Test", ["read", "write"])
            server = DachsHTTPServer(("127.0.0.1", 0), app)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(method, path, *, token=None, body=None):
                connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                connection.request(method, path, body=json.dumps(body or {}) if body is not None else None, headers={"Origin": f"http://{connection.host}:{connection.port}", "X-Open-Dachs-Request": "1", **(headers)} )
                response = connection.getresponse()
                payload = json.loads(response.read().decode("utf-8"))
                connection.close()
                return response.status, payload

            try:
                self.assertEqual(request("GET", "/api/v1/live")[0], 401)
                status, live = request("GET", "/api/v1/live", token=created["token"])
                self.assertEqual(status, 200)
                self.assertEqual(live["schema"], "open-dachs-api-live/v1")
                status, denied = request(
                    "POST",
                    "/api/v1/actions/set-value",
                    token=created["token"],
                    body={"block": 50, "key": "Hka_Ew.usSollGenerator", "value": 4.7, "request_id": "test-1"},
                )
                self.assertEqual(status, 403)
                self.assertIn("deaktiviert", denied["error"])

                app.set_api_settings({"write_enabled": True, "auth_level": 4})
                writes = []

                def checked_write(*args):
                    writes.append(args)
                    return {"written": True, "readback_ok": True, "error": None}

                app.write_block = checked_write
                action = {
                    "block": 50,
                    "key": "Hka_Ew.usAufstellhoehe",
                    "value": 100,
                    "request_id": "http-idempotent-1",
                }
                status, written = request(
                    "POST", "/api/v1/actions/set-value",
                    token=created["token"], body=action,
                )
                self.assertEqual(status, 200)
                self.assertFalse(written["replayed"])
                status, replay = request(
                    "POST", "/api/v1/actions/set-value",
                    token=created["token"], body=action,
                )
                self.assertEqual(status, 200)
                self.assertTrue(replay["replayed"])
                status, conflict = request(
                    "POST", "/api/v1/actions/set-value",
                    token=created["token"], body={**action, "value": 200},
                )
                self.assertEqual(status, 409)
                self.assertIn("andere Aktion", conflict["error"])
                self.assertEqual(len(writes), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_maintenance_traffic_light_uses_remaining_values(self):
        self.assertEqual(maintenance_status({"Wartung_Cache.sDeltaBh": 800, "Wartung_Cache.sDeltaTage": 90})["level"], "green")
        self.assertEqual(maintenance_status({"Wartung_Cache.sDeltaBh": 199, "Wartung_Cache.sDeltaTage": 60})["level"], "yellow")
        self.assertEqual(maintenance_status({"Wartung_Cache.sDeltaBh": -1, "Wartung_Cache.sDeltaTage": 60})["level"], "red")
        self.assertEqual(maintenance_status({"Wartung_Cache.fStehtAn": True})["level"], "red")
        self.assertIn(104, DEFAULT_SLOW_MONITOR_BLOCKS)
        self.assertTrue(web_monitor_field_visible(104, "Wartung_Cache.sDeltaBh"))
        self.assertFalse(web_monitor_field_visible(104, "Wartung_Cache.Reserve[0]"))

    def test_maintenance_protocol_requires_every_checklist_item_on_completion(self):
        gas_items = checklist_definition("gas")
        protocol = {
            "fuel_type": "gas", "technician": "Service", "notes": "",
            "checklist": {item["id"]: "yes" for item in gas_items}, "measurements": {},
        }
        self.assertEqual(validate_protocol(protocol, complete=True)["technician"], "Service")
        protocol["checklist"].pop(gas_items[0]["id"])
        with self.assertRaisesRegex(ValueError, "nicht bewertete"):
            validate_protocol(protocol, complete=True)

    def test_maintenance_status_choices_match_field_widths(self):
        gas_items = checklist_definition("gas")
        by_id = {item["id"]: item for item in gas_items}
        self.assertEqual(by_id["geraeusch"]["allowed_status"], ["yes", "no", "corrected"])
        self.assertEqual(by_id["kabelbaum"]["allowed_status"], ["yes", "no"])
        protocol = {
            "fuel_type": "gas", "technician": "Service", "notes": "",
            "checklist": {item["id"]: "yes" for item in gas_items}, "measurements": {},
        }
        protocol["checklist"]["geraeusch"] = "corrected"
        self.assertEqual(validate_protocol(protocol, complete=True)["checklist"]["geraeusch"], "corrected")
        protocol["checklist"]["kabelbaum"] = "corrected"
        with self.assertRaisesRegex(ValueError, "unzulässiger Wartungsstatus"):
            validate_protocol(protocol, complete=True)

    def test_packed_maintenance_fields_preserve_neighbor_bits_for_gas_and_oil(self):
        pack = PackRepository()
        packed = bytearray(70)
        packed[32] = 0b10100101
        pack.encode_value(
            packed, "Wartung_Ew1.Dicht_Wart.bKraftstoff_Abgas", "2", raw_mode=True, block=100
        )
        self.assertEqual(packed[32], 0b10101001)
        decoded = {field.key: field.raw for field in pack.decode(100, bytes(packed))}
        self.assertEqual(decoded["Wartung_Ew1.Dicht_Wart.bKraftstoff_Abgas"], 2)
        self.assertEqual(decoded["Wartung_Ew1.Dicht_Wart.bHeizwasser"], 2)
        with self.assertRaisesRegex(ValueError, "does not fit 1-bit"):
            pack.encode_value(
                packed, "Wartung_Ew1.Flags_Allg1.fIsoIntKabelbaum", "2", raw_mode=True, block=100
            )

        oil = bytearray(70)
        oil[36] = 0xA5
        oil[37] = 0x80
        for item in checklist_definition("oil"):
            pack.encode_value(oil, item["controller_key"], "1", raw_mode=True, block=100)
        self.assertEqual(oil[36], 0xA5)
        self.assertEqual(oil[37], 0xFF)

    def test_maintenance_archive_and_pdf_export(self):
        report = {"generated_at": "2026-08-02T12:00:00+00:00", "generated_by": "admin", "blocks": {}, "maintenance_status": {}}
        protocol = {"fuel_type": "gas", "technician": "Firma", "notes": "ok", "checklist": {}, "measurements": {}}
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            created = store.create_maintenance_report("admin", "gas", report, protocol)
            self.assertEqual(created["status"], "draft")
            self.assertEqual(store.maintenance_reports()[0]["technician"], "Firma")
        pdf = report_pdf(report, protocol)
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"xref", pdf)

    def test_open_and_completed_maintenance_reports_can_be_deleted(self):
        report = {"generated_at": "2026-08-08T12:00:00+00:00", "blocks": {}}
        protocol = {
            "fuel_type": "gas", "technician": "Firma", "notes": "ok",
            "checklist": {}, "supplemental": {}, "measurements": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            draft = store.create_maintenance_report("admin", "gas", report, protocol)
            completed = store.create_maintenance_report("admin", "gas", report, protocol)
            store.complete_maintenance_report(completed["id"], {
                "mode": "demo", "controller_written": False,
            })

            self.assertEqual(store.delete_maintenance_report(draft["id"]), {
                "id": draft["id"], "status": "draft",
            })
            self.assertEqual(store.delete_maintenance_report(completed["id"]), {
                "id": completed["id"], "status": "completed",
            })
            self.assertEqual(store.maintenance_reports(), [])
            with self.assertRaisesRegex(KeyError, "nicht gefunden"):
                store.delete_maintenance_report(completed["id"])

    def test_maintenance_delete_http_endpoint_requires_admin(self):
        class App:
            def __init__(self):
                self.deleted = []

            @staticmethod
            def session_user(token):
                return {
                    "admin-token": {"username": "admin", "role": "admin"},
                    "guest-token": {"username": "gast", "role": "guest"},
                }.get(token)

            def delete_maintenance_report(self, report_id):
                self.deleted.append(report_id)
                return {"id": report_id, "status": "completed"}

        app = App()
        server = DachsHTTPServer(("127.0.0.1", 0), app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(token=None):
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            headers = {"Cookie": f"open_dachs_session={token}"} if token else {}
            connection.request("DELETE", "/api/maintenance/reports/7", headers={"Origin": f"http://{connection.host}:{connection.port}", "X-Open-Dachs-Request": "1", **(headers)} )
            response = connection.getresponse()
            body = json.loads(response.read().decode("utf-8"))
            connection.close()
            return response.status, body

        try:
            self.assertEqual(request()[0], 401)
            self.assertEqual(request("guest-token")[0], 403)
            status, body = request("admin-token")
            self.assertEqual(status, 200)
            self.assertEqual(body["deleted"], {"id": 7, "status": "completed"})
            self.assertEqual(app.deleted, [7])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_compact_report_uses_three_pages_and_marks_demo_as_non_writing(self):
        report = {
            "generated_at": "2026-08-03T12:00:00+00:00",
            "generated_by": "admin",
            "pack_rev": "50",
            "blocks": {},
            "snapshot": {"attempted_blocks": [20, 22], "captured_blocks": [20, 22], "failed_blocks": []},
            "maintenance_status": {"title": "Wartung im Plan"},
        }
        protocol = {
            "fuel_type": "gas", "technician": "Firma", "notes": "Demotest",
            "checklist": {}, "supplemental": {}, "measurements": {},
        }
        completion = {
            "mode": "demo", "controller_written": False,
            "completed_at": "2026-08-03T12:30:00+00:00", "username": "admin",
        }
        html = report_html(report, protocol, completion)
        self.assertEqual(html.count(b"<section class='page'>"), 3)
        self.assertIn(f"Open Dachs Manager · V3 {__version__}".encode(), html)
        self.assertIn("DEMOLAUF · KEIN REGLERWRITE".encode(), html)
        self.assertIn("Keine Reglerdaten geschrieben".encode(), html)
        pdf = report_pdf(report, protocol, completion)
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertEqual(pdf.count(b"/Type /Page\n"), 3)

    def test_uncertain_report_never_claims_a_successful_controller_write(self):
        from reportlab import rl_config

        report = {
            "generated_at": "2026-08-03T12:00:00+00:00",
            "generated_by": "admin",
            "pack_rev": "50",
            "blocks": {},
            "snapshot": {
                "attempted_blocks": [20, 22],
                "captured_blocks": [20, 22],
                "failed_blocks": [],
            },
            "maintenance_status": {"title": "Wartung im Plan"},
        }
        protocol = {
            "fuel_type": "gas",
            "technician": "Firma",
            "notes": "Zustand prüfen",
            "checklist": {},
            "supplemental": {},
            "measurements": {},
        }
        completion = {
            "mode": "live",
            "controller_written": True,
            "uncertain": True,
            "completed_at": "2026-08-03T12:30:00+00:00",
            "username": "admin",
        }

        text = "\n".join(report_text_lines(report, protocol, completion))
        html = report_html(report, protocol, completion).decode("utf-8")
        self.assertIn("ZIELZUSTAND UNKLAR", text)
        self.assertIn("Zustand unklar", html)
        self.assertNotIn("geschrieben + Readback", text)
        self.assertNotIn("geschrieben + Readback", html)
        self.assertNotIn(">kontrolliert<", html)

        old_compression = rl_config.pageCompression
        rl_config.pageCompression = 0
        try:
            pdf = report_pdf(report, protocol, completion)
        finally:
            rl_config.pageCompression = old_compression
        self.assertEqual(pdf.count(b"/Type /Page\n"), 3)
        self.assertIn(b"Zustand unklar", pdf)
        self.assertNotIn(b"geschrieben + Readback", pdf)
        self.assertNotIn(b"kontrolliert", pdf)

    def test_maintenance_export_is_blocked_while_live_completion_is_in_flight(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            report_id = app.store.create_maintenance_report(
                "admin",
                "gas",
                {"blocks": {}, "maintenance_status": {}},
                {
                    "fuel_type": "gas",
                    "technician": "Firma",
                    "notes": "",
                    "checklist": {},
                    "supplemental": {},
                    "measurements": {},
                },
            )["id"]
            with app.store.lock, app.store.database() as database:
                database.execute(
                    "UPDATE maintenance_reports SET status='completing' WHERE id=?",
                    (report_id,),
                )
            for export_type in ("json", "html", "pdf"):
                with self.subTest(export_type=export_type):
                    with self.assertRaisesRegex(ValueError, "abschluss läuft"):
                        app.maintenance_export(report_id, export_type)

    def test_maintenance_start_archives_every_addressable_block_in_one_session(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            service = SyntheticMaintenanceService(app.pack, fuel_raw=8)
            app.service = service

            item = app.create_maintenance_report("admin")

            self.assertEqual(service.sessions, 1)
            self.assertEqual(service.reads, list(BACKUP_TARGETS))
            self.assertEqual(item["status"], "draft")
            self.assertEqual(item["fuel_type"], "oil")
            self.assertEqual(item["protocol"]["fuel_type"], "oil")
            self.assertEqual(len(item["report"]["blocks"]), len(BACKUP_TARGETS))
            self.assertEqual(len(item["snapshot"]["captured_targets"]), 42)
            self.assertEqual(item["snapshot"]["failed_blocks"], [])
            self.assertTrue(item["snapshot"]["complete"])
            archive = item["backup_archive"]
            self.assertTrue(archive["ready"])
            self.assertTrue(archive["verified"])
            self.assertEqual(archive["successful_targets"], 42)
            self.assertEqual(archive["restorable_count"], 36)
            archive_path = Path(directory) / "backup-archive" / archive["filename"]
            self.assertEqual(archive_path.stat().st_mode & 0o777, 0o600)

            unknown_service = SyntheticMaintenanceService(app.pack, fuel_raw=0)
            app.service = unknown_service
            with self.assertRaisesRegex(RuntimeError, "Kraftstoffart wurde nicht eindeutig ermittelt"):
                app.create_maintenance_report("admin")
            self.assertEqual(unknown_service.sessions, 1)
            self.assertEqual(len(app.store.maintenance_reports()), 1)
            self.assertEqual(len(list((Path(directory) / "backup-archive").glob("*.json"))), 1)

    def test_maintenance_start_requires_core_snapshot_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            app.service = SyntheticMaintenanceService(app.pack, failed={(0, 100)})
            with self.assertRaisesRegex(ValueError, "nicht vollständig verifiziert"):
                app.create_maintenance_report("admin")
            self.assertEqual(app.store.maintenance_reports(), [])
            self.assertEqual(
                list((Path(directory) / "backup-archive").glob("*.json")), []
            )

    def test_maintenance_fuel_type_is_cross_checked_locked_and_inconsistency_is_visible(self):
        fields = [{"key": "Hka_Mw1.bKraftstofftyp", "raw": 8}]
        payload = bytearray(70)
        payload[54] = 0x08
        self.assertEqual(fuel_type_from_block24(fields, bytes(payload)), ("oil", 8))
        # Pre-1.1.0 decoding: wrong offset gave raw 0 while the payload held 0x08.
        self.assertEqual(
            fuel_type_from_block24([{"key": "Hka_Mw1.bKraftstofftyp", "raw": 0}], bytes(payload))[0],
            "unknown",
        )
        legacy = {
            "version": 1,
            "fuel_type": "gas",
            "blocks": {"24": {"payload_hex": bytes(payload).hex(), "fields": []}},
        }
        check = maintenance_fuel_check(legacy, {"fuel_type": "oil"}, "oil")
        self.assertEqual(check["fuel_type"], "oil")
        self.assertFalse(check["consistent"])
        self.assertFalse(check["locked"])
        self.assertEqual(check["payload_fuel_type"], "oil")
        self.assertIn("Führend ist Heizöl", check["message"])
        self.assertIn("Snapshot nennt Gas", check["message"])
        self.assertIn("0x08 = Heizöl", check["message"])
        # Legacy reports keep their stored values; validation stays unlocked.
        self.assertEqual(validate_protocol({"fuel_type": "oil"}, report=legacy)["fuel_type"], "oil")

        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            app.service = SyntheticMaintenanceService(app.pack, fuel_raw=8)
            item = app.create_maintenance_report("admin")
            self.assertEqual(item["report"]["fuel_type"], "oil")
            self.assertEqual(
                item["report"]["fuel_source"],
                {"key": "Hka_Mw1.bKraftstofftyp", "address": "0x000f0a", "raw": 8},
            )
            self.assertTrue(item["fuel_check"]["consistent"])
            self.assertTrue(item["fuel_check"]["locked"])
            self.assertIsNone(item["fuel_check"]["message"])
            protocol = dict(item["protocol"], fuel_type="gas")
            with self.assertRaisesRegex(ValueError, "Regler-Typcode festgelegt"):
                app.save_maintenance_report(item["id"], protocol)
            saved = app.save_maintenance_report(item["id"], dict(item["protocol"]))
            self.assertEqual(saved["fuel_type"], "oil")

    def test_controller_clock_offset_is_read_only_and_fail_closed(self):
        now = datetime(2026, 10, 26, 7, 30, 0, tzinfo=timezone.utc)  # 08:30:00 MEZ
        controller = datetime(2026, 10, 26, 8, 35, 51)
        raw = int((controller - datetime(2000, 1, 1)).total_seconds())
        payload = bytearray(70)
        payload[36:40] = raw.to_bytes(4, "little")
        clock = controller_clock_status(bytes(payload), 0.0, 25.0, now=now)
        self.assertTrue(clock["available"])
        self.assertEqual(clock["controller_time"], "2026-10-26T08:35:51")
        self.assertEqual(clock["offset_seconds"], 351)
        self.assertEqual(clock["odm_time"], "2026-10-26T08:30:00+01:00")
        # Offset refers to the read moment, not to the API request time.
        self.assertEqual(controller_clock_status(bytes(payload), 10.0, 25.0, now=now)["offset_seconds"], 361)
        for args, error in (
            ((None, None), "nicht gelesen"),
            ((bytes(payload), 26.0), "veraltet"),
            ((bytes(40), 0.0), "ungültige Reglerzeit"),
            ((bytes(30), 0.0), "zu kurz"),
        ):
            stale = controller_clock_status(*args, 25.0, now=now)
            self.assertFalse(stale["available"])
            self.assertIsNone(stale["controller_time"])
            self.assertIsNone(stale["offset_seconds"])
            self.assertIn(error, stale["error"])

        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            self.assertFalse(app.live()["controller_clock"]["available"])
            app._display_slow_payloads[50] = (bytes(payload), time.monotonic())
            live_clock = app.live()["controller_clock"]
            self.assertTrue(live_clock["available"])
            self.assertEqual(live_clock["controller_time"], "2026-10-26T08:35:51")
            app._display_slow_payloads[50] = (bytes(payload), time.monotonic() - 3600)
            self.assertFalse(app.live()["controller_clock"]["available"])

    def test_maintenance_report_comparison_calculates_counter_deltas(self):
        def report(hours, starts):
            return {"blocks": {
                "20": {"fields": []},
                "22": {"fields": [
                    {"key": "Hka_Bd.ulBetriebssekunden", "value": hours},
                    {"key": "Hka_Bd.ulAnzahlStarts", "value": starts},
                ]},
                "104": {"fields": []},
            }}
        comparison = report_comparison(report(120, 10), report(100, 7))
        rows = {row["key"]: row for row in comparison["rows"]}
        self.assertEqual(rows["operating_hours"]["delta"], 20)
        self.assertEqual(rows["starts"]["delta"], 3)

    def test_maintenance_completion_writes_values_then_only_confirmation_bit(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(
                data_dir=directory, interval=60, maintenance_live_writes=True
            )
            app.service = SyntheticMaintenanceService(app.pack, fuel_raw=128)
            report = app.create_maintenance_report("admin")
            protocol = report["protocol"]
            protocol.update({"technician": "Service", "notes": "fertig"})
            protocol["checklist"] = {
                item["id"]: "yes" for item in checklist_definition("gas")
            }
            protocol["measurements"] = {
                "Wartung_Ew1.Vorher.bOelstand": "5.0"
            }
            protocol["checklist"]["geraeusch"] = "corrected"
            protocol["checklist"]["kabelbaum"] = "no"
            result = app.complete_maintenance(
                "admin", report["id"], protocol, 5, "1234", MAINTENANCE_CONFIRMATION,
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["completion"]["auth_level_requested"], 5)
            self.assertEqual(result["completion"]["auth_level_granted"], 5)
            self.assertEqual([item[0] for item in app.service.writes], [100, 104])
            self.assertEqual(app.service.reads.count((0, 100)), 2)
            self.assertEqual(app.service.reads.count((0, 104)), 2)
            before100, after100, changed100 = app.service.writes[0][1:4]
            self.assertEqual(after100[:7], b"Service")
            self.assertEqual(after100[20], 50)
            self.assertEqual(after100[32], 0x56)
            self.assertEqual(after100[33], 0xFE)
            self.assertEqual(after100[34], 0xAF)
            self.assertEqual(after100[36], 0xAF)
            self.assertEqual(after100[37], 0x5A)
            self.assertEqual(before100[37], after100[37])
            self.assertIn("Wartung_Ew1.Flags_Gas.fZuendkerze", changed100)
            self.assertNotIn("Wartung_Ew1.Flags_Oel.fKraftstofffilter", changed100)
            before104, after104 = app.service.writes[1][1:3]
            self.assertEqual(before104[0], 0xA1)
            self.assertEqual(after104[0], 0xA3)
            self.assertEqual(after104[1:], before104[1:])

    def test_live_completion_rejects_controller_mismatch_before_any_write(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(
                data_dir=directory, interval=60, maintenance_live_writes=True
            )
            service = SyntheticMaintenanceService(app.pack, fuel_raw=128)
            app.service = service
            report = app.create_maintenance_report("admin")
            protocol = report["protocol"]
            protocol.update({"technician": "Service", "notes": "fertig"})
            protocol["checklist"] = {
                item["id"]: "yes" for item in checklist_definition("gas")
            }
            service.authenticate = lambda _session, level, _pass4: SimpleNamespace(
                ok=True,
                granted_level=level,
                serial_number="9999999999",
            )

            with self.assertRaisesRegex(PermissionError, "Regleridentität"):
                app.complete_maintenance(
                    "admin",
                    report["id"],
                    protocol,
                    4,
                    "1234",
                    MAINTENANCE_CONFIRMATION,
                )

            self.assertEqual(service.writes, [])
            self.assertEqual(app.store.maintenance_report(report["id"])["status"], "draft")

    def test_attempted_live_write_failure_makes_report_uncertain(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(
                data_dir=directory, interval=60, maintenance_live_writes=True
            )
            service = SyntheticMaintenanceService(app.pack, fuel_raw=128)
            app.service = service
            report = app.create_maintenance_report("admin")
            protocol = report["protocol"]
            protocol.update({"technician": "Service", "notes": "fertig"})
            protocol["checklist"] = {
                item["id"]: "yes" for item in checklist_definition("gas")
            }

            def failed_write(
                _session, block, before, after, changed_keys, _allowlist, dry_run
            ):
                service.writes.append(
                    (block, bytes(before), bytes(after), tuple(changed_keys), dry_run)
                )
                return SimpleNamespace(
                    as_dict=lambda: {
                        "block": block,
                        "written": False,
                        "write_attempted": True,
                        "readback_ok": False,
                        "ack_positive": None,
                        "error": "synthetischer Readback-Fehler",
                        "changed_keys": list(changed_keys),
                    }
                )

            service.write_payload = failed_write
            with self.assertRaisesRegex(RuntimeError, "synthetischer Readback-Fehler"):
                app.complete_maintenance(
                    "admin",
                    report["id"],
                    protocol,
                    4,
                    "1234",
                    MAINTENANCE_CONFIRMATION,
                )

            recovered = app.store.maintenance_report(report["id"])
            self.assertEqual(recovered["status"], "uncertain")
            self.assertTrue(recovered["completion"]["uncertain"])
            self.assertEqual([item[0] for item in service.writes], [100])
            with self.assertRaisesRegex(ValueError, "unklarem Abschlusszustand"):
                app.delete_maintenance_report(report["id"])

    def test_local_intermediate_maintenance_http_endpoint_is_admin_only(self):
        class App:
            def __init__(self):
                self.calls = []

            @staticmethod
            def session_user(token):
                return {
                    "admin-token": {"username": "admin", "role": "admin"},
                    "guest-token": {"username": "gast", "role": "guest"},
                }.get(token)

            def complete_local_intermediate_maintenance(self, username, report_id, protocol, reason):
                self.calls.append((username, report_id, protocol, reason))
                return {"id": report_id, "maintenance_number": "4.1"}

        app = App()
        server = DachsHTTPServer(("127.0.0.1", 0), app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(token=None):
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"open_dachs_session={token}"
            connection.request(
                "POST", "/api/maintenance/reports/7/complete-local-intermediate",
                body=json.dumps({"protocol": {"fuel_type": "gas"}, "reason": "Lokal"}),
                headers={"Origin": f"http://{connection.host}:{connection.port}", "X-Open-Dachs-Request": "1", **(headers)} ,
            )
            response = connection.getresponse()
            body = json.loads(response.read().decode("utf-8"))
            connection.close()
            return response.status, body

        try:
            self.assertEqual(request()[0], 401)
            self.assertEqual(request("guest-token")[0], 403)
            status, body = request("admin-token")
            self.assertEqual(status, 200)
            self.assertEqual(body["maintenance_number"], "4.1")
            self.assertEqual(app.calls, [("admin", 7, {"fuel_type": "gas"}, "Lokal")])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_local_intermediate_maintenance_requires_reason_numbers_persists_and_exports(self):
        class NoHardwareService:
            def __getattr__(self, name):
                raise AssertionError(f"local intermediate maintenance must not call transport/auth/write: {name}")

        protocol = {
            "fuel_type": "gas", "technician": "", "notes": "Zwischenstand",
            "checklist": {}, "supplemental": {}, "measurements": {},
        }
        report = {
            "generated_at": "2026-10-23T12:00:00+00:00",
            "generated_by": "admin",
            "blocks": {"104": {"fields": [
                {"key": "Wartung_Cache.bZaehler", "value": 4},
            ]}},
            "maintenance_status": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            store = DachsStore(path)
            app = SimpleNamespace(store=store, service=NoHardwareService(), pack=PackRepository())
            app.maintenance_report = lambda item_id: DachsWebApp.maintenance_report(app, item_id)

            first_id = store.create_maintenance_report("admin", "gas", report, protocol)["id"]
            with self.assertRaisesRegex(ValueError, "Grund"):
                DachsWebApp.complete_local_intermediate_maintenance(
                    app, "admin", first_id, protocol, "   "
                )
            self.assertEqual(store.maintenance_report(first_id)["status"], "draft")
            with self.assertRaisesRegex(ValueError, "500"):
                DachsWebApp.complete_local_intermediate_maintenance(
                    app, "admin", first_id, protocol, "x" * 501
                )

            first = DachsWebApp.complete_local_intermediate_maintenance(
                app, "admin", first_id, protocol, "Ölstand kontrolliert"
            )
            second_id = store.create_maintenance_report("admin", "gas", report, protocol)["id"]
            second = DachsWebApp.complete_local_intermediate_maintenance(
                app, "admin", second_id, protocol, "Filter vorzeitig erneuert"
            )
            self.assertEqual(first["maintenance_number"], "4.1")
            self.assertEqual(second["maintenance_number"], "4.2")
            self.assertEqual(first["completion_mode"], "local_intermediate")
            self.assertFalse(first["completion"]["controller_written"])
            self.assertFalse(first["completion"]["auth_used"])
            self.assertFalse(first["completion"]["serial_session_opened"])
            self.assertEqual(first["completion"]["audits"], [])

            restarted = DachsStore(path)
            persisted = restarted.maintenance_report(second_id)
            self.assertEqual(persisted["maintenance_number"], "4.2")
            self.assertEqual(persisted["local_reason"], "Filter vorzeitig erneuert")
            export = report_html(
                persisted["report"], persisted["protocol"], persisted["completion"]
            ).decode("utf-8")
            self.assertIn("ZWISCHENWARTUNG 4.2", export)
            self.assertIn("Filter vorzeitig erneuert", export)
            json_body = json.loads(
                DachsWebApp.maintenance_export(app, second_id, "json")[0]
            )
            self.assertEqual(json_body["completion"]["maintenance_number"], "4.2")

    def test_local_intermediate_fallback_and_regular_completion_remain_compatible(self):
        protocol = {
            "fuel_type": "gas", "technician": "Firma", "notes": "",
            "checklist": {item["id"]: "yes" for item in checklist_definition("gas")},
            "supplemental": {}, "measurements": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            missing_counter = {"generated_at": "2026-10-23T12:00:00+00:00", "blocks": {}}
            local_id = store.create_maintenance_report("admin", "gas", missing_counter, protocol)["id"]
            local = store.complete_local_intermediate_maintenance(
                local_id, protocol, "admin", "Fallback prüfen"
            )
            self.assertEqual(local["maintenance_number"], "0.1")

            regular_id = store.create_maintenance_report("admin", "gas", missing_counter, protocol)["id"]
            regular = store.complete_maintenance_report(regular_id, {
                "mode": "demo", "controller_written": False,
            })
            self.assertEqual(regular["maintenance_kind"], "regular")
            self.assertIsNone(regular["maintenance_number"])
            self.assertEqual(regular["completion_mode"], "demo")

    def test_maintenance_demo_completion_never_opens_serial_or_writes(self):
        class NoHardwareService:
            def session(self):
                raise AssertionError("demo completion must not open the serial worker")

        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / "history.db")
            protocol = {
                "fuel_type": "gas", "technician": "Demo Service", "notes": "Test",
                "checklist": {item["id"]: "yes" for item in checklist_definition("gas")},
                "supplemental": {item["id"]: "done" for item in supplemental_definition()},
                "measurements": {},
            }
            report_id = store.create_maintenance_report(
                "admin", "gas", {"blocks": {}, "maintenance_status": {}}, protocol,
            )["id"]
            app = SimpleNamespace(store=store, service=NoHardwareService(), pack=PackRepository())
            app.maintenance_report = lambda item_id: DachsWebApp.maintenance_report(app, item_id)
            result = DachsWebApp.complete_maintenance(
                app, "admin", report_id, protocol, -1, "", MAINTENANCE_DEMO_CONFIRMATION,
                demo=True,
            )
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["completion_mode"], "demo")
            self.assertFalse(result["completion"]["controller_written"])
            self.assertFalse(result["completion"]["confirmation_bit_set"])
            self.assertEqual(result["completion"]["audits"], [])


def _write_allowlist(*keys):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"mode": "explicit", "keys": list(keys)}, handle)
    handle.close()
    # The caller only needs the file during construction of WriteAllowlist.
    return handle.name


if __name__ == "__main__":
    unittest.main()

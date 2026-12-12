"""Read-only status helpers shared by the Open Dachs CLI and TUI.

Everything here only reads: block reads and the fixed CPU-0 RAM reads that
the web UI already uses (release byte 0x0ea1, manual mode 0x1b5a and the
runtime counter 0x0f0e).  No frame is built by hand and nothing is written;
the exact response validators of ``web`` are reused instead of duplicated.
"""

from __future__ import annotations

from datetime import datetime, timezone

from .network_protection import (
    NETWORK_PROTECTION_CPUS,
    decode_network_protection,
    network_protection_name,
    validate_network_block,
    validate_network_cpu,
)
from .transport import TransportError
from .web import (
    DACHS_CONTROL_MANUAL_MODE_REQUEST,
    DACHS_CONTROL_MASK,
    DACHS_CONTROL_READ_REQUEST,
    DACHS_CONTROL_RELEASE_FIELD,
    MOTOR_STATUS_KEY,
    SERVICE_RESET_TEMPERATURE_LIMITS,
    DachsWebApp,
    dachs_control_read_byte,
    web_measurement_valid,
)

STATUS_SCHEMA = "open-dachs-cli-status/v1"
NETWORK_SCHEMA = "open-dachs-cli-network/v1"
# Section errors are reported per section; anything else is a real failure.
_SECTION_ERRORS = (TransportError, RuntimeError, ValueError, KeyError)
# Short grid summary: mean voltage, frequency and power per phase.
_NETWORK_SUMMARY_NAMES = (
    "usMeanVoltageL1", "usMeanVoltageL2", "usMeanVoltageL3",
    "usMeanFrequencyL1", "usMeanFrequencyL2", "usMeanFrequencyL3",
    "sMeanPowerL1", "sMeanPowerL2", "sMeanPowerL3",
)


def _unavailable(exc: Exception) -> dict:
    return {"available": False, "error": str(exc) or exc.__class__.__name__}


def format_seconds(seconds: int) -> str:
    """Render a second count as H:MM:SS (hours are not wrapped at 24)."""
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _field(fields, key: str, block: int):
    field = next((item for item in fields if item.key == key), None)
    if field is None:
        raise TransportError(f"{key} fehlt in Block {block}")
    return field


def _int_raw(field, label: str) -> int:
    raw = field.raw
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TransportError(f"{label}: ungültiger Rohwert {raw!r}")
    return raw


def _read_block22(service, session) -> dict:
    result, fields = service.decoded_block(session, 22)
    if not result.ok:
        raise TransportError(f"Block 22 nicht lesbar (status={result.status!r})")
    fault = _field(fields, "Hka_Bd.bStoerung", 22)
    release = _field(fields, DACHS_CONTROL_RELEASE_FIELD, 22)
    raw = _int_raw(fault, "Servicecode")
    # The controller stores the service code minus 100; 0 means "none".
    code = raw + 100 if raw else 0
    title = service.pack.service_labels.get(f"sc.{code}") if code else None
    return {
        "service_code": {
            "available": True,
            "code": code,
            "raw": raw,
            "text": str(fault.value),
            "catalog_title": title,
        },
        "release_word": _int_raw(release, "Lauffreigabe"),
    }


def _read_block24(service, session) -> dict:
    result, fields = service.decoded_block(session, 24)
    if not result.ok:
        raise TransportError(f"Block 24 nicht lesbar (status={result.status!r})")
    motor = _field(fields, MOTOR_STATUS_KEY, 24)
    temperatures = []
    for key, label, minimum, maximum in SERVICE_RESET_TEMPERATURE_LIMITS:
        field = next((item for item in fields if item.key == key), None)
        value = None
        if field is not None and web_measurement_valid(24, key, field.value, field.raw):
            try:
                value = float(field.value)
            except (TypeError, ValueError):
                value = None
        temperatures.append({
            "key": key, "label": label, "value_c": value,
            "minimum_c": minimum, "maximum_c": maximum,
        })
    return {
        "motor_status": {
            "available": True,
            "raw": _int_raw(motor, "Motorstatus"),
            "text": str(motor.value),
        },
        "temperatures": temperatures,
    }


def _read_run_release(service, session, release_word: int | None) -> dict:
    def read_byte(request: bytes, label: str) -> int:
        response = session.request(
            request, session.next_packet(), timeout=service.timeout, cpu=0
        )
        return dachs_control_read_byte(response, request, label)

    release_byte = read_byte(DACHS_CONTROL_READ_REQUEST, "Ein/Aus")
    manual_mode = read_byte(DACHS_CONTROL_MANUAL_MODE_REQUEST, "Handbetrieb")
    # Block 22 carries the same byte in the high half of the release word.
    consistent = None if release_word is None else ((release_word >> 8) & 0xFF) == release_byte
    return {
        "available": True,
        "address": "0x0ea1",
        "release_byte": release_byte,
        "release_byte_hex": f"0x{release_byte:02x}",
        "enabled": bool(release_byte & DACHS_CONTROL_MASK),
        "manual_mode": manual_mode,
        "manual_mode_active": manual_mode != 0,
        "block22_consistent": consistent,
    }


def _read_runtime(session, recorded_at: str) -> dict:
    sample = DachsWebApp._read_runtime_24h(session, recorded_at)
    counter = int(sample["counter_seconds"])
    return {
        "available": True,
        "address": sample["counter_address"],
        "counter_seconds": counter,
        "counter_text": format_seconds(counter),
        "remaining_run_seconds": int(sample["remaining_run_seconds"]),
        "shutdown_threshold_seconds": int(sample["shutdown_threshold_seconds"]),
        "threshold_reached": bool(sample["threshold_reached"]),
        "night_shutdown_gate_reached": bool(sample["night_shutdown_gate_reached"]),
        "semantics": sample["semantics"],
        "validated_samples": int(sample["validated_samples"]),
    }


def read_network_target(service, session, cpu: int, block: int) -> dict:
    """Read and decode one reviewed network-protection block (read-only)."""
    cpu = validate_network_cpu(cpu)
    block = validate_network_block(block)
    result = service.read_block(session, block, cpu=cpu)
    if not result.ok:
        raise RuntimeError(
            f"Netzschutz CPU {cpu}, Block {block} konnte nicht gelesen werden "
            f"(status={result.status!r})"
        )
    return {
        "schema": NETWORK_SCHEMA,
        "cpu": cpu,
        "block": block,
        "name": network_protection_name(cpu, block),
        "payload_len": len(result.payload),
        "rtt_ms": round(result.response.elapsed_ms, 1),
        "fields": [
            {
                "key": item["key"], "label": item["label"], "raw": item["raw"],
                "value": item["value"], "unit": item["unit"],
            }
            for item in decode_network_protection(cpu, result.payload, block=block)
        ],
    }


def read_network_targets(service, session, cpus, blocks) -> list[dict]:
    """Read several network targets; a failing target is reported, not fatal."""
    records = []
    for cpu in cpus:
        for block in blocks:
            try:
                records.append({"ok": True, **read_network_target(service, session, cpu, block)})
            except _SECTION_ERRORS as exc:
                records.append({
                    "ok": False, "cpu": cpu, "block": block,
                    "name": network_protection_name(cpu, block),
                    "error": str(exc), "fields": [],
                })
    return records


def collect_status(service, session, *, include_network: bool = False, now: datetime | None = None) -> dict:
    """Collect one read-only snapshot; every section fails closed on its own."""
    recorded_at = (now or datetime.now(timezone.utc)).isoformat()
    status: dict = {"schema": STATUS_SCHEMA, "recorded_at": recorded_at}
    release_word = None
    try:
        block22 = _read_block22(service, session)
        status["service_code"] = block22["service_code"]
        release_word = block22["release_word"]
    except _SECTION_ERRORS as exc:
        status["service_code"] = _unavailable(exc)
    try:
        block24 = _read_block24(service, session)
        status["motor_status"] = block24["motor_status"]
        status["temperatures"] = {"available": True, "items": block24["temperatures"]}
    except _SECTION_ERRORS as exc:
        status["motor_status"] = _unavailable(exc)
        status["temperatures"] = _unavailable(exc)
    try:
        status["run_release"] = _read_run_release(service, session, release_word)
    except _SECTION_ERRORS as exc:
        status["run_release"] = _unavailable(exc)
    try:
        status["runtime_counter"] = _read_runtime(session, recorded_at)
    except _SECTION_ERRORS as exc:
        status["runtime_counter"] = _unavailable(exc)
    if include_network:
        targets = read_network_targets(service, session, NETWORK_PROTECTION_CPUS, (21,))
        summary = []
        for target in targets:
            fields = [f for f in target["fields"] if f["key"].split(".")[-1] in _NETWORK_SUMMARY_NAMES]
            summary.append({**target, "fields": fields})
        status["network_protection"] = {"available": all(t["ok"] for t in targets), "targets": summary}
    status["complete"] = all(
        status[name].get("available") for name in
        ("service_code", "motor_status", "temperatures", "run_release", "runtime_counter")
    ) and (not include_network or status["network_protection"]["available"])
    return status


def format_status(status: dict) -> list[str]:
    """Render a status snapshot as plain German text lines."""
    lines = [f"Stand: {status['recorded_at']}"]

    def section(name: str):
        item = status.get(name)
        if item is not None and not item.get("available"):
            return None, f"  nicht verfügbar: {item.get('error', '?')}"
        return item, ""

    lines.append("Servicecode:")
    item, note = section("service_code")
    if item is None:
        lines.append(note)
    else:
        title = item["catalog_title"]
        # The decoded text normally carries the title already; avoid repeating it.
        suffix = f" (Katalog: {title})" if title and title not in item["text"] else ""
        lines.append(f"  {item['text']}{suffix}")
    lines.append("Motorstatus:")
    item, note = section("motor_status")
    lines.append(note if item is None else f"  {item['text']}")
    lines.append("Dachs Ein/Aus (RAM 0x0ea1):")
    item, note = section("run_release")
    if item is None:
        lines.append(note)
    else:
        lines.append(f"  {'EIN' if item['enabled'] else 'AUS'} (Byte {item['release_byte_hex']})")
        if item["manual_mode_active"]:
            lines.append(f"  Hand-/Aktortest aktiv (RAM 0x1b5a={item['manual_mode']})")
        if item["block22_consistent"] is False:
            lines.append("  WARNUNG: RAM 0x0ea1 und Block 22 widersprechen sich")
    lines.append("Laufzeitzähler (0x0f0e, aktive Laufzeit):")
    item, note = section("runtime_counter")
    if item is None:
        lines.append(note)
    else:
        lines.append(
            f"  {item['counter_text']} · Rest bis Schwelle "
            f"{format_seconds(item['remaining_run_seconds'])}"
            + (" · Schwelle erreicht" if item["threshold_reached"] else "")
        )
    lines.append("Temperaturen:")
    item, note = section("temperatures")
    if item is None:
        lines.append(note)
    else:
        for entry in item["items"]:
            value = "-" if entry["value_c"] is None else f"{entry['value_c']:.1f} °C"
            lines.append(f"  {entry['label']}: {value}")
    network = status.get("network_protection")
    if network is not None:
        lines.append("Netzschutz (Live-Werte, nur lesen):")
        for target in network["targets"]:
            if not target["ok"]:
                lines.append(f"  CPU {target['cpu']}: nicht verfügbar: {target['error']}")
                continue
            values = ", ".join(f"{f['label']} {f['value']} {f['unit']}".strip() for f in target["fields"])
            lines.append(f"  CPU {target['cpu']}: {values}")
    return lines


def format_network(records: list[dict]) -> list[str]:
    """Render network-protection reads as plain text lines."""
    lines: list[str] = []
    for record in records:
        lines.append(f"[CPU {record['cpu']} · Block {record['block']}] {record['name']}")
        if not record["ok"]:
            lines.append(f"  nicht verfügbar: {record['error']}")
            continue
        for item in record["fields"]:
            unit = f" {item['unit']}" if item["unit"] else ""
            lines.append(f"  {item['label']} [{item['key']}] = {item['value']}{unit}")
    return lines


def fault_catalog(pack, code: int | None, search: str, limit: int) -> dict:
    """Look up the bundled fault catalogue offline; no serial access."""
    if code is not None:
        if not 1 <= code <= 65535:
            raise ValueError("--code muss zwischen 1 und 65535 liegen")
        catalog = pack.service_catalog(str(code), 500)
        catalog["items"] = [item for item in catalog["items"] if int(item["code"]) == code]
        catalog["truncated"] = False
    else:
        catalog = pack.service_catalog(search, limit)
    return catalog


def format_fault_catalog(catalog: dict, detail: bool) -> list[str]:
    """Render fault catalogue entries; causes and measures only with detail."""
    if not catalog["available"]:
        return ["Fehlerkatalog nicht verfügbar"]
    lines = []
    for item in catalog["items"]:
        lines.append(f"SC {item['code']}: {item['text']}")
        if detail:
            for label, key in (("Ursache", "causes"), ("Maßnahme", "measures")):
                for entry in item.get(key, []):
                    lines.append(f"    {label}: {entry.get('text', '')}")
    if not catalog["items"]:
        lines.append("keine Treffer")
    elif catalog["truncated"]:
        lines.append("… weitere Treffer; --limit erhöhen oder Suche eingrenzen")
    return lines

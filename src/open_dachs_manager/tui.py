"""Compact, keyboard-driven Open Dachs Manager TUI.

The UI is deliberately a frontend.  It never constructs a serial frame by
itself; reads and guarded writes go through DachsService.  Status and
network-protection screens are strictly read-only.
"""

from __future__ import annotations

import curses
import json
import re

from contextlib import ExitStack

from .auth import validate_auth_level, authenticated_session
from .cli_status import collect_status, format_network, format_status, read_network_targets
from .mapping import WriteAllowlist, is_reserved_key
from .network_protection import NETWORK_PROTECTION_BLOCKS, NETWORK_PROTECTION_CPUS
from .service import validate_generic_write_payload
from .transport import validate_block

MIN_HEIGHT = 8
MIN_WIDTH = 40
KEY_ESC = 27
KEY_PAGE_STEP = 10
HELP_LINES = (
    "Tasten (Blockansicht)",
    "  ↑/↓ oder k/j   Feld wählen          PgUp/PgDn  10 Felder",
    "  ←/→            Block wechseln       Home/End   Anfang/Ende",
    "  g              Blocknummer eingeben (0..255, nur zugeordnete Blöcke)",
    "  /              Filter nach Schlüssel oder Bezeichnung (leer = aus)",
    "  Enter          Feld bearbeiten (Esc bricht ab)",
    "  F2 oder s      Dry-Run bzw. Live-Schreiben (mit Rückfrage)",
    "  r              Block neu lesen (verwirft vorgemerkte Änderungen)",
    "  i              Status: Servicecode, Motor, Ein/Aus, Laufzeitzähler",
    "  n              Netzschutz CPU 1/2, Blöcke 16/20/21 (nur lesen, n = weiter)",
    "  a              letztes Schreib-Audit",
    "  ? oder F1      diese Hilfe",
    "  q, Esc, F10    beenden (Rückfrage bei vorgemerkten Änderungen)",
    "Status-, Netzschutz-, Audit- und Hilfeansicht sind schreibgeschützt;",
    "q/Esc/b kehrt zur Blockansicht zurück, r liest neu.",
)


def _safe(value) -> str:
    return str(value if value is not None else "").replace("\x00", " ")


def _edit_value(field):
    if str(field.metadata.get("type", "")).lower() == "version":
        return field.value
    if re.search(r"(?i)(\.bstoerung$|\.bwarnung$|\.bstoercode$|\.bwarncode$|bmeldecodetypereturn$|\.bstatusflags$|\.bwarntypmodul$)", field.key):
        return field.raw
    return field.value


def _put(stdscr, row: int, text: str, attr=0) -> None:
    """Write one clipped line; tiny or resized terminals must never crash."""
    height, width = stdscr.getmaxyx()
    if not 0 <= row < height or width < 2:
        return
    try:
        stdscr.addnstr(row, 0, text, max(1, width - 1), attr)
    except curses.error:
        pass


def _visible_fields(state) -> list:
    needle = str(state.get("filter") or "").casefold()
    fields = state["fields"]
    if not needle:
        return fields
    return [f for f in fields if needle in f.key.casefold() or needle in _safe(f.label).casefold()]


def _footer(state) -> str:
    scope = "all" if state["allowlist"].allow_all else str(len(state["allowlist"].keys))
    text = f" raw={len(state['payload'])}B | write-scope={scope} | {state['block_index'] + 1}/{len(state['block_ids'])}"
    if state.get("filter"):
        text += f" | Filter '{state['filter']}'"
    return text


def _draw_lines(stdscr, state, title: str) -> None:
    height, _width = stdscr.getmaxyx()
    lines = state["lines"]
    capacity = max(1, height - 4)
    state["scroll"] = max(0, min(state["scroll"], max(0, len(lines) - capacity)))
    _put(stdscr, 3, f" {title}", curses.A_BOLD)
    for row, line in enumerate(lines[state["scroll"]:state["scroll"] + capacity], start=4):
        _put(stdscr, row, line)
    _put(stdscr, height - 1, f" Zeilen {state['scroll'] + 1}-{min(len(lines), state['scroll'] + capacity)}/{len(lines)} | schreibgeschützt", curses.A_DIM)


def _draw(stdscr, service, state):
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    if height < MIN_HEIGHT or width < MIN_WIDTH:
        _put(stdscr, 0, f"Terminal zu klein ({width}x{height}); mind. {MIN_WIDTH}x{MIN_HEIGHT}. q beendet.")
        stdscr.refresh()
        return
    view = state.get("view", "block")
    mode = "WRITE" if state["write_enabled"] else "DRY-RUN"
    names = {"status": "Status", "network": "Netzschutz", "audit": "Audit", "help": "Hilfe"}
    where = names.get(view) or f"Block {state['block']} {service.pack.block_name(state['block'])}"
    _put(stdscr, 0, f" OPEN DACHS  |  {where}  |  {mode} ", curses.A_BOLD)
    auth = state.get("auth")
    auth_text = "AUTH n/a"
    if auth is not None:
        auth_text = f"AUTH requested={auth.requested_level} granted={auth.granted_level}"
    if view == "block":
        hint = f"changed={len(state['changed'])} | ? Hilfe | i Status | n Netz | g Block | / Filter | Enter edit | F2 speichern | q Ende"
    else:
        hint = "q/Esc zurück | r neu lesen | ↑/↓ PgUp/PgDn blättern"
    _put(stdscr, 1, f" {auth_text} | {hint} ")
    if state.get("message"):
        _put(stdscr, 2, " " + _safe(state["message"]).replace("\n", " "), curses.A_REVERSE)
    if view != "block":
        _draw_lines(stdscr, state, names[view])
        stdscr.refresh()
        return

    max_rows = max(1, height - 5)
    rows = _visible_fields(state)
    cursor = min(state["cursor"], max(0, len(rows) - 1))
    if state["block"] == 18:
        history = state.get("history") or {}
        entries = history.get("entries", [])
        current = history.get("current_ring")
        _put(stdscr, 3, f" Meldungsliste · aktueller Ring: {current if current is not None else '-'} · Rohfelder editierbar", curses.A_BOLD)
        history_limit = min(len(entries), max(1, min(10, (max_rows - 2) // 2)))
        for row_no, entry in enumerate(entries[:history_limit], start=4):
            mark = "*" if entry.get("active") else " "
            line = (
                f"{mark} [{entry['index']:02d}] {_safe(entry.get('timestamp_text') or '-'):<19} "
                f"{_safe(entry.get('message'))[:34]:<34} ID={entry.get('message_id') if entry.get('message_id') is not None else '-':<5} "
                f"Typ={entry.get('type')} {_safe(entry.get('type_label'))[:20]} Modul={entry.get('module')} {_safe(entry.get('module_label'))}"
            )
            _put(stdscr, row_no, line)
        raw_heading = 4 + history_limit
        if raw_heading < height - 1:
            _put(stdscr, raw_heading, " Rohfelder (Cursor + Enter bearbeiten, F2 = Dry-Run/Write)", curses.A_DIM)
        field_start = raw_heading + 1
        field_capacity = max(1, height - 1 - field_start)
        start = max(0, min(cursor - field_capacity // 2, max(0, len(rows) - field_capacity)))
        for row_no, field in enumerate(rows[start:start + field_capacity], start=field_start):
            idx = start + row_no - field_start
            attr = curses.A_REVERSE if idx == cursor else curses.A_NORMAL
            changed = "*" if field.key in state["changed"] else " "
            line = f"{changed} {_safe(field.label)[:28]:<28} {_safe(field.key)[:42]:<42} = {_safe(_edit_value(field))}"
            _put(stdscr, row_no, line, attr)
    else:
        start = max(0, min(cursor - max_rows // 2, max(0, len(rows) - max_rows)))
        for row_no, field in enumerate(rows[start:start + max_rows], start=4):
            idx = start + row_no - 4
            attr = curses.A_REVERSE if idx == cursor else curses.A_NORMAL
            changed = "*" if field.key in state["changed"] else " "
            line = f"{changed} {_safe(field.label)[:28]:<28} {_safe(field.key)[:42]:<42} = {_safe(field.value)} {_safe(field.unit)}"
            _put(stdscr, row_no, line, attr)
    _put(stdscr, height - 1, _footer(state), curses.A_DIM)
    stdscr.refresh()


def _load_block(service, state, block: int) -> None:
    with service.session() as session:
        result = service.read_block(session, block)
    if not result.ok:
        raise RuntimeError(f"block {block} read failed (status={result.status!r})")
    state["block"] = block
    state["payload"] = bytearray(result.payload)
    state["baseline"] = bytes(result.payload)
    state["history"] = service.pack.meldehist(result.payload) if block == 18 else None
    state["fields"] = [field for field in service.pack.display_fields(block, result.payload) if state["show_reserved"] or not is_reserved_key(field.key)]
    state["field_keys"] = {field.key for field in state["fields"]}
    state["changed"].clear()
    state["cursor"] = 0


def _load_status(service, state) -> bool:
    """Read one status snapshot into the read-only line view; True if complete."""
    with service.session() as session:
        snapshot = collect_status(service, session)
    state["lines"] = format_status(snapshot)
    state["scroll"] = 0
    state["view"] = "status"
    return bool(snapshot["complete"])


def _load_network(service, state, advance: bool = True) -> bool:
    """Read one network-protection target (CPU/block) into the line view; True if read."""
    targets = [(cpu, block) for cpu in NETWORK_PROTECTION_CPUS for block in NETWORK_PROTECTION_BLOCKS]
    index = state.get("network_index", -1)
    index = (index + 1) % len(targets) if advance and state.get("view") == "network" else max(0, index)
    cpu, block = targets[index]
    with service.session() as session:
        records = read_network_targets(service, session, (cpu,), (block,))
    state["network_index"] = index
    state["lines"] = format_network(records) + [f"Ziel {index + 1}/{len(targets)} · n = nächstes Ziel"]
    state["scroll"] = 0
    state["view"] = "network"
    return all(record["ok"] for record in records)


def _show_audit(state) -> None:
    audit = state.get("last_audit")
    state["lines"] = (
        json.dumps(audit, ensure_ascii=False, indent=2).splitlines()
        if audit else ["Noch kein Schreib-Audit in dieser Sitzung."]
    )
    state["scroll"] = 0
    state["view"] = "audit"


def _read_line(stdscr, prompt: str, initial: str = "") -> str | None:
    """Read one line with Backspace/Enter/Esc; return None when cancelled."""
    buffer = list(initial)
    while True:
        height, _width = stdscr.getmaxyx()
        stdscr.move(height - 2, 0)
        stdscr.clrtoeol()
        _put(stdscr, height - 2, prompt + "".join(buffer))
        stdscr.refresh()
        key = stdscr.getch()
        if key in (curses.KEY_ENTER, 10, 13):
            return "".join(buffer)
        if key == KEY_ESC:
            return None
        if key in (curses.KEY_BACKSPACE, 127, 8):
            if buffer:
                buffer.pop()
        elif 32 <= key < 0x110000 and key not in range(curses.KEY_MIN, curses.KEY_MAX + 1):
            buffer.append(chr(key))


def _confirm(stdscr, prompt: str) -> bool:
    """Ask a yes/no question; only an explicit j/y answers yes."""
    height, _width = stdscr.getmaxyx()
    stdscr.move(height - 2, 0)
    stdscr.clrtoeol()
    _put(stdscr, height - 2, f" {prompt} [j/N] ", curses.A_REVERSE)
    stdscr.refresh()
    return stdscr.getch() in (ord("j"), ord("J"), ord("y"), ord("Y"))


def _edit(stdscr, service, state):
    rows = _visible_fields(state)
    if not rows:
        state["message"] = "kein Feld ausgewählt"
        return
    field = rows[min(state["cursor"], len(rows) - 1)]
    raw = _read_line(stdscr, f" {field.key} [{_edit_value(field)}] > ")
    if not raw:
        state["message"] = "edit cancelled"
        return
    try:
        service.pack.encode_value(state["payload"], field.key, raw, block=state["block"])
        state["changed"].add(field.key)
        # Refresh the rendered field from the edited payload.
        state["fields"] = [field for field in service.pack.display_fields(state["block"], bytes(state["payload"])) if state["show_reserved"] or not is_reserved_key(field.key)]
        state["message"] = f"staged {field.key} (not written yet)"
    except Exception as exc:
        state["message"] = f"edit error: {exc}"


def _save(service, state):
    if not state["changed"]:
        state["message"] = "nothing changed"
        return
    validate_generic_write_payload(
        0,
        state["block"],
        state["baseline"],
        bytes(state["payload"]),
    )
    with service.session() as session, ExitStack() as auth_stack:
        if state["write_enabled"]:
            state["auth"] = auth_stack.enter_context(authenticated_session(
                service, session, state["auth_level"], state["pass4"] or None
            ))
            if not state["auth"].ok:
                raise RuntimeError(
                    f"requested auth level was not granted: {state['auth'].granted_level}"
                )
        audit = service.write_payload(
            session,
            state["block"],
            state["baseline"],
            bytes(state["payload"]),
            sorted(state["changed"]),
            state["allowlist"],
            dry_run=not state["write_enabled"],
        )
    if audit.written:
        state["baseline"] = bytes(state["payload"])
        state["changed"].clear()
    record = audit.as_dict()
    state["last_audit"] = record
    if record.get("error"):
        state["message"] = f"FEHLER: {record['error']} (a = Audit)"
    elif record.get("written"):
        state["message"] = f"geschrieben, Readback ok={record.get('readback_ok')} (a = Audit)"
    else:
        state["message"] = "Dry-Run ok, nichts geschrieben (a = Audit)"


def _confirm_discard(stdscr, state) -> bool:
    if not state["changed"]:
        return True
    return _confirm(stdscr, f"{len(state['changed'])} vorgemerkte Änderung(en) verwerfen?")


def _switch_block(stdscr, service, state, block: int) -> None:
    if not _confirm_discard(stdscr, state):
        state["message"] = "abgebrochen, Änderungen bleiben vorgemerkt"
        return
    try:
        _load_block(service, state, block)
        state["view"] = "block"
        state["message"] = f"Block {block} geladen"
    except Exception as exc:
        state["message"] = str(exc)


def _goto_block(stdscr, service, state) -> None:
    text = _read_line(stdscr, " Block (0..255) > ")
    if not text:
        state["message"] = "abgebrochen"
        return
    try:
        block = int(text.strip(), 0)
        validate_block(block)
        if block not in service.pack.addressable_blocks():
            raise ValueError(f"Block {block} ist nicht zugeordnet")
    except ValueError as exc:
        state["message"] = f"Blocksprung abgelehnt: {exc}"
        return
    _switch_block(stdscr, service, state, block)
    if state["block"] == block and block not in state["block_ids"]:
        state["block_ids"] = sorted(set(state["block_ids"]) | {block})
    if state["block"] == block:
        state["block_index"] = state["block_ids"].index(block)


def _handle_view_key(stdscr, service, state, key: int) -> None:
    """Handle keys of the read-only line views (status, network, audit, help)."""
    view = state["view"]
    height, _width = stdscr.getmaxyx()
    page = max(1, height - 5)
    if key in (ord("q"), ord("Q"), ord("b"), ord("B"), KEY_ESC, curses.KEY_F10):
        state["view"] = "block"
        state["message"] = ""
    elif key in (curses.KEY_UP, ord("k")):
        state["scroll"] = max(0, state["scroll"] - 1)
    elif key in (curses.KEY_DOWN, ord("j")):
        state["scroll"] += 1
    elif key == curses.KEY_PPAGE:
        state["scroll"] = max(0, state["scroll"] - page)
    elif key == curses.KEY_NPAGE:
        state["scroll"] += page
    elif key == curses.KEY_HOME:
        state["scroll"] = 0
    elif key in (ord("r"), ord("R"), ord("n")) and view in ("status", "network"):
        try:
            if view == "status":
                complete = _load_status(service, state)
            else:
                complete = _load_network(service, state, advance=key == ord("n"))
            state["message"] = "gelesen" if complete else "gelesen, aber unvollständig (siehe Zeilen)"
        except Exception as exc:
            state["message"] = f"Lesefehler: {exc}"


def _run(stdscr, service, state):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)
    state.setdefault("view", "block")
    state.setdefault("scroll", 0)
    if state["view"] == "status":
        try:
            _load_status(service, state)
        except Exception as exc:
            state["view"] = "block"
            state["message"] = f"Lesefehler: {exc}"
    while True:
        _draw(stdscr, service, state)
        key = stdscr.getch()
        if key == curses.KEY_RESIZE or key == -1:
            continue
        if state["view"] != "block":
            _handle_view_key(stdscr, service, state, key)
            continue
        if key in (ord("q"), ord("Q"), curses.KEY_F10, KEY_ESC):
            if _confirm_discard(stdscr, state):
                return 0
            state["message"] = "weiter, Änderungen bleiben vorgemerkt"
            continue
        rows = _visible_fields(state)
        if key in (curses.KEY_UP, ord("k")):
            state["cursor"] = max(0, state["cursor"] - 1)
        elif key in (curses.KEY_DOWN, ord("j")):
            state["cursor"] = min(max(0, len(rows) - 1), state["cursor"] + 1)
        elif key == curses.KEY_PPAGE:
            state["cursor"] = max(0, state["cursor"] - KEY_PAGE_STEP)
        elif key == curses.KEY_NPAGE:
            state["cursor"] = min(max(0, len(rows) - 1), state["cursor"] + KEY_PAGE_STEP)
        elif key == curses.KEY_HOME:
            state["cursor"] = 0
        elif key == curses.KEY_END:
            state["cursor"] = max(0, len(rows) - 1)
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT) and len(state["block_ids"]) > 1:
            delta = -1 if key == curses.KEY_LEFT else 1
            index = (state["block_index"] + delta) % len(state["block_ids"])
            previous = state["block_index"]
            state["block_index"] = index
            _switch_block(stdscr, service, state, state["block_ids"][index])
            if state["block"] != state["block_ids"][index]:
                state["block_index"] = previous
        elif key in (ord("r"), ord("R")):
            _switch_block(stdscr, service, state, state["block"])
        elif key == ord("g"):
            _goto_block(stdscr, service, state)
        elif key == ord("/"):
            text = _read_line(stdscr, " Filter > ", state.get("filter", ""))
            if text is not None:
                state["filter"] = text.strip()
                state["cursor"] = 0
                state["message"] = f"Filter '{state['filter']}'" if state["filter"] else "Filter aus"
        elif key in (ord("i"), ord("I")):
            try:
                complete = _load_status(service, state)
                state["message"] = "Status gelesen" if complete else "Status unvollständig (siehe Zeilen)"
            except Exception as exc:
                state["message"] = f"Lesefehler: {exc}"
        elif key in (ord("n"), ord("N")):
            try:
                complete = _load_network(service, state)
                state["message"] = "Netzschutz gelesen (nur lesen)" if complete else "Netzschutz unvollständig (siehe Zeilen)"
            except Exception as exc:
                state["message"] = f"Lesefehler: {exc}"
        elif key in (ord("a"), ord("A")):
            _show_audit(state)
        elif key in (ord("?"), curses.KEY_F1):
            state["lines"] = list(HELP_LINES)
            state["scroll"] = 0
            state["view"] = "help"
        elif key in (curses.KEY_ENTER, 10, 13):
            _edit(stdscr, service, state)
        elif key in (curses.KEY_F2, 266, ord("s"), ord("S")):
            try:
                if state["write_enabled"] and state["changed"]:
                    keys = ", ".join(sorted(state["changed"]))
                    if not _confirm(stdscr, f"LIVE in Block {state['block']} schreiben: {keys}?"):
                        state["message"] = "Schreiben abgebrochen"
                        continue
                _save(service, state)
            except Exception as exc:
                state["message"] = f"save error: {exc}"


def run_tui(service, args) -> int:
    validate_block(args.block)
    if args.write_enabled:
        args.auth_level = validate_auth_level(
            args.auth_level, "--auth-level für Live-Schreiben"
        )
    elif args.auth_level != -1:
        args.auth_level = validate_auth_level(args.auth_level, "--auth-level")
    allowlist = WriteAllowlist(args.allowlist)
    block_ids = [args.block]
    if args.all_blocks:
        block_ids = sorted(set([args.block, 20, 22] + [b for b in service.pack.blocks() if 0 <= b <= 254]))
    state = {
        "block": args.block,
        "block_ids": block_ids,
        "block_index": block_ids.index(args.block),
        "payload": bytearray(),
        "baseline": b"",
        "fields": [],
        "field_keys": set(),
        "changed": set(),
        "cursor": 0,
        "allowlist": allowlist,
        "write_enabled": bool(args.write_enabled and not getattr(args, "dry_run", False)),
        "show_reserved": bool(args.show_reserved),
        "message": "starting",
        "auth": None,
        "auth_level": int(args.auth_level),
        "pass4": str(args.pass4 or ""),
        "view": "status" if getattr(args, "start_view", "block") == "status" else "block",
        "scroll": 0,
        "lines": [],
        "filter": "",
        "last_audit": None,
    }
    if args.auth_level >= 0:
        with service.session() as session:
            with authenticated_session(service, session, args.auth_level, args.pass4 or None) as auth:
                state["auth"] = auth
            if args.write_enabled and not state["auth"].ok:
                raise RuntimeError(f"requested auth level was not granted: {state['auth'].granted_level}")
    _load_block(service, state, args.block)
    return curses.wrapper(_run, service, state)

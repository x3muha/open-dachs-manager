"""Hardware-free tests for the curses TUI using a fake screen."""

import curses
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from open_dachs_manager import cli, tui
from open_dachs_manager.mapping import PackRepository
from open_dachs_manager.transport import TransportError

PACK = PackRepository()
ENTER, ESC = 10, 27


def keys(*parts):
    """Build a key list from ints and plain strings (one key per character)."""
    result = []
    for part in parts:
        result.extend(ord(c) for c in part) if isinstance(part, str) else result.append(part)
    return result


class FakeScreen:
    def __init__(self, key_list, height=30, width=120):
        self.keys = list(key_list)
        self.height, self.width = height, width
        self.lines = {}
        self.frames = []

    def getmaxyx(self):
        return self.height, self.width

    def keypad(self, _flag):
        pass

    def erase(self):
        self.lines = {}

    def move(self, _row, _col):
        pass

    def clrtoeol(self):
        pass

    def refresh(self):
        self.frames.append(dict(self.lines))

    def addnstr(self, row, col, text, count, _attr=0):
        if not 0 <= row < self.height or col >= self.width:
            raise curses.error("out of range")
        self.lines[row] = text[:count]

    def getch(self):
        if not self.keys:
            raise AssertionError("fake screen ran out of keys (TUI did not quit)")
        return self.keys.pop(0)

    def text(self):
        """All text of every frame drawn so far."""
        return "\n".join(line for frame in self.frames for line in frame.values())


class TuiService:
    def __init__(self):
        self.pack = PACK
        self.timeout = 0.9
        self.reads = []
        self.writes = []
        self.auth_calls = []
        self.fail_reads = False
        self.sessions = 0

    @contextmanager
    def session(self):
        self.sessions += 1
        yield SimpleNamespace(next_packet=lambda: 1, request=self._ram_request)

    @staticmethod
    def _ram_request(payload, _packet, timeout=0.9, cpu=0):
        payload = bytes(payload)
        if payload == bytes([0x02, 0x0F, 0x0E, 0x04]):
            body = (3600).to_bytes(4, "little")
        else:
            body = b"\xff"
        data = bytes([0x82]) + payload[1:] + body
        return SimpleNamespace(
            ack=SimpleNamespace(positive=True), data=SimpleNamespace(payload=data), elapsed_ms=1.0
        )

    def read_block(self, _session, block, cpu=0):
        self.reads.append((cpu, block))
        if self.fail_reads:
            raise TransportError("link down")
        size = {16: 18, 20: 59, 21: 56}[block] if cpu else 100
        payload = bytes(size)
        response = SimpleNamespace(data=SimpleNamespace(payload=payload), elapsed_ms=1.0)
        return SimpleNamespace(block=block, cpu=cpu, ok=True, status=0, payload=payload, response=response)

    def decoded_block(self, session, block, cpu=0):
        result = self.read_block(session, block, cpu)
        return result, self.pack.display_fields(block, result.payload)

    def authenticate(self, _session, level, _pass4=None):
        self.auth_calls.append(level)
        return SimpleNamespace(
            requested_level=level, granted_level=level, ok=True,
            as_dict=lambda _reveal=False: {"ok": True},
        )

    def deauthenticate(self, _session, _pass4):
        self.auth_calls.append("deauth")

    def write_payload(self, _session, block, before, after, keys_, _allowlist, dry_run=False):
        self.writes.append({"block": block, "keys": list(keys_), "dry_run": dry_run})
        return SimpleNamespace(
            written=not dry_run,
            as_dict=lambda: {
                "block": block, "dry_run": dry_run, "written": not dry_run,
                "readback_ok": True, "error": None, "changed_keys": list(keys_),
            },
        )


def run_tui_session(key_list, argv=(), service=None, height=30, width=120):
    service = service or TuiService()
    screen = FakeScreen(key_list, height, width)
    args = cli.build_parser().parse_args(["tui", *argv])
    with patch("open_dachs_manager.tui.curses.wrapper", side_effect=lambda fn, *a: fn(screen, *a)):
        rc = tui.run_tui(service, args)
    return rc, screen, service


class RenderTests(unittest.TestCase):
    def test_normal_terminal_renders_title_mode_and_fields(self):
        rc, screen, _service = run_tui_session(keys("q"), ["--block", "20"])
        self.assertEqual(rc, 0)
        self.assertIn("OPEN DACHS", screen.text())
        self.assertIn("DRY-RUN", screen.text())
        self.assertIn("raw=100B", screen.text())

    def test_write_mode_is_shown_in_title(self):
        _rc, screen, _service = run_tui_session(
            keys("q"), ["--block", "20", "--write-enabled", "--auth-level", "3"]
        )
        self.assertIn("WRITE", screen.text())

    def test_small_terminal_shows_notice_and_still_quits(self):
        rc, screen, _service = run_tui_session(keys("q"), height=5, width=30)
        self.assertEqual(rc, 0)
        self.assertIn("Terminal zu klein", screen.text())

    def test_degenerate_sizes_never_raise(self):
        for height, width in ((1, 1), (2, 10), (7, 39), (8, 40), (200, 300)):
            rc, _screen, _service = run_tui_session(
                keys("i", "q", "n", "q", "?", "q", "q"), ["--block", "50"], height=height, width=width
            )
            self.assertEqual(rc, 0, (height, width))

    def test_block_18_history_view_renders(self):
        rc, screen, _service = run_tui_session(keys("q"), ["--block", "18"])
        self.assertEqual(rc, 0)
        self.assertIn("Meldungsliste", screen.text())


class NavigationTests(unittest.TestCase):
    def test_cursor_keys_and_paging_stay_in_range(self):
        service = TuiService()
        screen = FakeScreen(keys(
            curses.KEY_DOWN, "j", curses.KEY_NPAGE, curses.KEY_END, curses.KEY_DOWN,
            curses.KEY_HOME, curses.KEY_UP, curses.KEY_PPAGE, "k", "q",
        ))
        state = self._state(service, 50)
        self.assertEqual(tui._run(screen, service, state), 0)
        self.assertEqual(state["cursor"], 0)

    def test_end_then_down_is_clamped(self):
        service = TuiService()
        state = self._state(service, 50)
        screen = FakeScreen(keys(curses.KEY_END, curses.KEY_DOWN, "q"))
        tui._run(screen, service, state)
        self.assertEqual(state["cursor"], len(state["fields"]) - 1)

    def test_left_right_switch_blocks_with_wraparound(self):
        service = TuiService()
        rc, _screen, _service = run_tui_session(
            keys(curses.KEY_RIGHT, curses.KEY_LEFT, curses.KEY_LEFT, "q"),
            ["--block", "20", "--all-blocks"], service,
        )
        self.assertEqual(rc, 0)
        blocks = [block for cpu, block in service.reads if cpu == 0]
        self.assertEqual(blocks[0], 20)
        self.assertEqual(len(blocks), 4)
        self.assertNotEqual(blocks[1], blocks[0])
        self.assertEqual(blocks[2], 20)

    def test_arrows_do_nothing_without_all_blocks(self):
        service = TuiService()
        run_tui_session(keys(curses.KEY_RIGHT, "q"), ["--block", "20"], service)
        self.assertEqual(service.reads, [(0, 20)])

    @staticmethod
    def _state(service, block):
        state = {}
        args = cli.build_parser().parse_args(["tui", "--block", str(block)])
        with patch("open_dachs_manager.tui.curses.wrapper", side_effect=lambda fn, _s, st: state.update(st) or 0):
            tui.run_tui(service, args)
        return state


class GotoAndFilterTests(unittest.TestCase):
    def test_goto_loads_mapped_block_and_extends_cycle(self):
        service = TuiService()
        rc, screen, _ = run_tui_session(keys("g", "22", ENTER, "q"), ["--block", "20"], service)
        self.assertEqual(rc, 0)
        self.assertIn((0, 22), service.reads)
        self.assertIn("Block 22", screen.text())

    def test_goto_rejects_out_of_range_and_garbage_without_reading(self):
        for text in ("256", "-1", "99999", "abc", "0x100"):
            service = TuiService()
            _rc, screen, _ = run_tui_session(keys("g", text, ENTER, "q"), ["--block", "20"], service)
            self.assertEqual(service.reads, [(0, 20)], text)
            self.assertIn("Blocksprung abgelehnt", screen.text())

    def test_goto_accepts_hex_and_esc_cancels(self):
        service = TuiService()
        run_tui_session(keys("g", "0x16", ENTER, "q"), ["--block", "20"], service)
        self.assertIn((0, 22), service.reads)
        service = TuiService()
        _rc, screen, _ = run_tui_session(keys("g", "22", ESC, "q"), ["--block", "20"], service)
        self.assertEqual(service.reads, [(0, 20)])
        self.assertIn("abgebrochen", screen.text())

    def test_filter_limits_rows_and_clears(self):
        service = TuiService()
        state = NavigationTests._state(service, 22)
        screen = FakeScreen(keys("/", "freigabe", ENTER, "q"))
        tui._run(screen, service, state)
        visible = tui._visible_fields(state)
        self.assertTrue(visible)
        self.assertTrue(all("freigabe" in f.key.casefold() or "freigabe" in f.label.casefold() for f in visible))
        self.assertLess(len(visible), len(state["fields"]))
        screen = FakeScreen(keys("/", curses.KEY_BACKSPACE, ENTER, "q"))
        state["filter"] = "x"
        tui._run(screen, service, state)
        self.assertEqual(len(tui._visible_fields(state)), len(state["fields"]))


class EditAndWriteTests(unittest.TestCase):
    EDIT = ("/", "usAufstellhoehe", ENTER, ENTER, "100", ENTER)

    def edit_keys(self, *tail):
        return keys(*self.EDIT, *tail)

    def test_dry_run_save_never_authenticates_or_writes(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(self.edit_keys("s", "q", "j"), ["--block", "50"], service)
        self.assertEqual(service.auth_calls, [])
        self.assertEqual([w["dry_run"] for w in service.writes], [True])
        self.assertIn("Dry-Run ok", screen.text())

    def test_live_write_requires_confirmation(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(
            self.edit_keys(curses.KEY_F2, "n", "q", "j"),
            ["--block", "50", "--write-enabled", "--auth-level", "4"], service,
        )
        self.assertEqual(service.writes, [])
        self.assertNotIn(4, service.auth_calls[1:])
        self.assertIn("Schreiben abgebrochen", screen.text())

    def test_live_write_after_confirmation_authenticates_and_writes_once(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(
            self.edit_keys(curses.KEY_F2, "j", "q"),
            ["--block", "50", "--write-enabled", "--auth-level", "4"], service,
        )
        self.assertEqual([w["dry_run"] for w in service.writes], [False])
        self.assertIn(4, service.auth_calls)
        self.assertIn("geschrieben", screen.text())

    def test_write_flag_with_dry_run_option_stays_dry(self):
        service = TuiService()
        run_tui_session(
            self.edit_keys("s", "q", "j"),
            ["--block", "50", "--write-enabled", "--auth-level", "4", "--dry-run"], service,
        )
        self.assertEqual([w["dry_run"] for w in service.writes], [True])

    def test_quit_with_staged_changes_asks_and_can_continue(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(self.edit_keys("q", "n", "q", "j"), ["--block", "50"], service)
        self.assertIn("vorgemerkte Änderung", screen.text())
        self.assertIn("Änderungen bleiben vorgemerkt", screen.text())

    def test_reload_and_block_switch_ask_before_discarding(self):
        service = TuiService()
        run_tui_session(self.edit_keys("r", "n", "q", "j"), ["--block", "50"], service)
        self.assertEqual(service.reads, [(0, 50)])
        service = TuiService()
        run_tui_session(self.edit_keys("r", "j", "q"), ["--block", "50"], service)
        self.assertEqual(service.reads, [(0, 50), (0, 50)])

    def test_edit_cancel_with_esc_and_invalid_value(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(
            keys("/", "usAufstellhoehe", ENTER, ENTER, "12", ESC, "q"), ["--block", "50"], service
        )
        self.assertIn("edit cancelled", screen.text())
        _rc, screen, _ = run_tui_session(
            keys("/", "usAufstellhoehe", ENTER, ENTER, "kaputt", ENTER, "q"), ["--block", "50"], TuiService()
        )
        self.assertIn("edit error", screen.text())

    def test_save_without_changes_and_enter_without_rows(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(keys("s", "/", "zzzznichts", ENTER, ENTER, "q"), ["--block", "50"], service)
        self.assertIn("nothing changed", screen.text())
        self.assertIn("kein Feld ausgewählt", screen.text())
        self.assertEqual(service.writes, [])

    def test_write_failure_is_reported_and_keeps_changes(self):
        service = TuiService()

        def fail(*_args, **_kwargs):
            raise RuntimeError("write refused")

        service.write_payload = fail
        _rc, screen, _ = run_tui_session(self.edit_keys("s", "q", "j"), ["--block", "50"], service)
        self.assertIn("save error: write refused", screen.text())

    def test_audit_view_shows_last_audit(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(self.edit_keys("s", "a", "q", "q", "j"), ["--block", "50"], service)
        self.assertIn('"dry_run": true', screen.text())

    def test_audit_view_without_audit(self):
        _rc, screen, _ = run_tui_session(keys("a", "q", "q"), ["--block", "50"])
        self.assertIn("Noch kein Schreib-Audit", screen.text())


class ReadOnlyViewTests(unittest.TestCase):
    def test_status_view_shows_snapshot_and_returns_with_q(self):
        service = TuiService()
        rc, screen, _ = run_tui_session(keys("i", "q", "q"), ["--block", "50"], service)
        self.assertEqual(rc, 0)
        text = screen.text()
        self.assertIn("Servicecode", text)
        self.assertIn("Laufzeitzähler", text)
        self.assertIn("1:00:00", text)
        self.assertIn("schreibgeschützt", text)
        self.assertIn((0, 22), service.reads)
        self.assertIn((0, 24), service.reads)

    def test_status_view_rereads_on_r_and_ignores_write_keys(self):
        service = TuiService()
        run_tui_session(
            keys("i", "r", ENTER, "s", curses.KEY_F2, "g", "q", "q"),
            ["--block", "50", "--write-enabled", "--auth-level", "4"], service,
        )
        self.assertEqual(service.writes, [])
        self.assertEqual([r for r in service.reads if r[1] == 22], [(0, 22), (0, 22)])
        self.assertEqual(service.auth_calls.count(4), 1)  # only the start-up auth

    def test_start_view_status_opens_status_first(self):
        service = TuiService()
        rc, screen, _ = run_tui_session(keys("q", "q"), ["--block", "50", "--start-view", "status"], service)
        self.assertEqual(rc, 0)
        self.assertIn("Stand:", screen.text())

    def test_network_view_cycles_all_six_targets_read_only(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(keys("n", "n", "n", "n", "n", "n", "q", "q"), ["--block", "50"], service)
        network_reads = [r for r in service.reads if r[0]]
        self.assertEqual(network_reads, [(1, 16), (1, 20), (1, 21), (2, 16), (2, 20), (2, 21)])
        self.assertIn("Ziel 1/6", screen.text())
        self.assertEqual(service.writes, [])

    def test_network_r_rereads_same_target(self):
        service = TuiService()
        run_tui_session(keys("n", "r", "q", "q"), ["--block", "50"], service)
        self.assertEqual([r for r in service.reads if r[0]], [(1, 16), (1, 16)])

    def test_read_failures_become_messages_not_crashes(self):
        service = TuiService()
        screen = FakeScreen(keys("i", "q", "n", "q", "r", "q"))
        state = NavigationTests._state(service, 50)
        service.fail_reads = True
        self.assertEqual(tui._run(screen, service, state), 0)
        text = screen.text()
        self.assertIn("Status unvollständig", text)
        self.assertIn("Netzschutz unvollständig", text)
        self.assertIn("nicht verfügbar: link down", text)
        self.assertIn("link down", state["message"])  # block reload failure

    def test_help_view_lists_keys_and_scrolls(self):
        _rc, screen, _ = run_tui_session(
            keys("?", curses.KEY_DOWN, curses.KEY_NPAGE, curses.KEY_PPAGE, curses.KEY_UP, curses.KEY_HOME, "q", "q"),
            ["--block", "50"],
        )
        self.assertIn("Tasten (Blockansicht)", screen.text())
        self.assertIn("F2 oder s", screen.text())

    def test_resize_and_timeout_keys_are_ignored(self):
        rc, _screen, _ = run_tui_session(keys(curses.KEY_RESIZE, -1, "q"), ["--block", "50"])
        self.assertEqual(rc, 0)


class RunTuiGuardTests(unittest.TestCase):
    def parse(self, *argv):
        return cli.build_parser().parse_args(["tui", *argv])

    def test_block_above_255_rejected_before_any_session(self):
        service = TuiService()
        with self.assertRaises(ValueError):
            tui.run_tui(service, self.parse("--block", "256"))
        self.assertEqual(service.sessions, 0)

    def test_write_enabled_requires_valid_auth_level(self):
        for argv in (["--write-enabled"], ["--write-enabled", "--auth-level", "0"],
                     ["--write-enabled", "--auth-level", "6"]):
            service = TuiService()
            with self.assertRaises(ValueError):
                tui.run_tui(service, self.parse(*argv))
            self.assertEqual(service.sessions, 0)

    def test_failed_start_auth_blocks_write_mode(self):
        service = TuiService()
        service.authenticate = lambda *_a, **_k: SimpleNamespace(
            requested_level=4, granted_level=1, ok=False, as_dict=lambda _r=False: {}
        )
        with self.assertRaisesRegex(PermissionError, "not granted"):
            tui.run_tui(service, self.parse("--write-enabled", "--auth-level", "4"))

    def test_pass4_is_never_rendered(self):
        service = TuiService()
        _rc, screen, _ = run_tui_session(
            keys("i", "q", "a", "q", "?", "q", "q"),
            ["--block", "50", "--auth-level", "3", "--pass4", "98765"], service,
        )
        self.assertNotIn("98765", screen.text())

    def test_allowlist_file_scope_is_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "allow.json"
            path.write_text('{"mode": "allowlist", "keys": ["Hka_Ew.usAufstellhoehe"]}')
            _rc, screen, _ = run_tui_session(keys("q"), ["--block", "50", "--allowlist", str(path)])
            self.assertIn("write-scope=1", screen.text())


if __name__ == "__main__":
    unittest.main()

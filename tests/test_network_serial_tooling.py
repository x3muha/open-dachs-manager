"""Tooling for the experimental network serial: update helper, installer, web audit.

Everything offline: the helper is imported as a module, the installer's own
validation block is extracted and executed in a throw-away bash, nothing is
installed and no host is touched.
"""
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from open_dachs_manager import updater
from open_dachs_manager.serial_port import SerialPortError, parse_serial_port
from open_dachs_manager.transport import ConnectionLostDuringOperation
from open_dachs_manager.web import DACHS_CONTROL_WRITE_PREFIX, attach_connection_recovery
import test_dachs_control as dachs_control_tests  # module import: keeps its TestCases out of this file

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("odm_update_helper_net", ROOT / "scripts/open-dachs-update-helper.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
INSTALL = (ROOT / "install.sh").read_text(encoding="utf-8")

ACCEPTED = [
    "/dev/ttyUSB0", "/dev/ttyACM3", "/dev/ttyS1", "/dev/serial/by-id/usb-FTDI_USB__-__Serial-if00-port0",
    "socket://192.0.2.10:2323", "socket://10.1.2.3:1", "socket://172.16.0.9:65535", "socket://127.0.0.1:9",
    "socket://169.254.3.4:80", "socket://[2001:db8::1]:9000", "socket://[::1]:7", "socket://[fe80::1]:80",
    "socket://[fd00::5]:80", "socket://bridge-1.example.test:2323", "socket://localhost:2323",
]
REJECTED = [
    "relative", "/dev/../tmp/owned", "/tmp/ttyUSB3", "/dev/serial/by-id/a/b", "loop://", "spy:///dev/ttyUSB0",
    "alt://socket://192.0.2.1:5", "file:///dev/ttyUSB0", "hwgrep://0403", "cp2110://x", "rfc2217://192.0.2.1:2217",
    "socket://", "socket://192.0.2.1", "socket://192.0.2.1:0", "socket://192.0.2.1:65536", "socket://192.0.2.1:023",
    "socket://192.0.2.1:2323?logging=debug", "socket://192.0.2.1:2323/x", "socket://user@192.0.2.1:2323",
    "socket://192.0.2.1:2323 ", "socket://192.0.2.1:2323\n", "socket://::1:99", "socket://[fe80::1%eth0]:80",
    "socket://127.1:23", "socket://010.1.1.1:23", "socket://Bridge.Test:23", "socket://bridge.test.:23",
    "socket://0.0.0.0:23", "socket://224.0.0.1:23", "socket://[::ffff:8.8.8.8]:80", "socket://8.8.8.8:23",
    "socket://[2606:4700::1111]:23", "SOCKET://192.0.2.1:5",
]


def python_accepts_canonical(value, allow_routable=False):
    try:
        spec_ = parse_serial_port(value, allow_routable=allow_routable)
    except SerialPortError:
        return False
    return spec_.value == value


def helper_accepts(value, allow_routable=False):
    try:
        helper.serial_port_kind(value, allow_routable)
    except helper.Failure:
        return False
    return True


class UpdateHelperTests(unittest.TestCase):
    def test_helper_version_is_raised_consistently(self):
        self.assertEqual(helper.HELPER_VERSION, (1, 2, 0))
        self.assertEqual(updater.HELPER_VERSION, "1.2.0")

    def test_regex_and_python_rule_agree_on_every_value(self):
        # Device paths intentionally stay stricter in the helper (unchanged whitelist);
        # the URL form must agree exactly with the product rule on canonical text.
        for value in (item for item in ACCEPTED + REJECTED if "://" in item):
            with self.subTest(value=value):
                self.assertEqual(helper_accepts(value), python_accepts_canonical(value))
        for value in ACCEPTED:
            self.assertTrue(helper_accepts(value), value)
        for value in REJECTED:
            self.assertFalse(helper_accepts(value), value)
        routable = "socket://93.184.216.34:23"
        self.assertFalse(helper_accepts(routable))
        self.assertTrue(helper_accepts(routable, True))
        self.assertEqual(helper_accepts(routable, True), python_accepts_canonical(routable, True))

    def test_configured_runtime_accepts_validated_url_and_keeps_device_rules(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "env"
            with mock.patch.object(helper, "CONFIG", config):
                config.write_text("OPEN_DACHS_SERIAL_PORT=socket://192.0.2.10:2323\nOPEN_DACHS_WEB_PORT=8085\n")
                self.assertEqual(helper.configured_runtime(), ("8085", "", "socket://192.0.2.10:2323"))
                config.write_text("OPEN_DACHS_SERIAL_PORT=/dev/serial/by-id/reader\n")
                self.assertEqual(helper.configured_runtime()[2], "/dev/serial/by-id/reader")
                for bad in ("loop://", "socket://192.0.2.10:2323?x=1", "socket://8.8.8.8:23", "socket://user@192.0.2.10:2",
                            "rfc2217://192.0.2.10:2217", "/dev/../tmp/owned"):
                    config.write_text(f"OPEN_DACHS_SERIAL_PORT={bad}\n")
                    with self.subTest(bad=bad), self.assertRaisesRegex(helper.Failure, "serial-config-invalid"):
                        helper.configured_runtime()
                config.write_text("OPEN_DACHS_SERIAL_PORT=socket://93.184.216.34:23\n")
                with self.assertRaisesRegex(helper.Failure, "serial-config-invalid"):
                    helper.configured_runtime()
                config.write_text("OPEN_DACHS_SERIAL_PORT=socket://93.184.216.34:23\n"
                                  "OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST=1\n")
                self.assertEqual(helper.configured_runtime()[2], "socket://93.184.216.34:23")

    def test_url_skips_device_owner_check_device_keeps_it_exactly(self):
        with mock.patch.object(helper.subprocess, "run") as run, mock.patch.object(helper.os.path, "exists") as exists:
            helper.verify_serial_owner("socket://192.0.2.10:2323")
            run.assert_not_called()
            exists.assert_not_called()
        with mock.patch.object(helper.os.path, "exists", return_value=False):
            with self.assertRaisesRegex(helper.Failure, "serial-device-missing"):
                helper.verify_serial_owner("/dev/serial/by-id/reader")
        with mock.patch.object(helper, "serial_port_kind", wraps=helper.serial_port_kind):
            with self.assertRaisesRegex(helper.Failure, "serial-config-invalid"):
                helper.verify_serial_owner("/tmp/not-a-serial-path")

    def test_release_metadata_is_untouched_by_this_change(self):
        metadata = json.loads((ROOT / "release-metadata.json").read_text())
        self.assertEqual(max(metadata["releases"]), "1.9.0")
        self.assertEqual(metadata["releases"]["1.9.0"]["min_helper_version"], "1.1.0")


class InstallerTests(unittest.TestCase):
    @staticmethod
    def block():
        match = re.search(r'(?ms)^if \[\[ "\$ODM_SERIAL_PORT" == \*"://"\* \]\]; then\n.*?^fi\n', INSTALL)
        assert match, "installer URL validation block not found"
        return match.group(0)

    def run_block(self, value, env=None):
        script = (
            'set -euo pipefail\n'
            'die() { printf "FEHLER: %s\\n" "$*" >&2; exit 1; }\n'
            f'ODM_PROJECT_DIR={ROOT}\nODM_SERIAL_PORT="$1"\nODM_SERIAL_IS_URL=0\n'
            + self.block() + 'printf "%s|%s\\n" "$ODM_SERIAL_PORT" "$ODM_SERIAL_IS_URL"\n'
        )
        environment = {"PATH": os.environ["PATH"], **(env or {})}
        return subprocess.run(["bash", "-c", script, "bash", value], capture_output=True, text=True,
                              env=environment, timeout=30)

    def test_installer_block_matches_the_python_rule(self):
        for value in [item for item in ACCEPTED if item.startswith("socket://")] + ["SOCKET://192.0.2.10:2323"]:
            with self.subTest(value=value):
                result = self.run_block(value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f"{parse_serial_port(value).value}|1")
        for value in [item for item in REJECTED if "://" in item]:
            with self.subTest(value=value):
                result = self.run_block(value)
                if value in ("SOCKET://192.0.2.1:5", "socket://Bridge.Test:23"):
                    # canonicalised to lower case by the shared rule, then accepted
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout.strip(), f"{parse_serial_port(value).value}|1")
                    continue
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("FEHLER", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        result = self.run_block("socket://93.184.216.34:23")
        self.assertEqual(result.returncode, 1)
        result = self.run_block("socket://93.184.216.34:23", {"OPEN_DACHS_SERIAL_ALLOW_ROUTABLE_HOST": "1"})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.run_block("/dev/ttyUSB0").stdout.strip(), "/dev/ttyUSB0|0")

    def test_url_skips_device_autodetect_groups_and_owner_checks_and_env_is_written(self):
        self.assertIn('ODM_SERIAL_PORT="${ODM_SERIAL_PORT:-}"', INSTALL)
        self.assertIn('if ((ODM_SERIAL_IS_URL == 0)) && [[ -z "$ODM_SERIAL_PORT" && -d /dev/serial/by-id ]]', INSTALL)
        self.assertIn("if ((ODM_NO_START == 0 && ODM_SERIAL_IS_URL == 0)) && [[ ! -e", INSTALL)
        self.assertIn('if ((ODM_SERIAL_IS_URL == 0)) && getent group "$device_group"', INSTALL)
        self.assertIn('if ((ODM_SERIAL_IS_URL == 0)) && [[ -e "$ODM_SERIAL_PORT" ]]; then\n  ODM_DEVICE_GROUP', INSTALL)
        self.assertIn('((ODM_SERIAL_IS_URL == 0)) && command -v fuser', INSTALL)
        self.assertIn("printf 'OPEN_DACHS_SERIAL_PORT=%s\\n' \"$ODM_SERIAL_PORT\"", INSTALL)
        self.assertIn("Experimentell auch socket://HOST:PORT", INSTALL)
        self.assertLess(INSTALL.index('== *"://"* ]]; then'), INSTALL.index("ODM_DEVICE_GROUP="))

    def test_scripts_are_syntactically_valid_bash(self):
        for name in ("install.sh", "uninstall.sh"):
            result = subprocess.run(["bash", "-n", str(ROOT / name)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


class WebAuditRecoveryTests(unittest.TestCase):
    def test_hook_adds_a_small_recovery_object_and_keeps_existing_fields(self):
        error = ConnectionLostDuringOperation("x", {
            "outcome": "unknown", "reconnected": True, "resumed": True, "privilege_cleanup": "confirmed",
            "action_repeated": False, "message": "ignored", "host": "192.0.2.1",
            "state_snapshot": {"complete": True, "release_byte": 64, "note": "text", "runtime_counter_seconds": 5}})
        audit = {"uncertain": True, "write_attempted": True, "readback_ok": None, "deauthenticated": None}
        before = dict(audit)
        attach_connection_recovery(audit, None, RuntimeError("other"), error)
        self.assertEqual({k: audit[k] for k in before}, before)
        self.assertEqual(audit["recovery"], {
            "outcome": "unknown", "reconnected": True, "resumed": True, "privilege_cleanup": "confirmed",
            "action_repeated": False,
            "state_snapshot": {"complete": True, "release_byte": 64, "runtime_counter_seconds": 5}})
        self.assertNotIn("192.0.2.1", json.dumps(audit))
        untouched = {"a": 1}
        attach_connection_recovery(untouched, RuntimeError("plain"))
        self.assertEqual(untouched, {"a": 1})


class LostSession(dachs_control_tests.ControlSession):
    def request(self, payload, packet=None, **kwargs):
        if bytes(payload).startswith(DACHS_CONTROL_WRITE_PREFIX) and len(payload) == 5:
            self.controller.write_count += 1
            raise ConnectionLostDuringOperation("lost", {
                "outcome": "unknown", "reconnected": True, "resumed": True, "privilege_cleanup": "confirmed",
                "action_repeated": False, "state_snapshot": {"complete": True, "release_byte": 191}})
        return super().request(payload, packet, **kwargs)


class LostController(dachs_control_tests.ControlController):
    @contextmanager
    def session(self):
        self.sessions += 1
        yield LostSession(self)


class DachsControlRecoveryAuditTests(unittest.TestCase):
    setUp = dachs_control_tests.DachsControlTests.setUp
    tearDown = dachs_control_tests.DachsControlTests.tearDown
    preview = dachs_control_tests.DachsControlTests.preview
    apply = dachs_control_tests.DachsControlTests.apply

    def test_connection_loss_during_control_write_is_audited_with_recovery_and_never_retried(self):
        self.controller = LostController()
        self.app.service = self.controller
        result = self.apply("on")
        self.assertFalse(result["ok"])
        self.assertTrue(result["uncertain"])
        self.assertTrue(result["write_attempted"])
        self.assertEqual(self.controller.write_count, 1)
        self.assertEqual(result["recovery"]["outcome"], "unknown")
        self.assertFalse(result["recovery"]["action_repeated"])
        self.assertEqual(result["recovery"]["state_snapshot"], {"complete": True, "release_byte": 191})
        stored = self.app.store.audits(1)[0]["audit"]
        self.assertEqual(stored["recovery"], result["recovery"])
        for key in ("uncertain", "write_attempted", "readback_ok", "deauthenticated"):
            self.assertIn(key, stored)


if __name__ == "__main__":
    unittest.main()

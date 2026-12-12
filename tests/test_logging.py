import logging
import tempfile
import unittest
from datetime import datetime, timezone

from open_dachs_manager import web
from open_dachs_manager.web import DachsWebApp, MOTOR_STATUS_BLOCK, MOTOR_STATUS_KEY, note_live_poll


class LoggingTests(unittest.TestCase):
    def test_live_poll_gap_is_reported_only_for_long_gaps(self):
        web._live_poll_last.clear()
        self.assertIsNone(note_live_poll("a", 100.0))
        self.assertIsNone(note_live_poll("a", 110.0))
        self.assertAlmostEqual(note_live_poll("a", 230.0), 120.0)
        self.assertIsNone(note_live_poll("b", 231.0))

    def test_serial_health_transitions_are_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            app.serial_enabled = True
            app._started_mono -= 3600  # past the startup quiet window
            with self.assertLogs("open_dachs.web", level="INFO") as caught:
                app.serial_health()
                app.live_values[(MOTOR_STATUS_BLOCK, MOTOR_STATUS_KEY)] = {
                    "recorded_at": datetime.now(timezone.utc).isoformat()
                }
                app.serial_health()
                app.serial_health()
            text = "\n".join(caught.output)
            self.assertIn("None -> stale", text)
            self.assertIn("stale -> healthy", text)
            self.assertEqual(text.count("->"), 2)

    def test_serial_health_transitions_in_startup_window_are_debug_only(self):
        with tempfile.TemporaryDirectory() as directory:
            app = DachsWebApp(data_dir=directory, interval=60)
            app.serial_enabled = True
            with self.assertLogs("open_dachs.web", level="DEBUG") as caught:
                app.serial_health()  # None -> stale right after start
            self.assertEqual([r.levelno for r in caught.records], [logging.DEBUG])
            self.assertIn("None -> stale", caught.output[0])
            # Past the window the same kind of transition is a WARNING again.
            app._started_mono -= web.SERIAL_HEALTH_STARTUP_QUIET_SECONDS + 1
            app.live_values[(MOTOR_STATUS_BLOCK, MOTOR_STATUS_KEY)] = {
                "recorded_at": datetime.now(timezone.utc).isoformat()
            }
            with self.assertLogs("open_dachs.web", level="DEBUG") as caught:
                app.serial_health()
                app.serial_enabled = False
                app.serial_health()
            self.assertEqual([r.levelno for r in caught.records], [logging.INFO, logging.WARNING])

    def test_default_is_silent(self):
        self.assertFalse(web.LOG.isEnabledFor(logging.INFO))


if __name__ == "__main__":
    unittest.main()

"""Local-only regression coverage for the December serial incident."""
from datetime import timedelta
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_controller_automation import RuntimeAutoResetTests
from test_hardening_transport import Wire
from open_dachs_manager.serial_worker import SerialWorkerServer, SerialWorkerSession
from open_dachs_manager.transport import SerialSession, TransportError
from open_dachs_manager.web import MOTOR_STATUS_KEY


class CachedGateTests(RuntimeAutoResetTests):
    def test_stopped_stale_unknown_cache_never_opens_serial(self):
        self.enable()
        for raw, age in ((16, 0), (31, 31), (31, 10.001), (None, 0), (True, 0), (31, -1)):
            with self.subTest(raw=raw, age=age):
                self.app.live_values[(24, MOTOR_STATUS_KEY)].update(
                    raw=raw, recorded_at=(self.clock.now - timedelta(seconds=age)).isoformat())
                self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'blocked')
                self.assertEqual(self.controller.sessions, 0)
                self.assertEqual(self.app.store.audits(), [])
                self.assertFalse(self.app.runtime_auto_state.get('last_write_at'))
        self.set_counter(20005)
        self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'confirmed')

    def test_stopped_motor_cache_means_no_lease_no_auth_no_write(self):
        self.enable()
        for raw in (0, 16, 25, 29):
            with self.subTest(raw=raw):
                self.app.live_values[(24, MOTOR_STATUS_KEY)].update(
                    raw=raw, recorded_at=self.clock.now.isoformat())
                live = self.app._runtime_auto_reset_tick()
                self.assertEqual(live['phase'], 'blocked')
                self.assertEqual(live['reason'], f'Motor läuft nicht (Status {raw})')
        self.assertEqual(self.controller.sessions, 0)
        self.assertEqual(self.controller.auth_calls, [])
        self.assertEqual(self.controller.writes, [])
        self.assertEqual(self.app.store.audits(), [])
        self.assertFalse(self.app.runtime_auto_state.get('last_write_at'))

    def test_running_motor_cache_is_unchanged_and_still_writes_once(self):
        self.enable()
        self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'confirmed')
        self.assertEqual(len(self.controller.auth_calls), 1)
        self.assertEqual(self.controller.counter, 10800)

    def test_motor_stopped_inside_lease_backs_off_at_least_300_seconds(self):
        self.enable()
        self.controller.motor_status = [25]  # cache says running, lease sees stopped
        live = self.app._runtime_auto_reset_tick()
        self.assertEqual(live['phase'], 'blocked')
        self.assertIn('läuft nicht', live['reason'])
        self.assertGreaterEqual(self.app._runtime_auto_backoff_until - time.monotonic(), 299.0)
        self.assertEqual(self.controller.auth_calls, [])
        self.assertEqual([w for w in self.controller.writes if w[0] == 'ram'], [])
        sessions = self.controller.sessions
        self.app._runtime_auto_reset_tick()
        self.assertEqual(self.controller.sessions, sessions)

    def test_other_in_lease_block_keeps_short_backoff(self):
        self.enable()
        self.controller.service_code = 131
        self.app._runtime_auto_reset_tick()
        remaining = self.app._runtime_auto_backoff_until - time.monotonic()
        self.assertTrue(55.0 <= remaining <= 60.0, remaining)

    def test_precheck_read_failure_backoff_and_recovery(self):
        self.enable()
        with patch.object(self.app, '_read_block_raws', side_effect=TransportError('test read')):
            self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'blocked')
        count = self.controller.sessions
        self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'blocked')
        self.assertEqual(self.controller.sessions, count)
        self.assertEqual(self.controller.auth_calls, [])
        self.assertEqual(self.app.store.audits(), [])
        self.app._runtime_auto_backoff_until = 0
        self.assertEqual(self.app._runtime_auto_reset_tick()['phase'], 'confirmed')

    def test_health_age_error_and_healthy_reversion(self):
        self.app.monitor_state.update(last_error=None, last_cycle=self.clock.now.isoformat(), ok_blocks=3)
        self.assertTrue(self.app.serial_health()['ok'])
        self.app.live_values[(24, MOTOR_STATUS_KEY)]['recorded_at'] = (self.clock.now - timedelta(seconds=31)).isoformat()
        live = self.app.live()['monitor']
        self.assertEqual(live['connection_state'], 'veraltet')
        self.assertEqual(live['data_age_seconds'], 31)
        self.assertFalse(live['serial_health']['ok'])
        self.set_counter(20005)
        self.app.monitor_state['last_error'] = 'read failed'
        self.assertEqual(self.app.serial_health()['status'], 'error')
        self.app.monitor_state['last_error'] = None
        self.assertEqual(self.app.live()['monitor']['connection_state'], 'verbunden')


class WorkerOriginTests(unittest.TestCase):
    def test_ack_only_raises_and_first_origin_survives_refusals(self):
        class Physical(SerialSession):
            def __enter__(self):
                self._serial = Wire('late')
                self._serial.close = lambda: None
                return self
        with tempfile.TemporaryDirectory() as directory:
            server = SerialWorkerServer(Path(directory)/'serial.sock', 'fake', session_factory=lambda: Physical('fake'))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.assertTrue(server.ready_event.wait(2))
            try:
                for _ in range(3):
                    with self.assertRaises(TransportError):
                        with SerialWorkerSession(server.socket_path) as client:
                            client.read_block(24, timeout=.01)
                    with SerialWorkerSession(server.socket_path) as client:
                        status = client.ping()
                    if _ == 0:
                        origin = dict(status['origin_reason'])
                    self.assertEqual(status['origin_reason'], origin)
                    self.assertEqual(status['last_error'], 'serial transport latched: data_timeout')
                self.assertEqual(origin['reason'], 'data_timeout')
                self.assertEqual(origin['phase'], 'data')
                self.assertEqual(origin['method'], 'read_block')
                self.assertEqual(origin['block'], 24)
                self.assertEqual(origin['exchange_index_in_lease'], 2)
                self.assertEqual(status['refused_while_latched'], 2)
                self.assertTrue(status['transport_uncertain'])
            finally:
                server.stop()
                thread.join(3)

    def test_origin_does_not_include_request_credentials(self):
        server = SerialWorkerServer('/unused', 'fake')
        session = SerialSession('fake')
        session._mark_uncertain('data_timeout')
        server.physical_session = session
        server._capture_transport_origin('request', {'payload_hex': '7e3132333403', 'block': '1234'})
        encoded = json.dumps(server._status(0))
        self.assertNotIn('1234', encoded)
        self.assertNotIn('7e3132333403', encoded)
        self.assertIsNone(server.origin_reason['block'])

class HealthHTTPTests(unittest.TestCase):
    def test_http_liveness_stays_ok_with_separate_stale_health(self):
        import http.client
        from test_controller_automation import AppTestCase
        from open_dachs_manager.web import DachsHTTPServer
        fixture = AppTestCase()
        fixture.setUp()
        server = DachsHTTPServer(('127.0.0.1', 0), fixture.app, base_path='/dachs')
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            for age, expected in ((31, 'stale'), (0, 'healthy')):
                fixture.app.live_values[(24, MOTOR_STATUS_KEY)] = {
                    'raw': 31, 'recorded_at': (fixture.clock.now-timedelta(seconds=age)).isoformat()}
                conn = http.client.HTTPConnection(*server.server_address)
                conn.request('GET', '/dachs/healthz')
                result = conn.getresponse()
                body = json.loads(result.read())
                conn.close()
                self.assertEqual(result.status, 200)
                self.assertTrue(body['ok'])
                self.assertEqual(body['serial_health']['status'], expected)
            self.assertEqual(fixture.controller.sessions, 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
            fixture.tearDown()

class DeepHealthHTTPTests(unittest.TestCase):
    def _get(self, server, path):
        import http.client
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        conn.request('GET', path)
        result = conn.getresponse()
        body = json.loads(result.read())
        conn.close()
        return result.status, body

    def test_deep_healthz_status_codes_and_redaction(self):
        from test_controller_automation import AppTestCase
        from open_dachs_manager.web import DachsHTTPServer
        fixture = AppTestCase()
        fixture.setUp()
        server = DachsHTTPServer(('127.0.0.1', 0), fixture.app, base_path='/dachs')
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            fixture.app.live_values[(24, MOTOR_STATUS_KEY)] = {
                'raw': 31, 'recorded_at': fixture.clock.now.isoformat()}
            fixture.app.monitor_state['last_error'] = None
            status, body = self._get(server, '/dachs/healthz?deep=1')
            self.assertEqual(status, 200)
            self.assertTrue(body['ok'])
            self.assertEqual(body['serial_health']['status'], 'healthy')
            self.assertEqual(body['connection_state'], 'verbunden')
            self.assertIsNone(body['last_error'])
            self.assertNotIn('version', body)
            self.assertNotIn('base_path', body)

            fixture.app.live_values[(24, MOTOR_STATUS_KEY)]['recorded_at'] = (
                fixture.clock.now - timedelta(seconds=31)).isoformat()
            status, body = self._get(server, '/dachs/healthz?deep=1')
            self.assertEqual(status, 503)
            self.assertFalse(body['ok'])
            self.assertEqual(body['serial_health']['status'], 'stale')
            self.assertEqual(body['connection_state'], 'veraltet')

            fixture.app.monitor_state['last_error'] = (
                'cannot open serial port /dev/serial/by-id/usb-FTDI: busy ' + 'x' * 400)
            status, body = self._get(server, '/dachs/healthz?deep=1')
            self.assertEqual(status, 503)
            self.assertEqual(body['serial_health']['status'], 'error')
            self.assertNotIn('/dev/', body['last_error'])
            self.assertLessEqual(len(body['last_error']), 200)

            # plain and non-"1" deep values keep the compatible always-200 contract
            for path in ('/dachs/healthz', '/dachs/healthz?deep=0', '/dachs/healthz?deep='):
                status, body = self._get(server, path)
                self.assertEqual(status, 200, path)
                self.assertTrue(body['ok'])
                self.assertIn('version', body)
                self.assertEqual(body['serial_health']['status'], 'error')
                self.assertNotIn('last_error', body)
            self.assertEqual(self._get(server, '/healthz?deep=1')[0], 404)
            self.assertEqual(fixture.controller.sessions, 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
            fixture.tearDown()

class DisconnectTests(unittest.TestCase):
    def test_disconnect_during_read_is_not_transport_error(self):
        from test_serial_worker import FakePhysicalSession
        started, release = threading.Event(), threading.Event()
        class Physical(FakePhysicalSession):
            def read_block(self, *args, **kwargs):
                started.set()
                release.wait(2)
                return super().read_block(*args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            server = SerialWorkerServer(Path(directory)/'serial.sock', 'fake', session_factory=Physical)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.assertTrue(server.ready_event.wait(2))
            try:
                sock = socket.socket(socket.AF_UNIX)
                sock.connect(str(server.socket_path))
                sock.sendall(json.dumps({'version': 1, 'id': 1, 'method': 'read_block',
                    'params': {'block': 24}}).encode() + b'\n')
                self.assertTrue(started.wait(2))
                sock.close()
                release.set()
                with SerialWorkerSession(server.socket_path) as client:
                    status = client.ping()
                self.assertFalse(status['transport_uncertain'])
                self.assertFalse(status['cleanup_uncertain'])
                self.assertIsNone(status['last_error'])
                self.assertEqual(status['last_client_event'], 'client disconnected')
            finally:
                release.set()
                server.stop()
                thread.join(3)

"""Executable security regressions; no serial or production access."""
import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from open_dachs_manager.web import (
    DachsHTTPServer, DachsWebApp, DachsStore, LoginRateLimitError,
    HISTORY_SERIES, APIRequestConflictError, _atomic_private_text,
    init_users, web_measurement_valid,
)


class HardeningWebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        init_users(self.temp.name, 'AdminPasswort123', 'GastPasswort123')
        self.app = DachsWebApp(data_dir=self.temp.name)
        self.server = DachsHTTPServer(('127.0.0.1', 0), self.app, base_path='/dachs')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = 'http://127.0.0.1:%d' % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.temp.cleanup()

    def request(self, path='/api/login', body=None, headers=None):
        h = {'Origin': self.origin, 'X-Open-Dachs-Request': '1', 'Content-Type': 'application/json'}
        h.update(headers or {})
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=7)
        conn.request('POST', '/dachs' + path, json.dumps(body or {}), h)
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), json.loads(response.read())
        conn.close()
        return result

    def test_real_http_login_basepath_and_cross_origin(self):
        credentials = {'username': 'admin', 'password': 'AdminPasswort123'}
        status, headers, _ = self.request(body=credentials)
        self.assertEqual(status, 200)
        self.assertIn('Path=/dachs/', headers['Set-Cookie'])
        self.assertEqual(self.request(body=credentials, headers={'Origin': 'https://sibling.example'})[0], 403)
        self.assertEqual(self.request(body=credentials, headers={'X-Open-Dachs-Request': ''})[0], 403)
        self.assertEqual(self.request(body=credentials, headers={'Content-Type': 'text/plain'})[0], 400)

    def test_explicit_https_proxy_origin_secure_cookie(self):
        self.server.public_origin = 'https://tools.example'
        status, headers, _ = self.request(body={'username': 'admin', 'password': 'AdminPasswort123'}, headers={'Origin': 'https://tools.example'})
        self.assertEqual(status, 200)
        self.assertIn('; Secure', headers['Set-Cookie'])
        self.assertEqual(self.request(headers={'Origin': self.origin, 'X-Forwarded-Host': 'tools.example'})[0], 403)

    def test_negative_duplicate_chunked_and_slow_body(self):
        for extra in ('Content-Length: -1', 'Content-Length: 1\r\nContent-Length: 2', 'Content-Length: 1\r\nTransfer-Encoding: chunked'):
            with self.subTest(extra=extra), socket.create_connection(self.server.server_address, timeout=7) as sock:
                request = ('POST /dachs/api/login HTTP/1.0\r\nHost: ' + self.origin[7:] + '\r\nOrigin: ' + self.origin + '\r\nX-Open-Dachs-Request: 1\r\nContent-Type: application/json\r\n' + extra + '\r\n\r\n')
                sock.sendall(request.encode())
                self.assertIn(b'400', sock.recv(4096).split(b'\r\n')[0])
        with socket.create_connection(self.server.server_address, timeout=7) as sock:
            sock.sendall(('POST /dachs/api/login HTTP/1.0\r\nHost: '+self.origin[7:]+'\r\nOrigin: '+self.origin+'\r\nX-Open-Dachs-Request: 1\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\n{').encode())
            start = time.monotonic()
            self.assertIn(b'408', sock.recv(4096).split(b'\r\n')[0])
            self.assertLess(time.monotonic() - start, 6)

    def test_auth_before_body_and_connection_budget(self):
        with socket.create_connection(self.server.server_address, timeout=1) as sock:
            sock.sendall(('POST /dachs/api/v1/actions/set-value HTTP/1.0\r\nHost: '+self.origin[7:]+'\r\nContent-Length: 999\r\n\r\n').encode())
            self.assertIn(b'401', sock.recv(4096).split(b'\r\n')[0])
        # Let the completed unauthenticated request release its worker slot.
        time.sleep(0.05)
        self.assertTrue(self.server._connections.acquire())
        try:
            acquired = 1
            while self.server._connections.acquire(False):
                acquired += 1
            self.assertEqual(acquired, 32)
            with socket.create_connection(self.server.server_address, timeout=2) as sock:
                self.assertEqual(sock.recv(1), b'')
        finally:
            for _ in range(acquired): self.server._connections.release()

    def test_rate_limit_dummy_hash_and_bounded_sessions(self):
        with mock.patch('open_dachs_manager.web._check_password', return_value=False) as check:
            # Failure-only limits: 5 failures per user+peer pair, 10 per peer.
            for _ in range(5): self.assertIsNone(self.app.login('missing', 'secret', peer='one'))
            with self.assertRaises(LoginRateLimitError): self.app.login('missing', 'secret', peer='one')
            for i in range(5): self.assertIsNone(self.app.login('missing%d' % i, 'secret', peer='one'))
            with self.assertRaises(LoginRateLimitError): self.app.login('another', 'secret', peer='one')
            self.assertEqual(check.call_count, 10)
        self.app.login_guard.reset()
        for i in range(10): self.app.login('admin', 'AdminPasswort123', peer=str(i))
        self.assertEqual(len(self.app.sessions), 8)
        self.app.sessions['expired'] = ('admin', 'admin', 0, 0)
        self.app.session_user('invalid')
        self.assertNotIn('expired', self.app.sessions)
        self.assertNotIn('secret', repr(self.app.login_audit))

    def test_owner_lifecycle_and_parallel_user_updates(self):
        self.app.create_user('second', 'PasswordSecond123', 'admin')
        token = self.app.store.create_api_token('second', 'owner-test', ['read', 'write'])['token']
        self.assertIsNotNone(self.app.authenticate_api_token(token))
        self.app.update_user('admin', 'second', {'role': 'guest'})
        self.assertIsNone(self.app.authenticate_api_token(token))
        def create(i): return self.app.create_user('user%d' % i, 'PasswordUsers123', 'guest')
        with ThreadPoolExecutor(max_workers=4) as pool: list(pool.map(create, range(4)))
        self.assertEqual(len(self.app.users()), 7)
        self.assertEqual(Path(self.app.users_path).stat().st_mode & 0o777, 0o600)

    def test_retention_failure_is_separate_and_backed_off(self):
        self.app._last_retention_purge = -1e20
        before = dict(self.app.monitor_state)
        with mock.patch.object(self.app.store, 'purge', side_effect=OSError('disk secret')) as purge:
            self.assertTrue(self.app._run_retention_housekeeping())
            self.assertFalse(self.app._run_retention_housekeeping())
            self.assertEqual(purge.call_count, 1)
        self.assertEqual(self.app.monitor_state.get('failed_blocks'), before.get('failed_blocks'))
        self.assertIn('housekeeping_error', self.app.monitor_state)

    def test_atomic_failure_preserves_old_file(self):
        path = Path(self.temp.name) / 'settings.json'
        path.write_text('old')
        with mock.patch('open_dachs_manager.web.os.replace', side_effect=OSError('crash')):
            with self.assertRaises(OSError): _atomic_private_text(path, 'new')
        self.assertEqual(path.read_text(), 'old')
        self.assertEqual(list(path.parent.glob('.settings.json.*')), [])

    def test_unknown_sensor_values_preserved_not_purged(self):
        for value in (0, 90):
            self.assertTrue(web_measurement_valid(24, 'Hka_Mw1.Temp.sbMotor', value, value))
        self.assertEqual(self.app.store.purge_invalid_dashboard(), 0)

    def test_internal_http_errors_are_redacted(self):
        with mock.patch.object(self.app, 'login', side_effect=RuntimeError('private/password/path')):
            status, _, body = self.request()
        self.assertEqual(status, 500)
        self.assertNotIn('private', repr(body))


class HardeningSamplingTests(unittest.TestCase):
    def test_compact_and_legacy_extrema_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DachsStore(Path(directory) / 'test.db')
            start = datetime(2026, 1, 1, tzinfo=timezone.utc)
            sid, label, block, key, unit, _ = HISTORY_SERIES[0]
            with store.database() as db:
                for i in range(100):
                    value = 999 if i == 37 else -999 if i == 38 else i
                    values = [None] * len(HISTORY_SERIES)
                    values[0] = [value, value, 1]
                    db.execute('INSERT INTO history_samples(recorded_at,sample_json) VALUES(?,?)', ((start + timedelta(seconds=i)).isoformat(), json.dumps({'values': values})))
            points = store.measurements_batch([(sid, block, key)], start, start + timedelta(seconds=100), 8)[sid]
            self.assertLessEqual(len(points), 8)
            self.assertIn(999, [p['value'] for p in points])
            self.assertIn(-999, [p['value'] for p in points])
            self.assertEqual(points[0]['recorded_at'], start.isoformat())
            self.assertEqual(points[-1]['recorded_at'], (start + timedelta(seconds=99)).isoformat())

class HardeningWriteLifecycleTests(unittest.TestCase):
    def test_generic_write_deauthenticates_inside_lease_and_retains_uncertainty(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from open_dachs_manager.transport import TransportError
        with tempfile.TemporaryDirectory() as directory:
            init_users(directory, 'AdminPasswort123', 'GastPasswort123')
            app = DachsWebApp(data_dir=directory)
            calls = []
            @contextmanager
            def lease():
                calls.append('lease-open')
                try: yield SimpleNamespace()
                finally: calls.append('lease-close')
            service = mock.Mock()
            service.session.side_effect = lease
            service.read_block.return_value = SimpleNamespace(ok=True, payload=bytes(70))
            service.authenticate.side_effect = lambda *_: (calls.append('auth') or SimpleNamespace(ok=True, granted_level=3, pw4='1234'))
            service.write_payload.side_effect = lambda *_args, **_kw: (calls.append('write-readback') or SimpleNamespace(as_dict=lambda: {'readback_ok': True, 'error': None}))
            service.deauthenticate.side_effect = lambda *_: calls.append('auth0')
            app.service = service
            app.write_block('admin', 50, [{'key': 'Hka_Ew.usAufstellhoehe', 'value': 10}], 3, '', True)
            self.assertEqual(calls, ['lease-open', 'auth', 'write-readback', 'auth0', 'lease-close'])
            service.deauthenticate.side_effect = RuntimeError('secret cleanup details')
            with self.assertRaisesRegex(TransportError, 'uncertain'):
                app.write_block('admin', 50, [{'key': 'Hka_Ew.usAufstellhoehe', 'value': 10}], 3, '', True)
            latest = app.store.audits()[0]
            self.assertTrue(latest['audit']['cleanup_uncertain'] if 'audit' in latest else json.loads(latest['audit_json'])['cleanup_uncertain'])
            service.write_payload.return_value = None
            service.write_payload.side_effect = lambda *_args, **_kw: SimpleNamespace(as_dict=lambda: {'readback_ok': False, 'error': 'readback mismatch'})
            with self.assertRaises(TransportError):
                app.write_block('admin', 50, [{'key': 'Hka_Ew.usAufstellhoehe', 'value': 10}], 3, '', True)
            combined = app.store.audits()[0]['audit']
            self.assertEqual(combined['error'], 'readback mismatch')
            self.assertEqual(combined['operation_error'], 'readback mismatch')
            self.assertIn('cleanup failed', combined['cleanup_error'])



    def test_uncertain_api_exception_is_permanently_reserved(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(directory, 'AdminPasswort123', 'GastPasswort123')
            app = DachsWebApp(data_dir=directory)
            token = app.store.create_api_token('admin', 'uncertainty', ['write'])
            principal = app.authenticate_api_token(token['token'])
            app.set_api_settings({'write_enabled': True, 'auth_level': 3})
            payload = {'block': 50, 'key': 'Hka_Ew.usAufstellhoehe', 'value': 10, 'request_id': 'uncertain-test'}
            with mock.patch.object(app, 'write_block', side_effect=RuntimeError('ACK lost')) as write:
                with self.assertRaises(RuntimeError): app.execute_api_set_value(principal, payload)
                with self.assertRaises(APIRequestConflictError): app.execute_api_set_value(principal, payload)
                self.assertEqual(write.call_count, 1)
            with app.store.database() as db:
                self.assertEqual(db.execute('SELECT status FROM api_requests').fetchone()[0], 'pending')

    def test_other_logout_does_not_clear_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(directory, 'AdminPasswort123', 'GastPasswort123')
            app = DachsWebApp(data_dir=directory)
            token = app.login('admin', 'AdminPasswort123')[0]
            nonce, _ = app.session_update_identity(token)
            app.update_manager.preview = {'session_nonce': nonce}
            app.logout('different')
            self.assertIsNotNone(app.update_manager.preview)
            app.logout(token)
            self.assertIsNone(app.update_manager.preview)

    def test_generic_auth_failure_is_audited_without_claiming_write(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from open_dachs_manager.transport import TransportError
        with tempfile.TemporaryDirectory() as directory:
            init_users(directory, 'AdminPasswort123', 'GastPasswort123')
            app = DachsWebApp(data_dir=directory)
            session = SimpleNamespace()
            @contextmanager
            def lease(): yield session
            service = mock.Mock()
            service.session.side_effect = lease
            service.read_block.return_value = SimpleNamespace(ok=True, payload=bytes(70))
            def fail(*_):
                session._auth_cleanup_password = '1234'
                raise TransportError('auth reply lost')
            service.authenticate.side_effect = fail
            service.deauthenticate.side_effect = TransportError('cleanup reply lost')
            app.service = service
            with self.assertRaises(TransportError):
                app.write_block('admin', 50, [{'key': 'Hka_Ew.usAufstellhoehe', 'value': 10}], 3, '', True)
            audit = app.store.audits()[0]['audit']
            self.assertTrue(audit['auth_result_uncertain'])
            self.assertTrue(audit['cleanup_uncertain'])
            self.assertFalse(audit['write_attempted'])
            service.write_payload.assert_not_called()

    def test_auth_exception_cleans_direct_runtime_session(self):
        from types import SimpleNamespace
        from open_dachs_manager.transport import TransportError
        app = object.__new__(DachsWebApp)
        app.service = mock.Mock()
        session = SimpleNamespace()
        def fail(*_):
            session._auth_cleanup_password = '1234'
            raise TransportError('auth reply lost')
        app.service.authenticate.side_effect = fail
        audit = {}
        with self.assertRaises(TransportError): app._runtime_24h_guarded_write(session, 0, audit)
        app.service.deauthenticate.assert_called_once_with(session, '1234')
        self.assertTrue(audit['deauthenticated'])
        self.assertTrue(audit['auth_result_uncertain'])

    def test_deleted_identity_cannot_resurrect_token(self):
        with tempfile.TemporaryDirectory() as directory:
            init_users(directory, 'AdminPasswort123', 'GastPasswort123')
            app = DachsWebApp(data_dir=directory)
            app.create_user('former', 'FormerPassword123', 'admin')
            token = app.store.create_api_token('former', 'old-token', ['write'])['token']
            app.delete_user('admin', 'former')
            app.create_user('former', 'DifferentPassword123', 'admin')
            self.assertIsNone(app.authenticate_api_token(token))


class AbsoluteReadDeadlineTests(unittest.TestCase):
    def test_header_and_body_trickle_have_absolute_deadline(self):
        from open_dachs_manager.web import DachsRequestHandler
        from types import SimpleNamespace
        for body_phase in (False, True):
            with self.subTest(body_phase=body_phase), mock.patch.object(DachsRequestHandler, 'request_read_deadline_seconds', 0.35):
                server = DachsHTTPServer(('127.0.0.1', 0), SimpleNamespace(serial_health=lambda: {'ok': False, 'status': 'stale'}))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with socket.create_connection(server.server_address, timeout=2) as sock:
                        crlf = bytes([13, 10])
                        if body_phase:
                            origin = 'http://127.0.0.1:%d' % server.server_port
                            header = crlf.join(x.encode() for x in ['POST /api/login HTTP/1.0', 'Host: '+origin[7:], 'Origin: '+origin, 'X-Open-Dachs-Request: 1', 'Content-Type: application/json', 'Content-Length: 100', '', ''])
                        else:
                            header = b'GET /healthz HTTP/1.0' + crlf + b'X-Slow: '
                        sock.sendall(header)
                        start = time.monotonic()
                        for _ in range(6):
                            time.sleep(0.1)
                            try: sock.sendall(b' ')
                            except OSError: break
                        data = sock.recv(4096)
                        self.assertLess(time.monotonic() - start, 1.0)
                        if body_phase: self.assertIn(b'408', data)
                        else: self.assertTrue(data == b'' or b'200' in data or b'400' in data)
                finally:
                    server.shutdown(); server.server_close(); thread.join(2)

"""Trusted-proxy support, origin/cookie matrix, login throttling and /healthz.

Only loopback sockets and documentation addresses (RFC 5737 / RFC 3849).
"""
import email.message
import http.client
import io
import json
import os
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from open_dachs_manager import login_guard as guard_module
from open_dachs_manager.login_guard import (
    GLOBAL_LIMIT, IP_LIMIT, KNOWN_MAX_ENTRIES, KNOWN_TTL_SECONDS, PAIR_LIMIT, TABLE_MAX_ENTRIES,
    USER_LIMIT, LoginGuard, LoginRateLimitError,
)
from open_dachs_manager.proxy_trust import (
    ALLOW_BROAD_ENV, TRUSTED_PROXIES_ENV, ProxyTrust, ProxyTrustConfigError, ip_bucket,
    parse_trusted_proxies,
)
from open_dachs_manager.web import (
    DachsHTTPServer, DachsRequestHandler, DachsWebApp, LOCAL_ACCESS_PRINCIPAL, _atomic_private_text, init_users, main,
)

ADMIN = {"username": "admin", "password": "AdminPasswort123"}


def headers_of(**named):
    message = email.message.Message()
    for name, value in named.items():
        for item in (value if isinstance(value, list) else [value]):
            message[name.replace("_", "-")] = item
    return message


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ParseTests(unittest.TestCase):
    def test_empty_means_off(self):
        for value in (None, "", "   "):
            self.assertEqual(parse_trusted_proxies(value), ())
            self.assertFalse(ProxyTrust(parse_trusted_proxies(value)))

    def test_valid_entries(self):
        networks = parse_trusted_proxies(" 192.0.2.10 , 198.51.100.0/24,2001:db8::1, 2001:db8:1::/48 ")
        self.assertEqual(
            [str(item) for item in networks],
            ["192.0.2.10/32", "198.51.100.0/24", "2001:db8::1/128", "2001:db8:1::/48"],
        )
        self.assertTrue(ProxyTrust(networks))

    def test_invalid_entries_fail_with_german_message(self):
        invalid = [
            "192.0.2.10,", ",192.0.2.10", "192.0.2.10,,198.51.100.1", "*", "192.0.2.*", "any",
            "proxy.example", "192.0.2.300", "192.0.2.5/24", "192.0.2.0/33", "0.0.0.0/0", "::/0",
            "0.0.0.0/0,192.0.2.1", "10.0.0.0/8", "2001:db8::/32", "::ffff:192.0.2.1", "192.0.2.1:8080",
            "[2001:db8::1]", "-1", "192.0.2.1 198.51.100.1",
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ProxyTrustConfigError) as caught:
                    parse_trusted_proxies(value)
                self.assertIn(TRUSTED_PROXIES_ENV, str(caught.exception))

    def test_broad_networks_need_explicit_opt_in_but_never_a_wildcard(self):
        self.assertEqual(str(parse_trusted_proxies("10.0.0.0/8", allow_broad=True)[0]), "10.0.0.0/8")
        for value in ("0.0.0.0/0", "::/0"):
            with self.assertRaises(ProxyTrustConfigError):
                parse_trusted_proxies(value, allow_broad=True)
        env = {TRUSTED_PROXIES_ENV: "10.0.0.0/8"}
        with self.assertRaises(ProxyTrustConfigError):
            ProxyTrust.from_env(env)
        env[ALLOW_BROAD_ENV] = "1"
        self.assertTrue(ProxyTrust.from_env(env))
        self.assertFalse(ProxyTrust.from_env({}))

    def test_main_refuses_to_start_with_invalid_env(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {TRUSTED_PROXIES_ENV: "0.0.0.0/0"}):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(main(["--data-dir", temp, "--web-port", "0", "--host", "127.0.0.1"]), 2)
        self.assertIn("Konfigurationsfehler", stderr.getvalue())
        self.assertIn("nicht erlaubt", stderr.getvalue())


class ResolveTests(unittest.TestCase):
    trust = ProxyTrust(parse_trusted_proxies("192.0.2.10,192.0.2.11,2001:db8:ffff::/64"))

    def test_untrusted_peer_ignores_every_forwarded_header(self):
        for peer in ("203.0.113.5", "2001:db8::99", "not-an-ip", "127.0.0.1"):
            with self.subTest(peer=peer):
                context = self.trust.resolve(peer, headers_of(
                    X_Forwarded_For="198.51.100.1", X_Forwarded_Proto="https",
                    Forwarded="for=198.51.100.1;proto=https", X_Real_IP="198.51.100.1"))
                self.assertEqual((context.scheme, context.via_trusted_proxy), ("http", False))
                self.assertEqual(context.ip, peer)

    def test_default_without_trust_list_ignores_headers(self):
        context = ProxyTrust().resolve("192.0.2.10", headers_of(X_Forwarded_For="198.51.100.1", X_Forwarded_Proto="https"))
        self.assertEqual((context.ip, context.scheme, context.via_trusted_proxy), ("192.0.2.10", "http", False))

    def test_forwarded_for_table(self):
        long_value = ", ".join(["198.51.100.%d" % (i + 1) for i in range(17)])
        table = [
            ("192.0.2.10", ["198.51.100.7"], "198.51.100.7"),
            ("192.0.2.10", ["10.9.9.9, 198.51.100.7"], "198.51.100.7"),  # spoofed left part ignored
            ("192.0.2.10", ["198.51.100.7, 192.0.2.11"], "198.51.100.7"),  # two hops
            ("192.0.2.10", ["198.51.100.99", "198.51.100.7, 192.0.2.11"], "198.51.100.7"),  # duplicate headers
            ("192.0.2.10", ["198.51.100.7", "198.51.100.99"], "198.51.100.99"),  # rightmost entry wins
            ("192.0.2.10", ["garbage, 198.51.100.7"], "198.51.100.7"),
            ("192.0.2.10", ["198.51.100.7, garbage"], "192.0.2.10"),
            ("192.0.2.10", ["198.51.100.7:4711"], "192.0.2.10"),
            ("192.0.2.10", ["[2001:db8::1]"], "192.0.2.10"),
            ("192.0.2.10", [""], "192.0.2.10"),
            ("192.0.2.10", ["198.51.100.7,"], "192.0.2.10"),
            ("192.0.2.10", ["unknown"], "192.0.2.10"),
            ("192.0.2.10", ["  198.51.100.7  "], "198.51.100.7"),
            ("192.0.2.10", ["2001:DB8:0::5"], "2001:db8::5"),
            ("192.0.2.10", ["::ffff:198.51.100.7"], "198.51.100.7"),
            ("192.0.2.10", ["192.0.2.11, 192.0.2.10"], "192.0.2.11"),  # all trusted: leftmost
            ("192.0.2.10", [long_value], "192.0.2.10"),  # too many hops
            ("192.0.2.10", ["198.51.100.7, " + "1" * 1100], "192.0.2.10"),  # too long
            ("::ffff:192.0.2.10", ["198.51.100.7"], "198.51.100.7"),  # mapped peer
            ("2001:db8:ffff::5", ["2001:db8::7"], "2001:db8::7"),
            ("2001:db8:ffff::5", ["198.51.100.7, 2001:db8:ffff::6"], "198.51.100.7"),
        ]
        for peer, values, expected in table:
            with self.subTest(peer=peer, values=values):
                context = self.trust.resolve(peer, headers_of(X_Forwarded_For=values))
                self.assertTrue(context.via_trusted_proxy)
                self.assertEqual(context.ip, expected)

    def test_trusted_peer_without_header_uses_peer(self):
        context = self.trust.resolve("192.0.2.10", headers_of())
        self.assertEqual((context.ip, context.scheme, context.via_trusted_proxy), ("192.0.2.10", "http", True))

    def test_forwarded_proto_table(self):
        table = [
            (["https"], "https"), (["HTTPS "], "https"), (["http"], "http"), (["ftp"], "http"),
            (["javascript:x"], "http"), ([""], "http"), (["https, http"], "http"),
            (["http, https"], "https"), (["https", "https"], "https"), (["https", "ws"], "http"),
        ]
        for values, expected in table:
            with self.subTest(values=values):
                context = self.trust.resolve("192.0.2.10", headers_of(X_Forwarded_Proto=values))
                self.assertEqual(context.scheme, expected)

    def test_ip_bucket_groups_ipv6_by_64_and_maps_ipv4(self):
        self.assertEqual(ip_bucket("2001:db8::1"), ip_bucket("2001:DB8:0:0:ffff::2"))
        self.assertNotEqual(ip_bucket("2001:db8::1"), ip_bucket("2001:db8:0:1::1"))
        self.assertEqual(ip_bucket("::ffff:198.51.100.7"), "198.51.100.7")
        self.assertEqual(ip_bucket("one"), "one")


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.wall = FakeClock(1_800_000_000.0)
        self.guard = LoginGuard(clock=self.clock, wall_clock=self.wall)

    def fail(self, user, ip, count=1):
        for _ in range(count):
            self.guard.check(user, ip)
            self.guard.record_failure(user, ip)

    def blocked(self, user, ip):
        try:
            self.guard.check(user, ip)
        except LoginRateLimitError as exc:
            return exc
        return None

    def test_successes_never_count(self):
        for _ in range(100):
            self.guard.check("admin", "198.51.100.7")
            self.guard.record_success("admin", "198.51.100.7")
        self.assertIsNone(self.blocked("admin", "198.51.100.7"))
        self.assertEqual(self.guard.sizes()["ip"], 0)

    def test_ip_limit_window_and_retry_after(self):
        for index in range(IP_LIMIT):
            self.fail("user%d" % index, "198.51.100.7")
        exc = self.blocked("another", "198.51.100.7")
        self.assertEqual(exc.reason, "ip")
        self.assertEqual(exc.retry_after, 60)
        self.assertIn("nach 60 Sekunden", str(exc))
        self.clock.advance(59)
        self.assertEqual(self.blocked("another", "198.51.100.7").retry_after, 1)
        self.clock.advance(1.01)
        self.assertIsNone(self.blocked("another", "198.51.100.7"))

    def test_pair_exponential_backoff_and_decay(self):
        ip = "198.51.100.7"
        for expected in (60, 120, 240):
            self.fail("admin", ip, PAIR_LIMIT)
            exc = self.blocked("admin", ip)
            self.assertEqual((exc.reason, exc.retry_after), ("pair", expected))
            self.clock.advance(expected - 1)
            self.assertIsNotNone(self.blocked("admin", ip))
            self.clock.advance(1.01)
            self.assertIsNone(self.blocked("admin", ip))
            self.clock.advance(61)  # let the 60 s failure window of the ip bucket expire
        self.clock.advance(1000)  # quiet period: strikes decay
        self.fail("admin", ip, PAIR_LIMIT)
        self.assertEqual(self.blocked("admin", ip).retry_after, 60)

    def test_backoff_is_capped(self):
        ip = "198.51.100.7"
        for _ in range(8):
            self.fail("admin", ip, PAIR_LIMIT)
            exc = self.blocked("admin", ip)
            self.assertLessEqual(exc.retry_after, 900)
            self.clock.advance(exc.retry_after + 61)
        self.fail("admin", ip, PAIR_LIMIT)
        self.assertEqual(self.blocked("admin", ip).retry_after, 900)

    def test_attacker_ip_locks_neither_other_ips_nor_the_account_owner(self):
        attacker, owner, other = "203.0.113.5", "198.51.100.7", "198.51.100.8"
        self.guard.record_success("admin", owner)
        for index in range(IP_LIMIT):
            self.fail("user%d" % index, attacker)
        self.assertEqual(self.blocked("admin", attacker).reason, "ip")
        self.assertIsNone(self.blocked("admin", owner))
        self.assertIsNone(self.blocked("admin", other))
        self.assertIsNone(self.blocked("guest", other))

    def test_account_soft_lock_hits_unknown_ips_only(self):
        owner = "198.51.100.7"
        self.guard.record_success("admin", owner)
        for index in range(USER_LIMIT // PAIR_LIMIT):
            self.fail("admin", "203.0.113.%d" % (index + 1), PAIR_LIMIT)
        exc = self.blocked("admin", "203.0.113.200")
        self.assertEqual(exc.reason, "account")
        self.assertLessEqual(exc.retry_after, 600)
        self.assertIsNone(self.blocked("admin", owner))  # known client keeps working
        self.assertIsNone(self.blocked("guest", "203.0.113.200"))  # other accounts unaffected
        self.clock.advance(601)
        self.assertIsNone(self.blocked("admin", "203.0.113.200"))

    def test_global_brake_for_unknown_clients_only(self):
        owner = "198.51.100.7"
        self.guard.record_success("admin", owner)
        for index in range(GLOBAL_LIMIT):
            self.fail("user%d" % index, "h%d" % index)
        exc = self.blocked("newcomer", "192.0.2.77")
        self.assertEqual(exc.reason, "global")
        self.assertIsNone(self.blocked("admin", owner))
        self.clock.advance(61)
        self.assertIsNone(self.blocked("newcomer", "192.0.2.77"))

    def test_success_resets_pair_state(self):
        ip = "198.51.100.7"
        self.fail("admin", ip, PAIR_LIMIT - 1)
        self.guard.record_success("admin", ip)
        self.fail("admin", ip, PAIR_LIMIT - 1)
        self.assertIsNone(self.blocked("admin", ip))

    def test_memory_is_bounded(self):
        for index in range(5000):
            try:
                self.guard.check("user%d" % index, "h%d" % index)
            except LoginRateLimitError:
                pass
            self.guard.record_failure("user%d" % index, "h%d" % index)
            self.guard.record_success("ok%d" % index, "h%d" % index)
            self.clock.advance(0.001)
        sizes = self.guard.sizes()
        for name, limit in TABLE_MAX_ENTRIES.items():
            self.assertLessEqual(sizes[name], limit)
        self.assertLessEqual(sizes["global"], GLOBAL_LIMIT)
        self.assertLessEqual(sizes["known"], KNOWN_MAX_ENTRIES)

    def test_overlong_names_and_peers_are_truncated(self):
        self.fail("A" * 10000, "9" * 10000)
        self.assertEqual(self.guard.sizes()["user"], 1)

    def test_known_clients_persist_as_hashes_and_expire(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "known.json"
            first = LoginGuard(clock=self.clock, wall_clock=self.wall, known_path=path, writer=_atomic_private_text)
            first.record_success("admin", "198.51.100.7")
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("198.51.100.7", text)
            self.assertNotIn("admin", text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            second = LoginGuard(clock=self.clock, wall_clock=self.wall, known_path=path, writer=_atomic_private_text)
            self.assertTrue(second.is_known("ADMIN", "198.51.100.7"))
            self.assertFalse(second.is_known("admin", "198.51.100.8"))
            self.wall.advance(KNOWN_TTL_SECONDS + 1)
            self.assertFalse(second.is_known("admin", "198.51.100.7"))
            self.assertFalse(LoginGuard(wall_clock=self.wall, known_path=path).is_known("admin", "198.51.100.7"))

    def test_corrupt_or_unwritable_known_file_is_harmless(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "known.json"
            for content in ("not json", "[]", '{"known": 5}', '{"known": {"a": "b"}}'):
                path.write_text(content, encoding="utf-8")
                LoginGuard(known_path=path).record_success("admin", "198.51.100.7")
            def broken(*_args):
                raise OSError("read-only")
            LoginGuard(known_path=path, writer=broken).record_success("admin", "198.51.100.7")

    def test_known_file_is_rewritten_at_most_daily(self):
        writes = []
        guard = LoginGuard(clock=self.clock, wall_clock=self.wall, known_path=Path("/nonexistent/known.json"),
                           writer=lambda path, text: writes.append(text))
        for _ in range(10):
            guard.record_success("admin", "198.51.100.7")
        self.assertEqual(len(writes), 1)
        self.wall.advance(86401)
        guard.record_success("admin", "198.51.100.7")
        self.assertEqual(len(writes), 2)

    def test_threads_do_not_corrupt_state(self):
        errors = []
        def work(offset):
            try:
                for index in range(300):
                    user, ip = "u%d" % (index % 7), "192.0.2.%d" % ((index + offset) % 50)
                    try:
                        self.guard.check(user, ip)
                    except LoginRateLimitError:
                        pass
                    self.guard.record_failure(user, ip)
                    if index % 11 == 0:
                        self.guard.record_success(user, ip)
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertLessEqual(self.guard.sizes()["global"], GLOBAL_LIMIT)

    def test_log_throttle_is_bounded(self):
        self.assertTrue(self.guard.should_log("a"))
        self.assertFalse(self.guard.should_log("a"))
        self.clock.advance(31)
        self.assertTrue(self.guard.should_log("a"))
        for index in range(1000):
            self.guard.should_log("k%d" % index)
        self.assertLessEqual(len(self.guard._log_times), 256)
        self.assertTrue(guard_module.LOG_THROTTLE_SECONDS > 0)


class AppTestBase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        init_users(self.temporary.name, admin_password=ADMIN["password"], guest_password="GastPasswort123")
        self.app = DachsWebApp(data_dir=self.temporary.name, interval=60)
        self.servers = []

    def tearDown(self):
        for server, thread in reversed(self.servers):
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.temporary.cleanup()

    def start(self, *, trusted="127.0.0.1", app=None, **kwargs):
        trust = ProxyTrust(parse_trusted_proxies(trusted)) if trusted is not None else None
        with mock.patch.dict(os.environ, {TRUSTED_PROXIES_ENV: ""}):
            server = DachsHTTPServer(("127.0.0.1", 0), app or self.app, trusted_proxies=trust, **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        return server

    @staticmethod
    def call(server, method, path, payload=None, headers=None):
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        merged = dict(headers or {})
        body = None
        if payload is not None:
            merged.setdefault("Content-Type", "application/json")
            body = json.dumps(payload)
        connection.request(method, path, body=body, headers=merged)
        response = connection.getresponse()
        raw = response.read().decode("utf-8")
        result = response.status, dict(response.getheaders()), json.loads(raw) if raw else {}
        connection.close()
        return result

    def login(self, server, *, host=None, origin=None, forwarded=None, proto=None, creds=None, extra=None):
        port = server.server_address[1]
        host = host or f"127.0.0.1:{port}"
        headers = {"Host": host, "Origin": origin if origin is not None else f"http://{host}",
                   "X-Open-Dachs-Request": "1"}
        if forwarded is not None:
            headers["X-Forwarded-For"] = forwarded
        if proto is not None:
            headers["X-Forwarded-Proto"] = proto
        headers.update(extra or {})
        return self.call(server, "POST", "/api/login", creds or ADMIN, headers)


class OriginCookieMatrixTests(AppTestBase):
    def test_direct_http_and_proxy_https_work_at_the_same_time(self):
        server = self.start()
        direct = self.login(server)  # 127.0.0.1 is the trusted proxy in this test: no XFP => plain http
        self.assertEqual(direct[0], 200)
        self.assertNotIn("Secure", direct[1]["Set-Cookie"])
        proxied = self.login(server, host="odm.example.test", origin="https://odm.example.test",
                             forwarded="198.51.100.7", proto="https")
        self.assertEqual(proxied[0], 200)
        self.assertIn("; Secure", proxied[1]["Set-Cookie"])
        self.assertIn("HttpOnly", proxied[1]["Set-Cookie"])

    def test_origin_scheme_must_match_effective_scheme(self):
        server = self.start()
        cases = [
            ("https origin without X-Forwarded-Proto", dict(origin="https://odm.example.test", host="odm.example.test")),
            ("http origin with https proto", dict(origin="http://odm.example.test", host="odm.example.test", proto="https")),
            ("https origin with invalid proto", dict(origin="https://odm.example.test", host="odm.example.test", proto="ftp")),
            ("foreign origin", dict(origin="https://evil.example.test", host="odm.example.test", proto="https")),
            ("origin with path", dict(origin="https://odm.example.test/x", host="odm.example.test", proto="https")),
            ("origin with userinfo", dict(origin="https://u@odm.example.test", host="odm.example.test", proto="https")),
        ]
        for label, kwargs in cases:
            with self.subTest(label):
                self.assertEqual(self.login(server, **kwargs)[0], 403)

    def test_untrusted_peer_cannot_claim_https(self):
        server = self.start(trusted="192.0.2.10")
        spoofed = self.login(server, host="odm.example.test", origin="https://odm.example.test",
                             forwarded="198.51.100.7", proto="https")
        self.assertEqual(spoofed[0], 403)
        plain = self.login(server, forwarded="198.51.100.7", proto="https")
        self.assertEqual(plain[0], 200)
        self.assertNotIn("Secure", plain[1]["Set-Cookie"])

    def test_default_without_trusted_proxies_keeps_legacy_behaviour(self):
        server = self.start(trusted=None)
        self.assertFalse(server.trusted_proxies)
        https_origin = self.login(server, host="odm.example.test", origin="https://odm.example.test", proto="https")
        self.assertEqual(https_origin[0], 200)  # legacy: any http(s) origin equal to Host
        self.assertNotIn("Secure", https_origin[1]["Set-Cookie"])  # never inferred from headers
        self.assertEqual(self.login(server, origin="https://evil.example.test")[0], 403)

    def test_public_origin_keeps_strict_legacy_semantics(self):
        server = self.start()
        server.public_origin = "https://odm.example.test"
        ok = self.login(server, host="odm.example.test", origin="https://odm.example.test", proto="https")
        self.assertEqual(ok[0], 200)
        self.assertIn("; Secure", ok[1]["Set-Cookie"])
        lan = self.login(server)  # http://ip:port is no longer accepted: documented compromise
        self.assertEqual(lan[0], 403)
        # a trusted X-Forwarded-Proto cannot loosen or tighten the pinned origin
        again = self.login(server, host="odm.example.test", origin="https://odm.example.test")
        self.assertEqual(again[0], 200)
        server.public_origin = "http://odm.example.test"
        plain = self.login(server, host="odm.example.test", origin="http://odm.example.test", proto="https")
        self.assertEqual(plain[0], 200)
        self.assertNotIn("Secure", plain[1]["Set-Cookie"])

    def test_logout_cookie_uses_same_secure_rule(self):
        server = self.start()
        headers = {"Host": "odm.example.test", "Origin": "https://odm.example.test",
                   "X-Open-Dachs-Request": "1", "X-Forwarded-Proto": "https"}
        _, login_headers, _ = self.call(server, "POST", "/api/login", ADMIN, headers)
        cookie = login_headers["Set-Cookie"].split(";")[0]
        status, response_headers, _ = self.call(server, "POST", "/api/logout", {}, {**headers, "Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("; Secure", response_headers["Set-Cookie"])
        self.assertIn("Max-Age=0", response_headers["Set-Cookie"])


class LoopbackListenerTests(AppTestBase):
    def test_loopback_listener_never_receives_or_uses_a_trust_list(self):
        with mock.patch.dict(os.environ, {TRUSTED_PROXIES_ENV: "127.0.0.1"}):
            server = DachsHTTPServer(("127.0.0.1", 0), self.app, local_access=True)
        self.assertFalse(server.trusted_proxies)
        explicit = DachsHTTPServer(("127.0.0.1", 0), self.app, local_access=True,
                                   trusted_proxies=ProxyTrust(parse_trusted_proxies("127.0.0.1")))
        self.assertFalse(explicit.trusted_proxies)
        explicit.server_close()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        port = server.server_address[1]
        base = {"Host": f"127.0.0.1:{port}"}
        self.assertEqual(self.call(server, "GET", "/api/session", headers=base)[0], 200)
        for name, value in (("X-Forwarded-For", "198.51.100.7"), ("X-Forwarded-Proto", "https"),
                            ("Forwarded", "for=198.51.100.7"), ("X-Real-IP", "198.51.100.7")):
            with self.subTest(header=name):
                self.assertEqual(self.call(server, "GET", "/api/session", headers={**base, name: value})[0], 403)
        # healthz on the operator listener is the unchanged, full direct answer
        status, _, body = self.call(server, "GET", "/healthz", headers=base)
        self.assertEqual(status, 200)
        self.assertIn("version", body)

    def test_local_handler_resolves_to_loopback_peer_even_if_trust_attribute_is_forced(self):
        server = self.start(local_access=True, trusted="127.0.0.1")
        self.assertFalse(server.trusted_proxies)
        server.trusted_proxies = ProxyTrust(parse_trusted_proxies("127.0.0.1"))  # simulate tampering
        handler = SimpleNamespace(server=server, local_access=True, client_address=("127.0.0.1", 1), headers=headers_of(
            X_Forwarded_For="198.51.100.7", X_Forwarded_Proto="https"))
        context = DachsRequestHandler.client.fget(handler)
        self.assertEqual((context.ip, context.scheme, context.via_trusted_proxy), ("127.0.0.1", "http", False))


class LoginHTTPTests(AppTestBase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.app.login_guard = LoginGuard(clock=self.clock)

    def bad(self, server, ip, user="admin", count=1):
        results = []
        for _ in range(count):
            results.append(self.login(server, forwarded=ip, creds={"username": user, "password": "falsch"}))
        return results

    def test_attacker_ip_does_not_lock_out_other_clients_or_the_owner(self):
        server = self.start()
        self.assertEqual(self.login(server, forwarded="198.51.100.7")[0], 200)  # owner becomes a known client
        statuses = [item[0] for item in self.bad(server, "203.0.113.5", count=7)]
        self.assertEqual(statuses[:5], [401] * 5)
        self.assertEqual(statuses[5:], [429, 429])
        for user in ("u1", "u2", "u3", "u4", "u5"):
            self.bad(server, "203.0.113.5", user=user)
        self.assertEqual(self.bad(server, "203.0.113.5", user="u9")[0][0], 429)
        self.assertEqual(self.login(server, forwarded="198.51.100.7")[0], 200)
        self.assertEqual(self.login(server, forwarded="198.51.100.8")[0], 200)
        self.assertEqual(self.login(server, forwarded="198.51.100.9", creds={"username": "gast", "password": "GastPasswort123"})[0], 200)

    def test_429_format_and_retry_after(self):
        server = self.start()
        self.bad(server, "203.0.113.5", count=5)
        status, headers, body = self.bad(server, "203.0.113.5")[0]
        self.assertEqual(status, 429)
        self.assertEqual(body["ok"], False)
        self.assertRegex(body["error"], r"^Zu viele Anmeldeversuche; nach \d+ Sekunden erneut versuchen$")
        self.assertEqual(headers["Retry-After"], "60")
        self.clock.advance(61)
        self.assertEqual(self.login(server, forwarded="203.0.113.5")[0], 200)

    def test_untrusted_peer_cannot_dodge_limits_by_rotating_forwarded_for(self):
        server = self.start(trusted="192.0.2.10")  # real peer 127.0.0.1 is not trusted
        for index in range(5):
            self.assertEqual(self.bad(server, "198.51.100.%d" % (index + 1))[0][0], 401)
        self.assertEqual(self.bad(server, "198.51.100.99")[0][0], 429)

    def test_without_trusted_proxies_the_peer_is_the_client_as_before(self):
        server = self.start(trusted=None)
        for index in range(10):
            self.assertEqual(self.bad(server, "198.51.100.%d" % index, user="u%d" % index)[0][0], 401)
        self.assertEqual(self.bad(server, "198.51.100.77", user="x")[0][0], 429)  # same limit as before: 10 per peer/min
        self.clock.advance(61)
        self.assertEqual(self.login(server)[0], 200)

    def test_journal_and_audit_use_effective_ip_without_pii(self):
        server = self.start()
        self.bad(server, "203.0.113.5", count=5)
        with self.assertLogs("open_dachs.web", level="INFO") as logs:
            self.assertEqual(self.bad(server, "203.0.113.5")[0][0], 429)
        line = "\n".join(logs.output)
        self.assertIn("login blocked reason=pair client=203.0.113.5", line)
        self.assertRegex(line, r"user=[0-9a-f]{8} ")
        self.assertNotIn("admin", line)
        self.assertNotIn("falsch", line)
        audit = list(self.app.login_audit)
        self.assertTrue(all(item["client"] == "203.0.113.5" for item in audit))
        self.assertNotIn("falsch", repr(audit))

    def test_request_log_client_is_the_effective_ip(self):
        server = self.start()
        with self.assertLogs("open_dachs.web", level="INFO") as logs:
            self.login(server, origin="https://evil.example.test", forwarded="198.51.100.7")
        self.assertRegex("\n".join(logs.output), r"client=198\.51\.100\.7/")

    def test_local_principal_cannot_log_in_and_counts_as_failure(self):
        server = self.start()
        status = self.login(server, creds={"username": LOCAL_ACCESS_PRINCIPAL, "password": "x"}, forwarded="203.0.113.5")[0]
        self.assertEqual(status, 401)
        self.assertEqual(self.app.login_guard.sizes()["ip"], 1)


class HealthzMatrixTests(AppTestBase):
    def fake_app(self, status="healthy"):
        return SimpleNamespace(
            serial_health=lambda: {"ok": status == "healthy", "status": status},
            serial_health_deep=lambda: {
                "serial_health": {"status": status}, "connection_state": "verbunden", "last_error": None},
        )

    def test_matrix(self):
        for trusted, via_proxy in (("127.0.0.1", True), ("192.0.2.10", False), (None, False)):
            for status, code in (("healthy", 200), ("stale", 503)):
                server = self.start(trusted=trusted, app=self.fake_app(status), base_path="/dachs")
                with self.subTest(via_proxy=via_proxy, status=status):
                    plain = self.call(server, "GET", "/dachs/healthz")
                    deep = self.call(server, "GET", "/dachs/healthz?deep=1")
                    self.assertEqual(plain[0], 200)
                    self.assertEqual(deep[0], code)
                    if via_proxy:
                        self.assertEqual(plain[2], {"ok": True})
                        self.assertEqual(deep[2], {"ok": status == "healthy"})
                    else:
                        self.assertIn("version", plain[2])
                        self.assertIn("serial_health", plain[2])
                        self.assertIn("base_path", plain[2])
                        self.assertEqual(deep[2]["connection_state"], "verbunden")
                        self.assertNotIn("version", deep[2])

    def test_forwarded_header_from_untrusted_peer_does_not_change_healthz(self):
        server = self.start(trusted="192.0.2.10", app=self.fake_app())
        status, _, body = self.call(server, "GET", "/healthz", headers={"X-Forwarded-For": "192.0.2.10"})
        self.assertEqual(status, 200)
        self.assertIn("version", body)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

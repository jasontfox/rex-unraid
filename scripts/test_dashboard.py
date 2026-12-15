"""Dashboard authentication and presentation tests using temporary appdata."""

from html.parser import HTMLParser
from http import HTTPStatus
from http.client import HTTPSConnection
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from container import dashboard, supervise


PASSWORD = "correct horse battery staple"


class FormFields(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.csrf = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "input" and attributes.get("name") == "csrf":
            self.csrf = attributes.get("value")


class Browser:
    def __init__(self, port, context, cookies=None):
        self.port = port
        self.context = context
        self.authority = f"127.0.0.1:{port}"
        self.cookies = SimpleCookie()
        if cookies is not None:
            for key, cookie in cookies.items():
                self.cookies[key] = cookie.value

    def request(self, method, path, fields=None, origin=None):
        headers = {}
        if self.cookies:
            headers["Cookie"] = "; ".join(cookie.OutputString(attrs=()) for cookie in self.cookies.values())
        body = None
        if method == "POST":
            headers["Origin"] = f"https://{self.authority}" if origin is None else origin
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(fields or {})
        connection = HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=5)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            document = response.read().decode("utf-8", errors="replace")
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    self.cookies.load(value)
            return response.status, dict(response.getheaders()), document
        finally:
            connection.close()


class DashboardTests(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.appdata = self.root / "appdata"
        self.appdata.mkdir(mode=0o700)
        self.snapshot = self.root / "status.json"

    def start(self, cookies=None):
        self.store = dashboard.Accounts(self.appdata)
        self.setup_code = self.store.initialize()
        host = "127.0.0.1"
        context, certificate = dashboard.certificates(host, self.appdata, self.root / "tls")
        self.client_context = ssl.create_default_context(cafile=str(certificate))
        server = dashboard.Dashboard((host, 0), context, host, self.store, self.snapshot)
        self.server = server
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return Browser(server.server_port, self.client_context, cookies)

    def form(self, browser, path):
        status, headers, document = browser.request("GET", path)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        fields = FormFields(document)
        self.assertIsNotNone(fields.csrf)
        return fields.csrf

    def setup(self, browser, code=None, origin=None, csrf=None):
        return browser.request("POST", "/setup", {
            "csrf": self.form(browser, "/setup") if csrf is None else csrf,
            "username": "operator",
            "password": PASSWORD,
            "code": self.setup_code if code is None else code,
        }, origin)

    def login(self, browser, password=PASSWORD, origin=None):
        return browser.request("POST", "/login", {
            "csrf": self.form(browser, "/login"),
            "username": "operator",
            "password": password,
        }, origin)

    def assert_redirect(self, response, target):
        status, headers, _ = response
        self.assertEqual(status, HTTPStatus.SEE_OTHER)
        self.assertEqual(headers.get("Location"), target)

    def test_setup_requires_code_and_cannot_be_replayed(self):
        first = self.start()
        other = Browser(first.port, self.client_context)
        code = self.setup_code
        self.assert_redirect(first.request("GET", "/"), "/setup")
        self.assertEqual(self.setup(first, code="incorrect-code")[0], HTTPStatus.UNAUTHORIZED)
        old_csrf = self.form(other, "/setup")
        self.assertLess(self.setup(first)[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.setup(other, code=code, csrf=old_csrf)[0], HTTPStatus.UNAUTHORIZED)
        self.assert_redirect(other.request("GET", "/"), "/login")

    def test_csrf_is_bound_to_prelogin_cookie_and_https_authority(self):
        first = self.start()
        other = Browser(first.port, self.client_context)
        csrf = self.form(first, "/setup")
        self.form(other, "/setup")
        self.assertEqual(self.setup(other, csrf=csrf)[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(self.setup(first, csrf=csrf, origin="https://127.0.0.1:1")[0], HTTPStatus.FORBIDDEN)
        self.assertLess(self.setup(first, csrf=csrf)[0], HTTPStatus.BAD_REQUEST)

    def test_wrong_password_and_rate_limit(self):
        browser = self.start()
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        attacker = Browser(browser.port, self.client_context)
        for _ in range(5):
            response = self.login(attacker, password="incorrect-password")
            self.assertEqual(response[0], HTTPStatus.UNAUTHORIZED)
        self.assertEqual(self.login(attacker)[0], HTTPStatus.TOO_MANY_REQUESTS)
        self.assert_redirect(attacker.request("GET", "/"), "/login")

    def test_session_survives_server_replacement_and_is_revoked_by_reset(self):
        browser = self.start()
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        status, _, _ = self.login(owner)
        self.assertLess(status, HTTPStatus.BAD_REQUEST)
        cookie = owner.cookies[dashboard.SESSION_COOKIE]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"].lower(), "strict")
        self.server.shutdown()
        self.server.server_close()
        session = self.start(owner.cookies)
        self.assertEqual(session.request("GET", "/")[0], HTTPStatus.OK)
        self.store.reset()
        self.assert_redirect(session.request("GET", "/"), "/setup")

    def test_logout_requires_session_csrf_and_revokes_cookie(self):
        browser = self.start()
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        self.assertLess(self.login(owner)[0], HTTPStatus.BAD_REQUEST)
        previous = Browser(owner.port, self.client_context, owner.cookies)
        self.assertEqual(owner.request("POST", "/logout", {"csrf": "invalid"})[0], HTTPStatus.FORBIDDEN)
        self.assertEqual(previous.request("GET", "/")[0], HTTPStatus.OK)
        token = self.form(owner, "/")
        self.assertLess(owner.request("POST", "/logout", {"csrf": token})[0], HTTPStatus.BAD_REQUEST)
        self.assert_redirect(previous.request("GET", "/"), "/login")

    def test_diagnostics_hide_unknown_fields_and_exclude_unauthenticated_clients(self):
        browser = self.start()
        self.snapshot.write_text(json.dumps({
            "observed_at": time.time(),
            "rex_state": "ready",
            "tailscale_state": "running",
            "tailnet_url": "https://probe.example.ts.net",
            "events": ["tailscale_pending", "<script>synthetic_secret</script>"],
            "auth_url": "https://example.invalid/synthetic_secret",
        }))
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        self.assertLess(self.login(owner)[0], HTTPStatus.BAD_REQUEST)
        unauthorized = Browser(browser.port, self.client_context)
        denied = unauthorized.request("GET", "/")
        self.assert_redirect(denied, "/login")
        self.assertNotIn("probe.example.ts.net", denied[2])
        status, _, document = owner.request("GET", "/")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("https://probe.example.ts.net", document)
        self.assertNotIn("synthetic_secret", document)

    def test_tailscale_startup_failure_appears_after_sign_in(self):
        browser = self.start()
        snapshot = {
            "observed_at": time.time(),
            "rex_state": "ready",
            "tailscale_state": "disabled",
            "events": ["tailscale_enable_timeout"],
        }
        self.snapshot.write_text(json.dumps(snapshot))
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        denied = owner.request("GET", "/")
        self.assert_redirect(denied, "/login")
        self.assertNotIn("enable request timed out", denied[2])
        self.assertLess(self.login(owner)[0], HTTPStatus.BAD_REQUEST)
        status, _, document = owner.request("GET", "/")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("<dt>Tailscale</dt><dd>Failed</dd>", document)
        self.assertIn("The Tailscale enable request timed out.", document)
        snapshot["events"].append("tailscale_retrying")
        self.snapshot.write_text(json.dumps(snapshot))
        status, _, document = owner.request("GET", "/")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("<dt>Tailscale</dt><dd>Retrying</dd>", document)
        self.assertIn("The Tailscale enable request timed out.", document)

    def test_session_expires_after_eight_hours(self):
        browser = self.start()
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        self.assertLess(self.login(owner)[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(owner.request("GET", "/")[0], HTTPStatus.OK)
        with patch.object(dashboard.time, "time", return_value=time.time() + 8 * 3600 + 1):
            self.assert_redirect(owner.request("GET", "/"), "/login")

    def test_expired_setup_code_requires_console_reset(self):
        browser = self.start()
        now = time.time()
        with patch.object(dashboard.time, "time", return_value=now + 15 * 60 + 1):
            status, _, _ = self.setup(browser)
            self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
            code = self.store.reset()
            self.assertLess(self.setup(browser, code=code)[0], HTTPStatus.BAD_REQUEST)

    def test_diagnostics_fail_closed_when_status_is_stale_or_invalid(self):
        browser = self.start()
        self.assertLess(self.setup(browser)[0], HTTPStatus.BAD_REQUEST)
        owner = Browser(browser.port, self.client_context)
        self.assertLess(self.login(owner)[0], HTTPStatus.BAD_REQUEST)
        for contents in (
            "{invalid",
            json.dumps({
                "observed_at": time.time() - 16,
                "rex_state": "ready",
                "tailscale_state": "running",
                "tailnet_url": "https://stale.example.ts.net",
                "events": [],
            }),
        ):
            with self.subTest(contents=contents):
                self.snapshot.write_text(contents)
                status, _, document = owner.request("GET", "/")
                self.assertEqual(status, HTTPStatus.OK)
                self.assertIn("unavailable", document.lower())
                self.assertNotIn("stale.example.ts.net", document)

    def test_initialized_state_fails_closed_if_missing_or_corrupt(self):
        self.start()
        database = self.store.database
        database.write_bytes(b"invalid SQLite")
        with self.assertRaises((OSError, ValueError, sqlite3.DatabaseError)):
            dashboard.Accounts(self.appdata).initialize()
        database.unlink()
        with self.assertRaises((OSError, ValueError, sqlite3.DatabaseError)):
            dashboard.Accounts(self.appdata).initialize()
        self.assertFalse(database.exists())

    def test_certificate_rotation_keeps_last_valid_pair_on_failure(self):
        host = "127.0.0.1"
        tls = self.root / "tls"
        _, certificate = dashboard.certificates(host, self.appdata, tls)
        previous = certificate.read_bytes()
        with patch.object(dashboard, "validate_certificate", side_effect=ValueError("invalid replacement")):
            with self.assertRaises(ValueError):
                dashboard.certificates("dashboard.example", self.appdata, tls, rotate=True)
        self.assertEqual(certificate.read_bytes(), previous)

        _, rotated = dashboard.certificates("dashboard.example", self.appdata, tls, rotate=True)
        self.assertEqual(rotated, certificate)
        self.assertNotEqual(rotated.read_bytes(), previous)
        with self.assertRaises(ValueError):
            dashboard.certificates(host, self.appdata, tls)


class DashboardCollectorTests(unittest.TestCase):
    def snapshot(self, status, events=()):
        account = SimpleNamespace(pw_uid=1000, pw_gid=100)
        response = SimpleNamespace(stdout=json.dumps({"rex_version": "test", "tailscale": status}))
        with patch.object(supervise.subprocess, "run", return_value=response) as run:
            snapshot = supervise.dashboard_snapshot(account, {}, events)
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        self.assertEqual(run.call_args.kwargs["user"], 1000)
        return snapshot

    def test_snapshot_projects_only_validated_fields_and_fixed_events(self):
        snapshot = self.snapshot({
            "state": "running",
            "dns_name": "probe.example.ts.net.",
            "auth_url": "https://example.invalid/synthetic_secret",
            "error": "synthetic_secret",
            "account": "synthetic_secret",
        })
        self.assertEqual(set(snapshot), {"observed_at", "rex_state", "tailscale_state", "events", "tailnet_url"})
        self.assertEqual(snapshot["rex_state"], "ready")
        self.assertEqual(snapshot["tailscale_state"], "running")
        self.assertEqual(snapshot["tailnet_url"], "https://probe.example.ts.net")
        self.assertEqual(snapshot["events"], ["tailscale_error"])
        self.assertNotIn("synthetic_secret", json.dumps(snapshot))

    def test_snapshot_omits_urls_while_pending_or_invalid(self):
        for status in (
            {"state": "needs_login", "dns_name": "probe.example.ts.net"},
            {"state": "running", "dns_name": "probe.example.ts.net.example.com"},
        ):
            with self.subTest(status=status):
                self.assertNotIn("tailnet_url", self.snapshot(status))

    def test_running_snapshot_drops_previous_retry_diagnostics(self):
        snapshot = self.snapshot({"state": "running"}, ["tailscale_enable_timeout", "tailscale_retrying"])
        self.assertEqual(snapshot["events"], [])


class TailscaleReconnectTests(unittest.TestCase):
    def status(self, state, **fields):
        return subprocess.CompletedProcess([], 0, stdout=json.dumps({"tailscale": {"state": state, **fields}}))

    def monitor(self, responses, *, stop_after=None, settings=None):
        account = SimpleNamespace(pw_uid=1000, pw_gid=100)
        events, waits = [], []
        stopping = Event()

        def wait(seconds):
            waits.append((seconds, events.copy()))
            if len(waits) == stop_after:
                stopping.set()
            return stopping.is_set()

        environment = {"REX_TAILSCALE_ENABLED": "1", **(settings or {})}
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(stopping, "wait", side_effect=wait),
            patch.object(supervise.subprocess, "run", side_effect=responses) as run,
            patch.object(supervise.sys, "stderr") as stderr,
        ):
            supervise.enable_tailscale(account, {}, stopping, events)
        self.assertNotIn("synthetic_secret", str(stderr.write.call_args_list))
        commands = [call.args[0][7:] for call in run.call_args_list]
        return events, waits, commands

    def test_transient_failures_back_off_and_a_later_disconnect_retries(self):
        disabled, running = self.status("disabled"), self.status("running")
        timeout = subprocess.TimeoutExpired("rex", 3)
        failed = subprocess.CompletedProcess([], 1, stderr=b"synthetic_secret: context deadline exceeded")
        enable = subprocess.CompletedProcess([], 0)
        events, waits, commands = self.monitor([
            disabled, timeout, *([disabled, failed] * 6), disabled, enable, running, disabled, enable, running,
        ], stop_after=11)
        self.assertEqual([delay for delay, _ in waits], [2, 4, 8, 16, 32, 60, 60, 60, 15, 2, 15])
        self.assertEqual(waits[0][1], ["tailscale_enable_timeout", "tailscale_retrying"])
        self.assertEqual(waits[8][1], [])
        self.assertEqual(commands.count(("tailscale", "on", "--hostname", "rex")), 9)
        self.assertEqual(events, [])

    def test_rex_readiness_and_browser_enrollment_are_waited_out(self):
        events, waits, commands = self.monitor([
            subprocess.CompletedProcess([], 1), self.status("disabled"), subprocess.CompletedProcess([], 0),
            self.status("starting"), self.status("needs_login"),
            self.status("needs_login", auth_url="https://example.invalid/synthetic_secret"), self.status("running"),
        ], stop_after=6)
        self.assertEqual(waits[0][1], ["tailscale_status_failed", "tailscale_retrying"])
        self.assertEqual(waits[4][1], ["tailscale_pending"])
        self.assertEqual(commands.count(("tailscale", "on", "--hostname", "rex")), 1)
        self.assertEqual(events, [])

    def test_stops_on_reported_credential_and_tailnet_configuration_errors(self):
        for message, expected in (
            ("tsnet.Up: backend: invalid key: unable to validate API key", "tailscale_credentials"),
            ("node key has expired", "tailscale_credentials"),
            ("auth key has already been used", "tailscale_credentials"),
            ("HTTPS certificates are off", "tailscale_dns_settings"),
        ):
            with self.subTest(message=message):
                events, waits, commands = self.monitor([
                    self.status("disabled"), subprocess.CompletedProcess([], 0),
                    self.status("disabled", error=f"{message}: synthetic_secret"),
                ])
                self.assertEqual(events, [expected])
                self.assertEqual(commands.count(("tailscale", "on", "--hostname", "rex")), 1)
                self.assertEqual(len(waits), 1)

    def test_invalid_key_path_stops_before_issuing_commands(self):
        events, waits, commands = self.monitor([], settings={"REX_TAILSCALE_AUTH_KEY_FILE": "/invalid"})
        self.assertEqual(events, ["tailscale_invalid_key_path"])
        self.assertEqual(waits, [])
        self.assertEqual(commands, [])

    def test_reconnect_does_not_reuse_the_one_time_key_after_enrollment(self):
        disabled, running = self.status("disabled"), self.status("running")
        enable = subprocess.CompletedProcess([], 0)
        with TemporaryDirectory() as directory:
            key = Path(directory) / "tailscale.key"
            key.write_text("synthetic_secret")
            key.chmod(0o400)
            metadata = SimpleNamespace(st_uid=0, st_mode=key.stat().st_mode, st_size=key.stat().st_size)
            with (
                patch.object(supervise, "TAILSCALE_KEY", key),
                patch.object(supervise.os, "fstat", return_value=metadata),
                patch.object(supervise.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)),
            ):
                events, _, commands = self.monitor([disabled, enable, running, disabled, enable, running], stop_after=4,
                                                    settings={"REX_TAILSCALE_AUTH_KEY_FILE": str(key)})
        first, second = [command for command in commands if command[:2] == ("tailscale", "on")]
        self.assertEqual(first[-2:], ("--auth-key-file", "-"))
        self.assertNotIn("--auth-key-file", second)
        self.assertEqual(events, [])


class DashboardRateLimitTests(unittest.TestCase):
    def test_global_limit_and_expiry(self):
        attempts = dashboard.Attempts()
        with patch.object(dashboard.time, "monotonic", return_value=100):
            for source in range(6):
                for _ in range(5):
                    self.assertIsNotNone(attempts.begin(f"192.0.2.{source}"))
            self.assertIsNone(attempts.begin("192.0.2.10"))
        with patch.object(dashboard.time, "monotonic", return_value=161):
            self.assertIsNotNone(attempts.begin("192.0.2.10"))

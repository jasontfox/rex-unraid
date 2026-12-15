#!/usr/bin/env python3
"""LAN HTTPS status dashboard and local recovery commands."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import hmac
from html import escape
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

DATA = Path("/var/lib/rex-dashboard")
TLS = Path("/run/rex-dashboard-tls")
SNAPSHOT = Path("/run/rex-dashboard/status.json")
SESSION_COOKIE = "__Host-rex_session"
FORM_COOKIE = "__Host-rex_form"
SESSION_AGE = 8 * 60 * 60
FORM_AGE = 15 * 60
MAX_BODY = 8192
SCRYPT_PARAMS = (65536, 8, 2)
TAILSCALE_FAILURES = {
    "tailscale_config_error": "Check the Tailscale settings and key mount.",
    "tailscale_invalid_enabled": "Set REX_TAILSCALE_ENABLED to 0 or 1.",
    "tailscale_invalid_hostname": "Set REX_TAILSCALE_HOSTNAME to a single DNS label.",
    "tailscale_invalid_key_path": "Set REX_TAILSCALE_AUTH_KEY_FILE to /run/rex-secrets/tailscale.key.",
    "tailscale_invalid_key_mount": "Mount a nonempty, root-owned mode 0400 Tailscale auth key file read-only.",
    "tailscale_key_unreadable": "The Tailscale auth key file could not be opened. Check the read-only mount.",
    "tailscale_rex_not_ready": "Rex was still starting when the Tailscale startup deadline expired.",
    "tailscale_status_failed": "The supervisor could not read Rex status while checking Tailscale.",
    "tailscale_enable_timeout": "The Tailscale enable request timed out.",
    "tailscale_enable_failed": "The Rex command to enable Tailscale failed. Check the container log.",
    "tailscale_dns_settings": "Enable MagicDNS and HTTPS Certificates in the Tailscale DNS settings.",
    "tailscale_credentials": "Tailscale rejected the key or saved credentials. Replace the auth key or sign in again.",
    "tailscale_error": "Rex reported a Tailscale error. Check Rex status from the container console.",
}
EVENTS = {
    "rex_unavailable": "Rex status could not be read.",
    "tailscale_pending": "Tailscale enrollment is pending. Use the container console.",
    "tailscale_retrying": "Rex will retry connecting to Tailscale automatically.",
    **TAILSCALE_FAILURES,
}
TAILSCALE_STATES = {
    "disabled": "Disabled",
    "needs_login": "Sign-in required",
    "running": "Running",
    "starting": "Starting",
    "unavailable": "Unavailable",
}


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def password_hash(password, salt, params=SCRYPT_PARAMS):
    if tuple(params) != SCRYPT_PARAMS:
        raise ValueError("Unsupported password hash settings")
    return hashlib.scrypt(password.encode(), salt=salt, n=params[0], r=params[1],
                          p=params[2], maxmem=128 * 1024**2)


def private_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("Dashboard files must be private and owned by rexdashboard")


class Accounts:
    def __init__(self, directory):
        self.directory = directory
        self.database = directory / "dashboard.sqlite3"
        self.marker = directory / "initialized"

    @contextmanager
    def connect(self):
        private_file(self.database)
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True, timeout=3)) as db:
            with db:
                yield db

    @contextmanager
    def lock(self):
        lock_path = self.directory / ".account.lock"
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def initialize(self):
        with self.lock():
            return self._initialize()

    def _initialize(self):
        if os.path.lexists(self.marker):
            private_file(self.marker)
            if self.marker.read_bytes() != b"1\n":
                raise ValueError("Dashboard initialization marker is invalid")
            with self.connect() as db:
                db.execute("BEGIN")
                if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise ValueError("Dashboard database failed integrity checks")
                account = db.execute("SELECT username, salt, hash, n, r, p FROM account WHERE id = 1").fetchone()
                setup = db.execute("SELECT digest, expires FROM setup WHERE id = 1").fetchone()
                db.execute("SELECT digest, expires FROM session LIMIT 1").fetchone()
                if bool(account) == bool(setup):
                    raise ValueError("Dashboard account state is invalid")
                if account and (
                    not isinstance(account[0], str) or not isinstance(account[1], bytes)
                    or len(account[1]) != 16 or not isinstance(account[2], bytes)
                    or len(account[2]) != 64 or account[3:] != SCRYPT_PARAMS
                ):
                    raise ValueError("Dashboard password hash is invalid")
                if setup and (
                    not isinstance(setup[0], bytes) or len(setup[0]) != 32
                    or not isinstance(setup[1], (int, float)) or not math.isfinite(setup[1])
                ):
                    raise ValueError("Dashboard setup code digest is invalid")
            return None
        os.close(os.open(self.database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        code = secrets.token_urlsafe(24)
        with self.connect() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    username TEXT NOT NULL, salt BLOB NOT NULL, hash BLOB NOT NULL,
                    n INTEGER NOT NULL, r INTEGER NOT NULL, p INTEGER NOT NULL
                );
                CREATE TABLE setup (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    digest BLOB NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE session (digest BLOB PRIMARY KEY, expires REAL NOT NULL);
            """)
            self._set_code(db, code)
        fd = os.open(self.marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as marker:
            marker.write(b"1\n")
        return code

    @staticmethod
    def _set_code(db, code):
        db.execute("INSERT OR REPLACE INTO setup VALUES (1, ?, ?)",
                   (digest(code), time.time() + FORM_AGE))

    def reset(self):
        with self.lock():
            code = self._initialize()
            if code is not None:
                return code
            code = secrets.token_urlsafe(24)
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM session")
                db.execute("DELETE FROM account")
                self._set_code(db, code)
            return code

    def configured(self):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM account WHERE id = 1").fetchone() is not None

    @staticmethod
    def _session(db):
        now = time.time()
        db.execute("DELETE FROM session WHERE expires <= ?", (now,))
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO session VALUES (?, ?)", (digest(token), now + SESSION_AGE))
        return token

    def create(self, code, username, password):
        if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", username)
                or not 12 <= len(password) <= 1024):
            return None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM account WHERE id = 1").fetchone():
                return None
            setup = db.execute("SELECT digest, expires FROM setup WHERE id = 1").fetchone()
            if setup is None or setup[1] <= time.time() or not hmac.compare_digest(setup[0], digest(code)):
                return None
            salt = secrets.token_bytes(16)
            db.execute("INSERT INTO account VALUES (1, ?, ?, ?, ?, ?, ?)",
                       (username, salt, password_hash(password, salt), *SCRYPT_PARAMS))
            db.execute("DELETE FROM setup")
            return self._session(db)

    def login(self, username, password):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT username, salt, hash, n, r, p FROM account WHERE id = 1").fetchone()
            if row is None or len(password) > 1024:
                return None
            valid = hmac.compare_digest(row[2], password_hash(password, row[1], row[3:]))
            if valid and hmac.compare_digest(digest(username), digest(row[0])):
                return self._session(db)
            return None

    def authenticated(self, token):
        if not token:
            return False
        with self.connect() as db:
            return db.execute("SELECT 1 FROM session WHERE digest = ? AND expires > ?",
                              (digest(token), time.time())).fetchone() is not None

    def logout(self, token):
        with self.connect() as db:
            db.execute("DELETE FROM session WHERE digest = ?", (digest(token),))


class Attempts:
    def __init__(self):
        self.lock = threading.Lock()
        self.recent = []

    def begin(self, address):
        with self.lock:
            now = time.monotonic()
            self.recent[:] = [attempt for attempt in self.recent if attempt[0] > now - 60]
            if len(self.recent) >= 30 or sum(src == address for _, src, _ in self.recent) >= 5:
                return None
            ticket = object()
            self.recent.append((now, address, ticket))
            return ticket

    def succeeded(self, ticket):
        with self.lock:
            self.recent[:] = [attempt for attempt in self.recent if attempt[2] is not ticket]


def normalize_host(host):
    try:
        if "%" in host:
            raise ValueError("Scoped IPs cannot be used in a certificate SAN")
        return str(ipaddress.ip_address(host))
    except ValueError:
        labels = host.lower().split(".")
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
        ):
            raise ValueError("Set REX_DASHBOARD_HOST to the hostname or IP in the browser URL") from None
        return ".".join(labels)


def authority(value):
    if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?", value):
        raise ValueError("Invalid browser authority")
    parsed = urlsplit("//" + value)
    port = parsed.port if parsed.port is not None else 443
    if port == 0:
        raise ValueError("Invalid browser port")
    return normalize_host(parsed.hostname), port


def tailnet_url(value):
    if not isinstance(value, str) or len(value) > 275:
        return None
    if re.fullmatch(r"https://[a-z0-9][a-z0-9.-]{0,245}\.ts\.net/?", value):
        parsed = urlsplit(value)
        try:
            normalize_host(parsed.hostname)
        except ValueError:
            return None
        return value
    return None


def read_snapshot(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            return None
        snapshot = json.loads(data)
        seen = snapshot["observed_at"]
        if (type(seen) not in (int, float) or not math.isfinite(seen)
                or not -2 <= time.time() - seen <= 15):
            return None
        core = {"ready": "Ready", "unavailable": "Unavailable"}[snapshot["rex_state"]]
        tail_state = snapshot["tailscale_state"]
        tail = TAILSCALE_STATES[tail_state]
        events = snapshot["events"]
        if not isinstance(events, list) or len(events) > 20:
            return None
        messages = [EVENTS[event] for event in dict.fromkeys(events) if event in EVENTS]
        if tail_state in ("disabled", "unavailable") and "tailscale_retrying" in events:
            tail = "Retrying"
        elif tail_state == "disabled" and any(event in TAILSCALE_FAILURES for event in events):
            tail = "Failed"
        url = tailnet_url(snapshot.get("tailnet_url")) if tail_state == "running" else None
        return core, tail, url, messages
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def openssl(*args):
    result = subprocess.run(("openssl", *args), capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ValueError("OpenSSL could not validate or create the dashboard certificate")
    return result.stdout


def validate_certificate(host, cert, key):
    output = openssl("x509", "-in", cert, "-noout", "-ext", "subjectAltName")
    try:
        expected_ip = ipaddress.ip_address(host)
    except ValueError:
        expected_ip = None
    names = [name.strip() for name in output.partition("\n")[2].split(",")]
    if expected_ip is None:
        exact = f"dns:{host}"
        _, dot, suffix = host.partition(".")
        wildcard = f"dns:*.{suffix}" if dot and "." in suffix else None
        matched = any(name.lower() in (exact, wildcard) for name in names)
    else:
        matched = any(
            ipaddress.ip_address(name.removeprefix("IP Address:")) == expected_ip
            for name in names if name.startswith("IP Address:")
        )
    if not matched:
        raise ValueError("Dashboard certificate SAN must match REX_DASHBOARD_HOST")
    openssl("x509", "-in", cert, "-noout", "-checkend", "0")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key, password=lambda: "")
    return context


def certificates(host, data=DATA, tls=TLS, rotate=False):
    cert, key = tls / "cert.pem", tls / "key.pem"
    if os.path.lexists(cert) or os.path.lexists(key):
        if rotate:
            raise ValueError("Rotation applies to the generated certificate")
        key_info = key.lstat()
        permissions = stat.S_IMODE(key_info.st_mode)
        if (not stat.S_ISREG(key_info.st_mode)
                or key_info.st_uid not in {0, os.getuid()}
                or permissions & 0o037
                or (permissions & 0o040 and key_info.st_gid != os.getgid())
                or not stat.S_ISREG(cert.lstat().st_mode)
                or any(not os.statvfs(file).f_flag & os.ST_RDONLY for file in (cert, key))):
            raise ValueError("Mount both TLS files read-only and restrict private key access")
        return validate_certificate(host, cert, key), cert

    bundle = data / "tls.pem"
    with (data / ".tls.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if rotate or not os.path.lexists(bundle):
            with tempfile.TemporaryDirectory(dir=data) as directory:
                stage = Path(directory)
                cert, key = stage / "cert.pem", stage / "key.pem"
                try:
                    ipaddress.ip_address(host)
                    san_type = "IP"
                except ValueError:
                    san_type = "DNS"
                openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "365",
                        "-subj", "/CN=Rex Dashboard", "-addext", f"subjectAltName={san_type}:{host}",
                        "-keyout", key, "-out", cert)
                pending = stage / "tls.pem"
                fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(cert.read_bytes() + key.read_bytes())
                private_file(pending)
                context = validate_certificate(host, pending, pending)
                pending.replace(bundle)
                return context, bundle
        private_file(bundle)
        return validate_certificate(host, bundle, bundle), bundle


def cookie(name, token, age):
    return f"{name}={token}; Max-Age={age}; Path=/; Secure; HttpOnly; SameSite=Strict"


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, context, host, accounts, snapshot=SNAPSHOT):
        self.context = context
        self.host = host
        self.accounts = accounts
        self.snapshot = snapshot
        self.csrf_key = secrets.token_bytes(32)
        self.attempts = Attempts()
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        connection = request

        def close_on_timeout():
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timeout = threading.Timer(5, close_on_timeout)
        try:
            request.settimeout(5)
            connection = self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            timeout.start()
            connection.do_handshake()
            self.finish_request(connection, address)
        except (OSError, ssl.SSLError):
            pass
        finally:
            timeout.cancel()
            connection.close()
            self.slots.release()

    def handle_error(self, request, address):
        print("Dashboard request failed.", file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "RexDashboard"
    sys_version = ""

    def log_message(self, _format, *_args):
        pass

    def respond(self, status, body="", *, location=None, cookies=()):
        message = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(message)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        if location is not None:
            self.send_header("Location", location)
        for value in cookies:
            self.send_header("Set-Cookie", value)
        self.end_headers()
        self.wfile.write(message)

    def page(self, title, content, status=HTTPStatus.OK, cookies=()):
        self.respond(status, f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Rex Dashboard</title>
<style>
:root {{color-scheme: light dark; font: 1rem system-ui}}
body {{margin: 0; background: Canvas; color: CanvasText}}
main {{max-width: 42rem; margin: 10vh auto; padding: 0 1.5rem 2rem}}
form, dl {{display: grid; gap: .75rem; max-width: 28rem}}
label {{display: grid; gap: .25rem}}
input, button {{font: inherit; padding: .55rem; border: 1px solid GrayText; border-radius: .25rem}}
button {{width: fit-content; cursor: pointer}}
dd {{margin: 0; font-weight: 600}} dt {{color: GrayText}}
</style><main><h1>{title}</h1>{content}</main></html>""", cookies=cookies)

    def request_authority(self):
        headers = self.headers.get_all("Host", [])
        try:
            host, port = authority(headers[0]) if len(headers) == 1 else (None, None)
        except ValueError:
            return None
        return (host, port) if host == self.server.host else None

    def origin_allowed(self, expected):
        origins = self.headers.get_all("Origin", [])
        if len(origins) != 1 or not origins[0].startswith("https://"):
            return False
        try:
            return authority(origins[0].removeprefix("https://")) == expected
        except ValueError:
            return False

    def read_cookie(self, name):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        token = jar[name].value if name in jar else ""
        return token if re.fullmatch(r"[A-Za-z0-9_-]{32,64}", token) else ""

    def csrf(self, token, action, expires):
        message = f"{token}:{action}:{expires}".encode()
        return f"{expires}.{hmac.new(self.server.csrf_key, message, 'sha256').hexdigest()}"

    def valid_csrf(self, submitted, token):
        if not token or not re.fullmatch(r"[0-9]{1,11}\.[a-f0-9]{64}", submitted):
            return False
        expires = int(submitted.partition(".")[0])
        return time.time() < expires <= time.time() + FORM_AGE and hmac.compare_digest(
            submitted, self.csrf(token, self.path, expires)
        )

    def form(self, action, message="", status=HTTPStatus.OK):
        setup = action == "/setup"
        title = "Create your dashboard account" if setup else "Sign in"
        token = secrets.token_urlsafe(32)
        csrf = self.csrf(token, action, int(time.time()) + FORM_AGE)
        code = '<label>Setup code<input name="code" required autocomplete="off"></label>' if setup else ""
        hint = "<p>Get the one-time setup code from the container log.</p>" if setup else ""
        warning = f'<p role="alert">{escape(message)}</p>' if message else ""
        autocomplete = "new-password" if setup else "current-password"
        minimum = " minlength=\"12\"" if setup else ""
        self.page(title, f"""{hint}{warning}<form method="post" action="{action}">
<input type="hidden" name="csrf" value="{csrf}">
{code}<label>Username<input name="username" autocomplete="username" maxlength="64" required></label>
<label>Password<input type="password" name="password" autocomplete="{autocomplete}"
maxlength="1024"{minimum} required></label><button>{title}</button></form>""",
                  status, (cookie(FORM_COOKIE, token, FORM_AGE),))

    def dashboard(self, token):
        result = read_snapshot(self.server.snapshot)
        if result is None:
            summary = "<p>Diagnostics are unavailable.</p>"
        else:
            core, tail, url, messages = result
            summary = f"<dl><dt>Rex</dt><dd>{core}</dd><dt>Tailscale</dt><dd>{tail}</dd></dl>"
            if url:
                link = escape(url, quote=True)
                summary += f'<p><a href="{link}">{link}</a></p>'
            if messages:
                summary += "<h2>Diagnostics</h2><ul>" + "".join(f"<li>{msg}</li>" for msg in messages) + "</ul>"
        csrf = self.csrf(token, "/logout", int(time.time()) + FORM_AGE)
        self.page("Rex Dashboard", f"""{summary}<form method="post" action="/logout">
<input type="hidden" name="csrf" value="{csrf}"><button>Sign out</button></form>""")

    def do_GET(self):
        try:
            self.get()
        except (sqlite3.Error, OSError, ValueError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Dashboard state is unavailable.")

    def get(self):
        if not self.request_authority():
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        if self.path not in ("/", "/setup", "/login"):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        token = self.read_cookie(SESSION_COOKIE)
        if self.server.accounts.authenticated(token):
            if self.path == "/":
                self.dashboard(token)
            else:
                self.respond(HTTPStatus.SEE_OTHER, location="/")
            return
        action = "/login" if self.server.accounts.configured() else "/setup"
        if self.path == action:
            self.form(action)
        else:
            self.respond(HTTPStatus.SEE_OTHER, location=action)

    def fields(self):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            raise ValueError("Invalid request length")
        size = int(lengths[0])
        if size > MAX_BODY:
            raise OverflowError("Request is too large")
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise ValueError("Invalid content type")
        fields = parse_qs(self.rfile.read(size).decode(), strict_parsing=True, keep_blank_values=True,
                          encoding="utf-8", errors="strict", max_num_fields=8)
        if any(len(values) != 1 for values in fields.values()):
            raise ValueError("Repeated field")
        return {key: values[0] for key, values in fields.items()}

    def do_POST(self):
        try:
            self.post()
        except (sqlite3.Error, OSError, ValueError):
            self.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Dashboard state is unavailable.")

    def post(self):
        if self.path not in ("/setup", "/login", "/logout"):
            self.respond(HTTPStatus.NOT_FOUND)
            return
        try:
            data = self.fields()
        except OverflowError:
            self.respond(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST)
            return
        expected = self.request_authority()
        if expected is None or not self.origin_allowed(expected):
            self.respond(HTTPStatus.FORBIDDEN)
            return
        cookie_name = SESSION_COOKIE if self.path == "/logout" else FORM_COOKIE
        token = self.read_cookie(cookie_name)
        if not self.valid_csrf(data.get("csrf", ""), token):
            self.respond(HTTPStatus.FORBIDDEN)
            return
        accounts = self.server.accounts
        if self.path == "/logout":
            if not accounts.authenticated(token):
                self.respond(HTTPStatus.FORBIDDEN)
                return
            accounts.logout(token)
            self.respond(HTTPStatus.SEE_OTHER, location="/login", cookies=(cookie(SESSION_COOKIE, "", 0),))
            return
        ticket = self.server.attempts.begin(self.client_address[0])
        if ticket is None:
            self.form(self.path, "Try again in a minute.", HTTPStatus.TOO_MANY_REQUESTS)
            return
        username, password = data.get("username", ""), data.get("password", "")
        if self.path == "/setup":
            session = accounts.create(data.get("code", ""), username, password)
            message = "Check the setup code and use a password of at least 12 characters."
        else:
            session = accounts.login(username, password)
            message = "Username or password is incorrect."
        if not session:
            self.form(self.path, message, HTTPStatus.UNAUTHORIZED)
            return
        self.server.attempts.succeeded(ticket)
        self.respond(HTTPStatus.SEE_OTHER, location="/", cookies=(
            cookie(SESSION_COOKIE, session, SESSION_AGE), cookie(FORM_COOKIE, "", 0)
        ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "reset-account", "certificate-fingerprint", "rotate-certificate"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        host = normalize_host(os.environ.get("REX_DASHBOARD_HOST", ""))
        appdata = DATA.lstat()
        if (not stat.S_ISDIR(appdata.st_mode) or appdata.st_uid != os.getuid()
                or appdata.st_gid != os.getgid() or stat.S_IMODE(appdata.st_mode) != 0o700
                or subprocess.run(("mountpoint", "-q", DATA)).returncode
                or os.statvfs(DATA).f_flag & os.ST_RDONLY):
            raise ValueError("Mount dashboard appdata read/write with mode 0700 and owner 1001:1001")
        accounts = Accounts(DATA)
        if args.command == "reset-account":
            print(f"Dashboard setup code: {accounts.reset()}", flush=True)
            return 0
        context, cert = certificates(host, rotate=args.command == "rotate-certificate")
        if args.command != "serve":
            print(openssl("x509", "-in", cert, "-noout", "-sha256", "-fingerprint").strip())
            return 0
        with Dashboard(("0.0.0.0", 8443), context, host, accounts) as server:
            code = accounts.initialize()
            if code:
                print(f"Dashboard setup code: {code}", flush=True)
            server.serve_forever()
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        print("Rex dashboard could not complete the requested operation. Check appdata, hostname, and TLS files.",
              file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())

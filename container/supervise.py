import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid


IDENTITY = Path("/var/lib/rex-ssh")
AUTH = Path("/run/rex-auth")
BREW_HOME = Path("/home/linuxbrew")
BREW_BIN = BREW_HOME / ".linuxbrew" / "bin"
CODEX_BIN = BREW_BIN / "codex"
SOCKET = Path("/run/rex/server.sock")
SSHD = ("/usr/sbin/sshd", "-f", "/etc/ssh/sshd_config.rex")
TAILSCALE_KEY = Path("/run/rex-secrets/tailscale.key")
TAILSCALE_STATES = ("disabled", "needs_login", "running", "starting")
TAILSCALE_FATAL_ERRORS = (
    "tailscale_invalid_key_mount", "tailscale_key_unreadable", "tailscale_credentials", "tailscale_dns_settings",
)
TAILSCALE_RETRY_INITIAL = 2
TAILSCALE_RETRY_MAX = 60
DASHBOARD_DATA = Path("/var/lib/rex-dashboard")
DASHBOARD_RUN = Path("/run/rex-dashboard")
DASHBOARD_SCRIPT = "/usr/local/lib/rex-unraid/dashboard.py"
STOP_GRACE_SECONDS = 20
stop_requested = False


def request_stop(_signum, _frame):
    global stop_requested
    stop_requested = True


def require_mount(path):
    if subprocess.run(("mountpoint", "-q", str(path))).returncode:
        raise RuntimeError(f"Mount {path} before starting the container.")


def require_ownership(path, uid, forbidden_mode, *, directory=False):
    details = path.lstat()
    is_expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not is_expected_type(details.st_mode)
        or details.st_uid != uid
        or details.st_mode & forbidden_mode
    ):
        raise RuntimeError(f"Check the type, owner, and permissions of {path}.")


def prepare_identity():
    machine_id_file = IDENTITY / "machine-id"
    host_key = IDENTITY / "ssh_host_ed25519_key"
    with tempfile.TemporaryDirectory(dir=IDENTITY) as staging:
        staging = Path(staging)
        if not machine_id_file.exists():
            new_id = staging / "machine-id"
            new_id.write_text(uuid.uuid4().hex + "\n", encoding="ascii")
            new_id.replace(machine_id_file)
        if not host_key.exists():
            new_key = staging / host_key.name
            subprocess.run(
                ("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rex-unraid", "-f", new_key),
                check=True,
            )
            new_key.replace(host_key)

    require_ownership(machine_id_file, 0, 0o077)
    require_ownership(host_key, 0, 0o077)
    machine_id = machine_id_file.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", machine_id) or machine_id == "0" * 32:
        raise RuntimeError(f"{machine_id_file} must contain a valid machine ID.")
    Path("/etc/machine-id").write_text(machine_id + "\n", encoding="ascii")
    os.chmod("/etc/machine-id", 0o444)
    subprocess.run(("ssh-keygen", "-lf", host_key), check=True)


def stop_children(children):
    for _, child in children:
        if child.poll() is None:
            child.terminate()

    deadline = time.monotonic() + STOP_GRACE_SECONDS
    for name, child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            print(f"{name} exceeded the shutdown grace period.", file=sys.stderr, flush=True)
            child.kill()
            child.wait()


def codex_available():
    return os.access(CODEX_BIN, os.X_OK) and CODEX_BIN.is_file()


def report_codex_install_failure(reason):
    print(
        f"rex-unraid: Codex: {reason} "
        "Run `brew install --cask codex` in a Rex terminal to retry, "
        "or `brew reinstall --cask codex` to repair an existing cask.",
        file=sys.stderr,
        flush=True,
    )


def kill_codex_install_group(child):
    # Timeout can exit after Brew handles TERM while other group members keep running.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def start_codex_install(account, rex_env):
    try:
        if codex_available():
            return None
        if CODEX_BIN.exists() or CODEX_BIN.is_symlink():
            report_codex_install_failure(f"Resolve the unusable path at {CODEX_BIN} before retrying.")
            return None
        return subprocess.Popen(
            ("/usr/bin/timeout", "--kill-after=5s", "300s", str(BREW_BIN / "brew"),
             "install", "--cask", "codex"),
            env={
                **rex_env,
                "PATH": f"{BREW_BIN}:{os.defpath}",
                "HOMEBREW_NO_AUTO_UPDATE": "1",
                "HOMEBREW_NO_ANALYTICS": "1",
                "HOMEBREW_NO_INSTALL_CLEANUP": "1",
            },
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            umask=0o022,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        report_codex_install_failure(f"Could not start the Homebrew install: {error}.")
        return None


def sshd_command():
    enabled = os.environ.get("REX_SSH_SHELL_ENABLED", "0")
    if enabled == "1":
        return (
            *SSHD,
            "-o", "MaxSessions=10",
            "-o", f"PermitOpen=[{SOCKET}]:* localhost:* 127.0.0.1:* [::1]:*",
            "-o", "Subsystem=sftp internal-sftp",
        )
    if enabled != "0":
        print("rex-unraid: REX_SSH_SHELL_ENABLED must be 0 or 1. Using Rex-only SSH.",
              file=sys.stderr, flush=True)
    return SSHD


def tailscale_error_event(message, fallback):
    if isinstance(message, str):
        message = message.lower()
        if "https certificates are off" in message or "magicdns is off" in message:
            return "tailscale_dns_settings"
        key = r"(?:auth(?:entication)?[ -]?key|api key|node key|machine key)"
        if (re.search(r"\binvalid key: (?:unable to validate )?api key\b", message)
                or re.search(rf"\b(?:invalid|expired|revoked) {key}\b", message)
                or re.search(rf"\b{key} (?:is |has (?:been )?|was )?"
                             r"(?:invalid|expired|revoked|not valid|not found|already (?:been )?used)\b", message)):
            return "tailscale_credentials"
        if "context deadline exceeded" in message:
            return "tailscale_enable_timeout"
    return fallback


def enable_tailscale(account, rex_env, stopping, events):
    def report(message, *codes):
        current = list(codes)
        if current != events or not current:
            events[:] = current
            print(f"rex-unraid: Tailscale: {message}", file=sys.stderr, flush=True)

    def call(*args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        return subprocess.run(
            ("/usr/local/bin/rex", "-S", str(SOCKET), "--autostart=false",
             "--timeout", "2s", "server", *args),
            env=rex_env, user=account.pw_uid, group=account.pw_gid, extra_groups=[],
            stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, timeout=3,
        )

    def enable(*args, stdin=subprocess.DEVNULL):
        try:
            result = call(*args, stdin=stdin, stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            return "tailscale_enable_timeout"
        except OSError:
            return "tailscale_enable_failed"
        if result.returncode:
            return tailscale_error_event(result.stderr.decode(errors="replace"), "tailscale_enable_failed")
        return None

    def start(key_path):
        args = ("tailscale", "on", "--hostname", hostname)
        if key_path is None:
            return enable(*args)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(TAILSCALE_KEY, flags), "rb") as key:
                details = os.fstat(key.fileno())
                if (not stat.S_ISREG(details.st_mode) or details.st_uid != 0
                        or stat.S_IMODE(details.st_mode) != 0o400
                        or not 0 < details.st_size <= 4096
                        or not os.fstatvfs(key.fileno()).f_flag & os.ST_RDONLY):
                    return "tailscale_invalid_key_mount"
                return enable(*args, "--auth-key-file", "-", stdin=key)
        except OSError:
            return "tailscale_key_unreadable"

    def read_status():
        try:
            result = call("status", "--json")
            if result.returncode == 0:
                status = json.loads(result.stdout)["tailscale"]
                if status["state"] in TAILSCALE_STATES:
                    return status
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            pass
        return {}

    enabled = os.environ.get("REX_TAILSCALE_ENABLED", "0")
    if enabled != "1":
        report("REX_TAILSCALE_ENABLED must be 0 or 1.", "tailscale_invalid_enabled")
        return
    hostname = os.environ.get("REX_TAILSCALE_HOSTNAME", "rex")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", hostname):
        report("REX_TAILSCALE_HOSTNAME must be one DNS label.", "tailscale_invalid_hostname")
        return
    key_path = os.environ.get("REX_TAILSCALE_AUTH_KEY_FILE")
    if key_path is not None and key_path != str(TAILSCALE_KEY):
        report(f"REX_TAILSCALE_AUTH_KEY_FILE must be {TAILSCALE_KEY}.", "tailscale_invalid_key_path")
        return

    delay = TAILSCALE_RETRY_INITIAL
    was_running = False
    while not stopping.is_set():
        status = read_status()
        if stopping.is_set():
            return
        state = status.get("state")
        if state == "running":
            if not was_running or events:
                report("Running.")
            was_running = True
            key_path = None  # A one-time enrollment key may already have been consumed.
            delay = TAILSCALE_RETRY_INITIAL
            stopping.wait(15)
            continue
        was_running = False

        issue = status.get("error")
        event = tailscale_error_event(issue, "tailscale_error") if issue else None
        if state == "disabled" and event not in TAILSCALE_FATAL_ERRORS:
            event = start(key_path) or event
        if event in TAILSCALE_FATAL_ERRORS:
            report(f"Automatic reconnect stopped. Check the configuration or sign-in ({event}).", event)
            return

        if state in ("starting", "needs_login"):
            # Rex already has a node running. Keep its enrollment or network recovery in progress.
            if status.get("auth_url"):
                report("Browser sign-in is required. Get the link from Rex status in the container console.",
                       "tailscale_pending")
            elif event:
                report(f"Waiting for Tailscale to recover ({event}).", event)
            else:
                events.clear()
            stopping.wait(5)
            continue

        if state is None:
            event = "tailscale_status_failed"
        if event:
            report(f"Will retry ({event}).", event, "tailscale_retrying")
        elif delay > TAILSCALE_RETRY_INITIAL:
            report("The listener is still disabled. Will retry.", "tailscale_retrying")
        stopping.wait(delay)
        delay = min(delay * 2, TAILSCALE_RETRY_MAX)


def dashboard_snapshot(account, rex_env, events):
    snapshot = {
        "observed_at": time.time(),
        "rex_state": "unavailable",
        "tailscale_state": "unavailable",
        "events": list(events),
    }
    try:
        response = subprocess.run(
            ("/usr/local/bin/rex", "-S", str(SOCKET), "--autostart=false",
             "--timeout", "1500ms", "server", "status", "--json"),
            env=rex_env, user=account.pw_uid, group=account.pw_gid, extra_groups=[],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=2, check=True,
        )
        status = json.loads(response.stdout)
        if not isinstance(status, dict) or not isinstance(status.get("rex_version"), str):
            raise ValueError("Invalid Rex status")
        snapshot["rex_state"] = "ready"
        tailscale = status.get("tailscale")
        if isinstance(tailscale, dict):
            tail_state = tailscale.get("state")
            if tail_state in TAILSCALE_STATES:
                snapshot["tailscale_state"] = tail_state
            if tail_state == "running":
                snapshot["events"] = [event for event in snapshot["events"] if not event.startswith("tailscale_")]
            if tailscale.get("error"):
                snapshot["events"].append(tailscale_error_event(tailscale["error"], "tailscale_error"))
            if tail_state == "needs_login":
                if tailscale.get("auth_url"):
                    snapshot["events"].append("tailscale_pending")
                else:
                    snapshot["tailscale_state"] = "starting"
            name = tailscale.get("dns_name")
            if tail_state == "running" and isinstance(name, str):
                name = name.removesuffix(".").lower()
                label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                if len(name) <= 253 and re.fullmatch(rf"(?:{label}\.)+ts\.net", name):
                    snapshot["tailnet_url"] = f"https://{name}"
    except (OSError, ValueError, subprocess.SubprocessError):
        snapshot["events"].append("rex_unavailable")
    snapshot["events"] = list(dict.fromkeys(snapshot["events"]))[-20:]
    return snapshot


def run_dashboard(account, rex_env, stopping, events):
    child = None
    try:
        if os.environ["REX_DASHBOARD_ENABLED"] != "1":
            raise RuntimeError("REX_DASHBOARD_ENABLED must be 0 or 1.")
        service = pwd.getpwnam("rexdashboard")
        require_mount(DASHBOARD_DATA)
        require_ownership(DASHBOARD_DATA, service.pw_uid, 0o077, directory=True)
        appdata = DASHBOARD_DATA.stat()
        if (appdata.st_gid != service.pw_gid or stat.S_IMODE(appdata.st_mode) != 0o700
                or os.statvfs(DASHBOARD_DATA).f_flag & os.ST_RDONLY):
            raise RuntimeError("Dashboard appdata must be writable by 1001:1001 with mode 0700.")
        DASHBOARD_RUN.mkdir(mode=0o750, exist_ok=True)
        os.chown(DASHBOARD_RUN, 0, service.pw_gid)
        DASHBOARD_RUN.chmod(0o750)
        address = os.environ.get("REX_DASHBOARD_HOST", "")
        if stopping.is_set():
            return
        child = subprocess.Popen(
            (sys.executable, "-u", DASHBOARD_SCRIPT, "serve"),
            env={"PATH": os.defpath, "HOME": str(DASHBOARD_DATA), "REX_DASHBOARD_HOST": address},
            user=service.pw_uid, group=service.pw_gid, extra_groups=[], umask=0o077,
            stdin=subprocess.DEVNULL,
        )
        while not stopping.is_set():
            exit_code = child.poll()
            if exit_code is not None:
                raise RuntimeError(f"Dashboard exited with status {exit_code}.")
            snapshot = dashboard_snapshot(account, rex_env, events)
            with tempfile.NamedTemporaryFile(dir=DASHBOARD_RUN, delete=False) as output:
                staging = Path(output.name)
                try:
                    os.fchown(output.fileno(), 0, service.pw_gid)
                    os.fchmod(output.fileno(), 0o640)
                    output.write(json.dumps(snapshot).encode("utf-8"))
                    output.flush()
                    staging.replace(DASHBOARD_RUN / "status.json")
                finally:
                    staging.unlink(missing_ok=True)
            stopping.wait(5)
    except (KeyError, OSError, RuntimeError) as error:
        print(f"rex-unraid: Dashboard: {error}", file=sys.stderr, flush=True)
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def supervise(account, home, sshd_args):
    rex_env = {
        **os.environ,
        "HOME": str(home),
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "SHELL": account.pw_shell,
    }
    children = []
    stopping = threading.Event()
    events = []
    dashboard = None
    codex_install = None
    try:
        if stop_requested:
            return 0
        rex = subprocess.Popen(
            (
                "/usr/local/bin/rex", "server", "run",
                "--listen", str(SOCKET),
                "--state-dir", str(home / ".local/state/rex"),
                "--socket-mode", "0600",
                "--log-format", "text",
            ),
            env=rex_env,
            cwd="/workspace",
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            umask=0o022,
        )
        children.append(("Rex", rex))
        if stop_requested:
            return 0
        sshd = subprocess.Popen((*sshd_args, "-D", "-e"), umask=0o022)
        children.append(("OpenSSH", sshd))
        if not stop_requested:
            codex_install = start_codex_install(account, rex_env)
        if os.environ.get("REX_TAILSCALE_ENABLED", "0") != "0":
            threading.Thread(target=enable_tailscale, args=(account, rex_env, stopping, events),
                             daemon=True).start()
        if os.environ.get("REX_DASHBOARD_ENABLED", "0") != "0":
            dashboard = threading.Thread(target=run_dashboard, args=(account, rex_env, stopping, events),
                                         daemon=True)
            dashboard.start()

        while not stop_requested:
            for name, child in children:
                status = child.poll()
                if status is not None:
                    if stop_requested:
                        return 0
                    print(f"{name} exited unexpectedly with status {status}.", file=sys.stderr, flush=True)
                    return 1
            if codex_install is not None and (status := codex_install.poll()) is not None:
                if status:
                    kill_codex_install_group(codex_install)
                    report_codex_install_failure(f"Homebrew install exited with status {status}.")
                elif not codex_available():
                    report_codex_install_failure(f"Homebrew finished without a usable {CODEX_BIN}.")
                codex_install = None
            time.sleep(0.2)
        return 0
    finally:
        stopping.set()
        if codex_install is not None:
            children.append(("Codex installer", codex_install))
        stop_children(children)
        if codex_install is not None:
            kill_codex_install_group(codex_install)
        if dashboard is not None:
            dashboard.join(timeout=4)


def main():
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    os.umask(0o077)
    account = pwd.getpwnam("rexuser")
    home = Path(account.pw_dir)
    for path in (home, IDENTITY, AUTH, BREW_HOME):
        require_mount(path)
    require_ownership(home, account.pw_uid, 0o022, directory=True)
    require_ownership(BREW_HOME, account.pw_uid, 0o022, directory=True)
    require_ownership(IDENTITY, 0, 0o077, directory=True)
    require_ownership(AUTH, 0, 0o022, directory=True)
    authorized_keys = AUTH / "authorized_keys"
    require_ownership(authorized_keys, 0, 0o022)
    if authorized_keys.stat().st_size == 0:
        raise RuntimeError(f"Add client public keys to {authorized_keys}.")

    with (IDENTITY / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Another container is using {IDENTITY}.") from error

        subprocess.run(
            ("/usr/local/lib/rex-unraid/init-homebrew",),
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            umask=0o022,
            check=True,
        )
        prepare_identity()
        Path("/run/sshd").mkdir(mode=0o755, exist_ok=True)
        SOCKET.parent.mkdir(mode=0o700, exist_ok=True)
        os.chown(SOCKET.parent, account.pw_uid, account.pw_gid)
        SOCKET.unlink(missing_ok=True)
        sshd_args = sshd_command()
        subprocess.run((*sshd_args, "-t"), check=True)
        return supervise(account, home, sshd_args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"rex-unraid: {error}", file=sys.stderr)
        sys.exit(1)

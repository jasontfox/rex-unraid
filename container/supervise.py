from collections import deque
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
SOCKET = Path("/run/rex/server.sock")
SSHD = ("/usr/sbin/sshd", "-f", "/etc/ssh/sshd_config.rex")
TAILSCALE_KEY = Path("/run/rex-secrets/tailscale.key")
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


def enable_tailscale(account, rex_env, stopping, events):
    def report(message, event=None):
        print(f"rex-unraid: Tailscale: {message}", file=sys.stderr, flush=True)
        if event is not None:
            events.append(event)

    def call(*args, stdin=subprocess.DEVNULL):
        return subprocess.run(
            ("/usr/local/bin/rex", "-S", str(SOCKET), "--autostart=false",
             "--timeout", "2s", "server", *args),
            env=rex_env, user=account.pw_uid, group=account.pw_gid, extra_groups=[],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3,
        )

    enabled = os.environ.get("REX_TAILSCALE_ENABLED", "0")
    if enabled != "1":
        report("REX_TAILSCALE_ENABLED must be 0 or 1.", "tailscale_config_error")
        return
    hostname = os.environ.get("REX_TAILSCALE_HOSTNAME", "rex")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", hostname):
        report("REX_TAILSCALE_HOSTNAME must be one DNS label.", "tailscale_config_error")
        return
    key_path = os.environ.get("REX_TAILSCALE_AUTH_KEY_FILE")
    if key_path is not None and key_path != str(TAILSCALE_KEY):
        report(f"REX_TAILSCALE_AUTH_KEY_FILE must be {TAILSCALE_KEY}.", "tailscale_config_error")
        return

    readiness_deadline = time.monotonic() + 30
    try:
        while not stopping.is_set() and time.monotonic() < readiness_deadline:
            if call("status").returncode == 0:
                break
            stopping.wait(0.5)
        else:
            if not stopping.is_set():
                report("Rex was not ready before the enrollment deadline.", "tailscale_enable_failed")
            return
        if stopping.is_set():
            return

        args = ("tailscale", "on", "--hostname", hostname)
        if key_path is None:
            result = call(*args)
        else:
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(TAILSCALE_KEY, flags), "rb") as key:
                    details = os.fstat(key.fileno())
                    if (not stat.S_ISREG(details.st_mode) or details.st_uid != 0
                            or stat.S_IMODE(details.st_mode) != 0o400
                            or not 0 < details.st_size <= 4096
                            or not os.fstatvfs(key.fileno()).f_flag & os.ST_RDONLY):
                        report("Mount a nonempty, root-owned mode 0400 key file read-only.", "tailscale_config_error")
                        return
                    result = call(*args, "--auth-key-file", "-", stdin=key)
            except OSError:
                report("Cannot open the configured key file. Check the read-only mount.", "tailscale_config_error")
                return

        if result.returncode:
            report("Enable failed. Check Rex status from the container console.", "tailscale_enable_failed")
            return

        status_deadline = time.monotonic() + 30
        while not stopping.is_set() and time.monotonic() < status_deadline:
            result = call("status", "--json")
            if result.returncode == 0:
                status = json.loads(result.stdout)["tailscale"]
                if status["state"] == "running":
                    report("Running.")
                    return
                if status.get("error"):
                    report("Enrollment failed. Check Rex status and the configured key.", "tailscale_error")
                    return
                if key_path is None and status.get("auth_url"):
                    report("Browser sign-in is required. Get the link from Rex status in the container console.")
                    return
            stopping.wait(1)
        if not stopping.is_set():
            report("Enrollment is pending. Check Rex status from the container console.")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        report("Could not complete the enable or status check. Check Rex status from the container console.",
               "tailscale_enable_failed")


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
            if tail_state in ("disabled", "needs_login", "running", "starting"):
                snapshot["tailscale_state"] = tail_state
            if tailscale.get("error"):
                snapshot["events"].append("tailscale_error")
            if tail_state == "needs_login":
                snapshot["events"].append("tailscale_pending")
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
    events = deque(maxlen=16)
    dashboard = None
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
            time.sleep(0.2)
        return 0
    finally:
        stopping.set()
        stop_children(children)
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

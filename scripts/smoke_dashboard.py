#!/usr/bin/env python3
"""Check opt-in HTTPS startup on the exact image from the core smoke suite."""

import argparse
import http.client
from pathlib import Path
import re
import ssl
import subprocess
import tempfile
import time

import smoke_test


def request(port, context, path):
    connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=3, context=context)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.getheader("Location"), response.read(8192)
    finally:
        connection.close()


def verify_https(port, cert, deadline):
    while time.monotonic() < deadline:
        try:
            context = ssl.create_default_context(cafile=str(cert))
            status, location, body = request(port, context, "/")
        except (OSError, http.client.HTTPException):
            time.sleep(0.5)
            continue
        if status != 303 or location != "/setup" or b"<dt>Rex</dt>" in body:
            raise RuntimeError("Unauthenticated request did not redirect to setup")
        status, _, body = request(port, context, "/setup")
        if status != 200 or b'name="code"' not in body or b"<dt>Rex</dt>" in body:
            raise RuntimeError("Dashboard setup was unavailable or displayed diagnostics")
        return
    raise RuntimeError("Dashboard trusted HTTPS did not become ready")


def check(image):
    with tempfile.TemporaryDirectory(prefix="rex-dashboard-smoke-") as directory:
        folder = Path(directory)
        folder.chmod(0o755)
        smoke_test.DIAGNOSTICS = folder
        smoke = smoke_test.Smoke(folder, image, [])
        smoke.image_id = image
        appdata = folder / "dashboard"
        try:
            smoke_test.run("sudo", "install", "-d", "-o", "1001", "-g", "1001",
                           "-m", "0700", str(appdata))
            smoke.start((
                "--publish", "127.0.0.1::8443", "--env", "REX_DASHBOARD_ENABLED=1",
                "--env", "REX_DASHBOARD_HOST=127.0.0.1",
                "--mount", f"type=bind,src={appdata},dst=/var/lib/rex-dashboard",
            ))
            port = int(smoke_test.run("docker", "port", smoke.name, "8443/tcp").rsplit(":", 1)[1])
            deadline = time.monotonic() + 45
            cert = folder / "trusted-cert.pem"
            while time.monotonic() < deadline:
                try:
                    pem = ssl.get_server_certificate(("127.0.0.1", port), timeout=3)
                    cert.write_text(pem, encoding="ascii")
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("Dashboard HTTPS listener did not start")
            verify_https(port, cert, deadline)
        finally:
            if smoke.started:
                smoke_test.run("docker", "rm", "-f", smoke.name, log="cleanup.log")
            smoke_test.run("sudo", "chown", "-R", str(folder.stat().st_uid), str(folder))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Exact sha256 image ID from the core smoke suite")
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", args.image):
        parser.error("--image must be a SHA-256 image ID")
    try:
        check(args.image)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
        print("FAIL  Dashboard HTTPS startup or unauthenticated setup access", flush=True)
        return 1
    print("PASS  Dashboard HTTPS startup and unauthenticated setup redirect", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

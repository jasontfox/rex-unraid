#!/usr/bin/env python3
"""Run the current checkout's container smoke test on a Docker VM over SSH."""

import argparse
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def archive_source(archive):
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        for name in sorted(set(tracked.split(b"\0")) - {b""}):
            path = ROOT / name.decode(sys.getfilesystemencoding(), "surrogateescape")
            if path.is_symlink() or path.is_file():
                bundle.add(path, arcname=path.relative_to(ROOT), recursive=False)
    archive.seek(0)


def remote_smoke(host, build_timeout):
    ssh = ["ssh", "-o", "BatchMode=yes", "--", host]
    print(f"Preparing a temporary smoke checkout on {host}", flush=True)
    remote_dir = subprocess.check_output(
        [*ssh, "mktemp -d /tmp/rex-remote-smoke.XXXXXXXXXX"], text=True
    ).strip()
    if not re.fullmatch(r"/tmp/rex-remote-smoke\.[A-Za-z0-9]{10}", remote_dir):
        raise ValueError("SSH returned an unexpected temporary directory path")
    directory = shlex.quote(remote_dir)
    try:
        print("Uploading source from the working tree", flush=True)
        with tempfile.TemporaryFile() as archive:
            archive_source(archive)
            subprocess.run([*ssh, f"tar -xzf - -C {directory}"], stdin=archive, check=True)

        print(f"Running the container smoke test on {host}", flush=True)
        result = subprocess.run(
            [*ssh, f"cd {directory} && sudo -n true && "
             f"python3 scripts/smoke_test.py --build-timeout {build_timeout}"],
            stdin=subprocess.DEVNULL,
        )

        report_root = ROOT / "smoke-results"
        report_root.mkdir(exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="remote-", dir=report_root))
        fetched = subprocess.run(
            ["scp", "-q", "-r", "-o", "BatchMode=yes", "--",
             f"{host}:{remote_dir}/smoke-results", str(run_dir)],
            stdin=subprocess.DEVNULL,
        )
        if fetched.returncode == 0:
            print(f"Results saved to {run_dir / 'smoke-results'}", flush=True)
        else:
            print(f"Could not retrieve all smoke results into {run_dir}", file=sys.stderr)
        if result.returncode:
            print(f"Remote smoke command exited with status {result.returncode}", file=sys.stderr)
        return result.returncode or fetched.returncode
    finally:
        cleanup = shlex.join(["python3", "-c", "import shutil, sys; shutil.rmtree(sys.argv[1])",
                              remote_dir])
        if subprocess.run([*ssh, cleanup], stdin=subprocess.DEVNULL).returncode:
            print(f"Could not clean up {host}:{remote_dir}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH alias or user@host for the Docker VM")
    parser.add_argument("--build-timeout", type=int, default=1800,
                        help="Maximum Docker build time in seconds (default: 1800)")
    args = parser.parse_args()
    if args.build_timeout < 1:
        parser.error("--build-timeout must be positive")
    try:
        return remote_smoke(args.host, args.build_timeout)
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        print(f"Remote smoke test: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

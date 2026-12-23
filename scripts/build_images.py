#!/usr/bin/env python3
"""Resolve Rex releases and build the corresponding Unraid images."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

import prepare_rex_update as rex


ROOT = rex.DOCKERFILE.parent
MANIFEST = ROOT / "release.json"
ALIASES = {"stable": ("latest", "stable"), "preview": ("latest-preview", "preview")}


def resolve(path, channels=rex.CHANNELS):
    releases = {}
    for channel in channels:
        pin = rex.resolve_release(channel)
        rex.validate_download(pin["url"], pin["sha256"])
        releases[channel] = pin
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        staged = Path(staging) / path.name
        staged.write_text(json.dumps(releases, indent=2) + "\n")
        os.replace(staged, path)
    return releases


def read_manifest(path):
    releases = json.loads(path.read_text())
    if not isinstance(releases, dict) or set(releases) != set(rex.CHANNELS):
        raise ValueError("Expected a release manifest with stable and preview pins")
    for channel, pin in releases.items():
        if (not isinstance(pin, dict) or set(pin) != {"version", "commit", "url", "sha256"}
                or not all(isinstance(value, str) for value in pin.values())):
            raise ValueError(f"Malformed {channel} release pin")
        commit = rex.validate_pin(pin["version"], pin["url"], pin["sha256"], channel)
        if commit != pin["commit"] or pin["sha256"] != pin["sha256"].lower():
            raise ValueError(f"Invalid commit or digest in the {channel} release pin")
    return releases


def run(*command, **options):
    return subprocess.run(command, cwd=ROOT, **options).returncode


def smoke(image, dockerfile, labels, channel, apparmor_profile):
    report = ROOT / "smoke-results" / channel
    report.mkdir(parents=True, exist_ok=True)
    tested_id = report / "image-id"
    tested_id.unlink(missing_ok=True)
    apparmor = ("--apparmor-profile", apparmor_profile) if apparmor_profile else ()
    status = run(sys.executable, "scripts/smoke_test.py", "--dockerfile", str(dockerfile),
                 "--report-dir", str(report), "--image", image, *labels, *apparmor)
    with (report / "dashboard.log").open("w") as log:
        if not tested_id.is_file():
            print("Dashboard smoke skipped because the core suite produced no tested image ID", file=log)
            return 1
        dashboard_status = run(sys.executable, "scripts/smoke_dashboard.py", "--image",
                               tested_id.read_text().strip(), "--report-dir", str(report / "dashboard"),
                               *apparmor, stdout=log, stderr=subprocess.STDOUT)
    print((report / "dashboard.log").read_text(), end="", flush=True)
    return status or dashboard_status


def build(args):
    channels = rex.CHANNELS if args.channel == "both" else (args.channel,)
    if args.manifest.exists():
        releases = read_manifest(args.manifest)
    elif args.smoke or args.manifest != MANIFEST:
        raise ValueError(f"Release manifest missing at {args.manifest}")
    else:
        with tempfile.TemporaryDirectory() as staging:
            releases = resolve(Path(staging) / "release.json", channels)
    revision = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=ROOT, text=True).strip()
    version = args.version or subprocess.check_output(
        (sys.executable, "scripts/image_version.py"), cwd=ROOT, text=True
    ).strip()
    if not re.fullmatch(rex.STABLE_VERSION, version):
        raise ValueError("Expected a SemVer container version")
    if not re.fullmatch(r"[0-9]+\.[0-9]+|local", args.build_id) or (args.smoke and args.build_id == "local"):
        raise ValueError("Expected a build ID in run.attempt format for smoke builds")
    original = rex.DOCKERFILE.read_bytes()
    images = {}
    failed = False
    with tempfile.TemporaryDirectory() as staging:
        for channel in channels:
            pin = releases[channel]
            image = f"{args.repository}:{version}-{channel}-{args.build_id}"
            images[channel] = image
            dockerfile = Path(staging) / f"Dockerfile.{channel}"
            dockerfile.write_bytes(rex.render_dockerfile(original, pin["version"], pin["url"], pin["sha256"]))
            values = {
                "org.opencontainers.image.revision": revision,
                "org.opencontainers.image.version": version,
                "io.rex-unraid.channel": channel,
                "io.rex-unraid.version": pin["version"],
                "io.rex-unraid.sha256": pin["sha256"],
                "io.rex-unraid.build": args.build_id,
            }
            if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY"):
                values["org.opencontainers.image.source"] = (
                    f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                )
            labels = [arg for key, value in values.items() for arg in ("--label", f"{key}={value}")]
            if args.smoke:
                status = smoke(image, dockerfile, labels, channel, args.apparmor_profile)
            else:
                status = run("docker", "build", "--platform", "linux/amd64", "--file",
                             str(dockerfile), "--tag", image, *labels, ".")
            failed |= bool(status)
    if not args.smoke and not failed:
        for channel, image in images.items():
            for alias in ALIASES[channel]:
                if run("docker", "tag", image, f"{args.repository}:{alias}"):
                    return 1
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    resolve_parser = commands.add_parser("resolve", help="Validate both release archives and save their pins")
    resolve_parser.add_argument("--output", type=Path, default=MANIFEST)
    build_parser = commands.add_parser("build", help="Build images from saved or current release pins")
    build_parser.add_argument("--manifest", type=Path, default=MANIFEST)
    build_parser.add_argument("--channel", choices=(*rex.CHANNELS, "both"), default="both")
    build_parser.add_argument("--repository", default="rex-unraid")
    build_parser.add_argument("--version")
    build_parser.add_argument("--build-id", default="local")
    build_parser.add_argument("--smoke", action="store_true")
    build_parser.add_argument("--apparmor-profile")
    args = parser.parse_args()
    try:
        if args.command == "resolve":
            resolve(args.output)
            return 0
        return build(args)
    except (EOFError, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Cannot {args.command} Rex images: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

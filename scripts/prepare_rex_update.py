#!/usr/bin/env python3
"""Validate an upstream Rex release archive and update its Dockerfile pin."""

import argparse
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
SUPERLOGICAL = "https://blob.superlogical.com"
PREVIEW_METADATA_URL = f"{SUPERLOGICAL}/api/releases/rex/preview"
ARCHIVE_NAME = "rex-linux-amd64.tar.gz"
CHANNELS = ("stable", "preview")
RELEASE_URL = re.compile(
    rf"{re.escape(SUPERLOGICAL)}/download/rex/(?P<channel>stable|preview)/"
    rf"(?P<commit>[0-9a-f]{{40}})/{re.escape(ARCHIVE_NAME)}"
)
NUMBER = r"(?:0|[1-9][0-9]*)"
STABLE_VERSION = rf"{NUMBER}(?:\.{NUMBER}){{2}}"
VERSIONS = {"stable": STABLE_VERSION, "preview": rf"{STABLE_VERSION}-preview\.{NUMBER}"}
ARCHIVE_PIN = re.compile(
    r"^(ADD --checksum=sha256:)[0-9a-f]{64}"
    r"([ \t]+\\\r?\n[ \t]+)https://[^ \t\r\n]+([ \t]+/rex\.tar\.gz[ \t]*\r?)$",
    re.MULTILINE,
)
VERSION_CHECK = re.compile(
    r'^([ \t]+test "\$version" = )[^ \t;\r\n]+(;[ \t]+\\[ \t]*\r?)$',
    re.MULTILINE,
)
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_METADATA_BYTES = 64 * 1024
IO_TIMEOUT = 10
DOWNLOAD_TIMEOUT = 120


class ReleaseRedirect(HTTPRedirectHandler):
    """Allow delegation to matching blob storage only for a specified archive URL."""

    def __init__(self, release_url=None):
        self.release_url = release_url
        self.storage_path = (
            urlsplit(release_url).path.replace("/download/", "/releases/", 1) if release_url else None
        )

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        query = parse_qs(target.query)
        official = target.netloc == "dl.superlogical.com" and not target.query
        delegated = (
            re.fullmatch(r"[a-z0-9]+\.private\.blob\.vercel-storage\.com", target.netloc)
            and query.get("vercel-blob-delegation")
            and query.get("vercel-blob-signature")
        )
        if (
            req.full_url != self.release_url
            or target.scheme != "https"
            or target.path != self.storage_path
            or target.fragment
            or not (official or delegated)
        ):
            raise ValueError("Unexpected redirect from Superlogical")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_release(channel):
    if channel not in CHANNELS:
        raise ValueError(f"Unknown Rex release channel: {channel}")
    metadata_url = f"{SUPERLOGICAL}/api/releases/rex/{channel}"
    try:
        opener = build_opener(ReleaseRedirect())
        with opener.open(metadata_url, timeout=IO_TIMEOUT) as response:
            data = response.read(MAX_METADATA_BYTES + 1)
    except (OSError, HTTPException):
        raise ValueError(f"Could not retrieve Superlogical's {channel} release metadata") from None
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError(f"Superlogical's {channel} release metadata exceeds the size limit")
    try:
        release = json.loads(data)
        archive, = (entry for entry in release["artifacts"] if entry["filename"] == ARCHIVE_NAME)
        version, commit, digest = release["version"], release["commit"], archive["sha256"]
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"Expected {channel} release metadata with one Linux amd64 archive") from None
    if not all(isinstance(value, str) for value in (version, commit, digest)):
        raise ValueError(f"Expected a version, commit, and SHA-256 in the {channel} release metadata")
    url = f"{SUPERLOGICAL}/download/rex/{channel}/{commit}/{ARCHIVE_NAME}"
    if (
        release.get("channel", channel) != channel
        or release.get("product", "rex") != "rex"
        or archive.get("downloadUrl", url) != url
        or archive.get("os", "linux") != "linux"
        or archive.get("arch", "amd64") != "amd64"
    ):
        raise ValueError(f"Unexpected {channel} release metadata")
    validate_pin(version, url, digest, channel)
    return {"version": version, "commit": commit, "url": url, "sha256": digest.lower()}


def latest_release(channel="preview"):
    release = resolve_release(channel)
    return release["version"], release["url"], release["sha256"]


def download(url, output, expected_digest):
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    digest = hashlib.sha256()
    size = 0
    try:
        opener = build_opener(ReleaseRedirect(url))
        with opener.open(url, timeout=IO_TIMEOUT) as response:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(128 * 1024)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise ValueError("Rex archive exceeds the download size limit")
                digest.update(chunk)
                output.write(chunk)
    except HTTPError as error:
        raise ValueError(f"Upstream archive download failed (HTTP {error.code})") from None
    except TimeoutError:
        raise ValueError("Upstream archive download timed out") from None
    except URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise ValueError("Upstream archive download timed out") from None
        raise ValueError("Could not download the upstream archive") from None
    except HTTPException:
        raise ValueError("The upstream archive download was interrupted") from None
    if digest.hexdigest() != expected_digest:
        raise ValueError("Rex archive SHA-256 does not match the expected digest")


def validate_archive(source):
    source.seek(0)
    allowed = {"rex", "rex-net-pair", "rex-net-tailscale"}
    seen = set()
    total_size = 0
    with tarfile.open(fileobj=source, mode="r|gz") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            total_size += member.size
            if (name not in allowed or name in seen or not member.isfile()
                    or member.size < 64 or total_size > MAX_ARCHIVE_BYTES):
                raise ValueError("Expected a single regular rex executable and only known optional helpers")
            seen.add(name)
            with archive.extractfile(member) as binary:
                header = binary.read(64)
            # ELF64, little endian, System V or Linux ABI, and an x86-64 program.
            if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
                    or header[7] not in (0, 3)):
                raise ValueError(f"{name} is not a Linux-compatible amd64 ELF")
            kind, machine, version = struct.unpack_from("<HHI", header, 16)
            if kind not in (2, 3) or machine != 62 or version != 1:
                raise ValueError(f"{name} is not a Linux-compatible amd64 ELF")
    if "rex" not in seen:
        raise ValueError("Expected a single regular rex executable in the archive")


def validate_pin(version, url, digest, channel=None):
    release = RELEASE_URL.fullmatch(url)
    if release is None or (channel is not None and release["channel"] != channel):
        raise ValueError("Expected a commit-addressed Superlogical Linux amd64 archive URL")
    if not re.fullmatch(VERSIONS[release["channel"]], version):
        raise ValueError(f"Invalid Rex version for the {release['channel']} channel")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("Expected a bare 64-character SHA-256 digest")
    return release["commit"]


def validate_download(url, digest):
    with tempfile.TemporaryFile() as archive:
        download(url, archive, digest.lower())
        validate_archive(archive)


def render_dockerfile(original, version, url, digest):
    digest = digest.lower()
    text = original.decode("utf-8")
    revised, pins = ARCHIVE_PIN.subn(
        lambda match: f"{match[1]}{digest}{match[2]}{url}{match[3]}", text
    )
    revised, versions = VERSION_CHECK.subn(
        lambda match: f"{match[1]}{version}{match[2]}", revised
    )
    if (pins, versions) != (1, 1):
        raise ValueError("Expected exactly one Rex archive pin and version assertion in the Dockerfile")

    return revised.encode("utf-8")


def prepare(dockerfile, version, url, digest):
    commit = validate_pin(version, url, digest)
    metadata = dockerfile.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("The Dockerfile must be a regular file")
    original = dockerfile.read_bytes()
    updated = render_dockerfile(original, version, url, digest)
    validate_download(url, digest)
    if updated == original:
        if dockerfile.read_bytes() != original:
            raise ValueError("Dockerfile changed during validation. Retry with the latest file.")
        return commit, False

    with tempfile.TemporaryDirectory(dir=dockerfile.parent) as staging:
        staged = Path(staging) / dockerfile.name
        staged.write_bytes(updated)
        staged.chmod(stat.S_IMODE(metadata.st_mode))
        # The directory's inode stays fixed when the Dockerfile is replaced.
        directory = os.open(dockerfile.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if dockerfile.read_bytes() != original:
                raise ValueError("Dockerfile changed during validation. Retry with the latest file.")
            os.replace(staged, dockerfile)
        finally:
            os.close(directory)
    return commit, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latest", action="store_true", help="Use Superlogical's latest Linux amd64 release")
    parser.add_argument("--channel", choices=CHANNELS, help="Rex release channel (preview by default with --latest)")
    parser.add_argument("--version", help="Expected Rex version")
    parser.add_argument("--url", help="Commit-addressed Superlogical Linux amd64 release archive")
    parser.add_argument("--sha256", help="Expected archive SHA-256 from a trusted source")
    args = parser.parse_args()
    explicit = (args.version, args.url, args.sha256)
    if args.latest and any(value is not None for value in explicit):
        parser.error("--latest cannot be combined with --version, --url, or --sha256")
    if not args.latest and None in explicit:
        parser.error("provide --latest or all of --version, --url, and --sha256")
    try:
        version, url, digest = latest_release(args.channel or "preview") if args.latest else explicit
        validate_pin(version, url, digest, args.channel)
        commit, updated = prepare(DOCKERFILE, version, url, digest)
    except (EOFError, OSError, ValueError, tarfile.TarError) as error:
        print(f"Cannot prepare the Rex update: {error}", file=sys.stderr)
        return 1
    print(f"{'Updated Dockerfile to' if updated else 'Verified existing pin for'} Rex {version} ({commit})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

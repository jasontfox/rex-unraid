"""Offline tests for the Rex release pin helper."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import struct
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request

import prepare_rex_update as update


OLD_COMMIT = "a" * 40
NEW_COMMIT = "b" * 40
PREFIX = "https://blob.superlogical.com/download/rex/preview/"
OLD_URL = f"{PREFIX}{OLD_COMMIT}/rex-linux-amd64.tar.gz"
NEW_URL = f"{PREFIX}{NEW_COMMIT}/rex-linux-amd64.tar.gz"
OLD_DIGEST = "1" * 64
NEW_VERSION = "0.1.0-preview.25"
PIN = f"ADD --checksum=sha256:{OLD_DIGEST} \\\n    {OLD_URL} /rex.tar.gz\n"
ASSERTION = '    test "$version" = 0.1.0-preview.24; \\\n'
DOCKERFILE = (
    "# syntax=docker/dockerfile:1\n"
    "FROM scratch AS releases\n"
    f"{PIN}"
    "FROM releases\n"
    "RUN set -eu; \\\n"
    f"{ASSERTION}"
    "    rex terminfo show\n"
).encode()


def fixture_archive(machine=62, duplicate=False, helper=None):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHI", header, 16, 2, machine, 1)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        member = tarfile.TarInfo("rex")
        member.mode = 0o755
        member.size = len(header)
        archive.addfile(member, io.BytesIO(header))
        if duplicate:
            archive.addfile(member, io.BytesIO(header))
        if helper:
            member.name = helper
            archive.addfile(member, io.BytesIO(header))
    return output.getvalue()


class PrepareTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(directory) / "Dockerfile"
        self.file.write_bytes(DOCKERFILE)
        self.data = fixture_archive()
        self.digest = hashlib.sha256(self.data).hexdigest()
        opener = self.enterContext(patch.object(update, "build_opener"))
        self.open = opener.return_value.open
        self.open.side_effect = lambda *_args, **_kwargs: io.BytesIO(self.data)

    def prepare(self, version=NEW_VERSION, url=NEW_URL, digest=None):
        return update.prepare(self.file, version, url, self.digest if digest is None else digest)

    def run_cli(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(update, "DOCKERFILE", self.file), patch.object(sys, "argv", ["prepare", *args]):
            with redirect_stdout(output), redirect_stderr(errors):
                status = update.main()
        return status, output.getvalue(), errors.getvalue()

    def assert_rejected(self, message, **parameters):
        before = self.file.read_bytes()
        with self.assertRaisesRegex(ValueError, message):
            self.prepare(**parameters)
        self.assertEqual(self.file.read_bytes(), before)

    def test_updates_pin_and_version_preserving_layout_and_mode(self):
        original = DOCKERFILE.replace(b"\n", b"\r\n")
        self.file.write_bytes(original)
        self.file.chmod(0o640)
        self.assertEqual(self.prepare(digest=self.digest.upper()), (NEW_COMMIT, True))
        expected = (
            original.replace(OLD_DIGEST.encode(), self.digest.encode())
            .replace(OLD_URL.encode(), NEW_URL.encode())
            .replace(b"0.1.0-preview.24", NEW_VERSION.encode())
        )
        self.assertEqual(self.file.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o640)
        # Preserve the source shape used by the matching-client smoke test.
        smoke_pattern = r"ADD --checksum=sha256:([a-f0-9]+)\s+\\\s+(https://[^ ]+) /rex.tar.gz"
        self.assertEqual(re.search(smoke_pattern, expected.decode()).groups(), (self.digest, NEW_URL))

    def test_repeating_the_same_pin_does_not_replace_the_file(self):
        self.prepare()
        metadata = self.file.stat()
        self.assertEqual(self.prepare(), (NEW_COMMIT, False))
        self.assertEqual(self.file.stat().st_mtime_ns, metadata.st_mtime_ns)
        self.assertEqual(self.file.stat().st_ino, metadata.st_ino)

    def test_malformed_version_and_digest_reject_before_download(self):
        self.assert_rejected("Rex version", version="0.1.0-preview.25; exit")
        self.assert_rejected("Rex version", version="0.01.0-preview.25")
        self.assert_rejected("SHA-256 digest", digest="sha256:" + self.digest)
        self.assert_rejected("SHA-256 digest", digest="g" * 64)
        self.open.assert_not_called()

    def test_disallowed_urls_reject_before_download(self):
        for url in (
            NEW_URL.replace("https:", "http:"),
            NEW_URL.replace("blob.superlogical.com", "example.com"),
            NEW_URL.replace("/preview/", "/snapshot/"),
            NEW_URL.replace(NEW_COMMIT, NEW_COMMIT.upper()),
            NEW_URL.replace("amd64", "arm64"),
            NEW_URL + "?token=value",
            NEW_URL + "#fragment",
        ):
            with self.subTest(url=url):
                self.assert_rejected("archive URL", url=url)
        self.open.assert_not_called()

    def test_wrong_digest_is_rejected_before_tar_inspection(self):
        with patch.object(update, "validate_archive") as validate:
            self.assert_rejected("does not match", digest="0" * 64)
        validate.assert_not_called()

    def test_wrong_architecture_and_duplicate_binary_leave_pin_unchanged(self):
        for data, message in (
            (fixture_archive(machine=183), "amd64 ELF"),
            (fixture_archive(duplicate=True), "single regular rex"),
        ):
            with self.subTest(message=message):
                self.data = data
                self.assert_rejected(message, digest=hashlib.sha256(data).hexdigest())

    def test_known_helper_is_allowed_and_unknown_members_are_rejected(self):
        update.validate_archive(io.BytesIO(fixture_archive(helper="rex-net-pair")))
        self.data = fixture_archive(helper="../rex-net-pair")
        self.assert_rejected("known optional helpers", digest=hashlib.sha256(self.data).hexdigest())

    def test_invalid_tarball_leaves_pin_unchanged(self):
        self.data = b"not a tarball"
        with self.assertRaises(tarfile.TarError):
            self.prepare(digest=hashlib.sha256(self.data).hexdigest())
        self.assertEqual(self.file.read_bytes(), DOCKERFILE)

    def test_ambiguous_source_rejects_before_download(self):
        for repeated in (PIN, ASSERTION):
            with self.subTest(repeated=repeated):
                self.file.write_bytes(DOCKERFILE + repeated.encode())
                self.assert_rejected("exactly one")
        self.open.assert_not_called()

    def test_network_failure_and_inactivity_timeout(self):
        self.open.side_effect = URLError("unreachable")
        self.assert_rejected("Could not download")
        self.open.side_effect = URLError(TimeoutError())
        self.assert_rejected("timed out")

    def test_transfer_size_and_duration_bounds(self):
        with patch.object(update, "MAX_ARCHIVE_BYTES", 8):
            self.assert_rejected("size limit")
        with patch.object(update.time, "monotonic", side_effect=(0, 1, update.DOWNLOAD_TIMEOUT + 1)):
            self.assert_rejected("timed out")

    def test_edit_during_validation_is_preserved(self):
        newer = DOCKERFILE + b"\n# operator edit\n"

        def edit_while_downloading(*_args, **_kwargs):
            self.file.write_bytes(newer)
            return io.BytesIO(self.data)

        self.open.side_effect = edit_while_downloading
        with self.assertRaisesRegex(ValueError, "Dockerfile changed during validation"):
            self.prepare()
        self.assertEqual(self.file.read_bytes(), newer)

    def test_competing_helpers_reject_a_stale_update(self):
        other_url = NEW_URL.replace(NEW_COMMIT, "c" * 40)
        both_read = threading.Barrier(2)
        first_replacing = threading.Event()
        second_locking = threading.Event()
        invocation = threading.local()
        real_flock = update.fcntl.flock
        real_replace = update.os.replace

        def open_archive(url, **_options):
            invocation.first = (url == NEW_URL)
            both_read.wait(timeout=5)
            return io.BytesIO(self.data)

        def flock(directory, operation):
            if not invocation.first:
                self.assertTrue(first_replacing.wait(timeout=5))
                second_locking.set()
            real_flock(directory, operation)

        def replace(source, target):
            if invocation.first:
                first_replacing.set()
                self.assertTrue(second_locking.wait(timeout=5))
            real_replace(source, target)

        self.open.side_effect = open_archive
        with patch.object(update.fcntl, "flock", flock), patch.object(update.os, "replace", replace):
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(self.prepare)
                second = workers.submit(self.prepare, version="0.1.0-preview.26", url=other_url)
                self.assertEqual(first.result(timeout=10), (NEW_COMMIT, True))
                with self.assertRaisesRegex(ValueError, "Dockerfile changed during validation"):
                    second.result(timeout=10)

        expected = (
            DOCKERFILE.replace(OLD_DIGEST.encode(), self.digest.encode())
            .replace(OLD_URL.encode(), NEW_URL.encode())
            .replace(b"0.1.0-preview.24", NEW_VERSION.encode())
        )
        self.assertEqual(self.file.read_bytes(), expected)

    def metadata(self, digest=None):
        return {
            "version": NEW_VERSION,
            "commit": NEW_COMMIT,
            "artifacts": [
                {"filename": "rex-linux-arm64.tar.gz", "sha256": "0" * 64},
                {"filename": "rex-linux-amd64.tar.gz", "sha256": self.digest if digest is None else digest},
            ],
        }

    def test_latest_resolves_official_metadata_then_validates_archive(self):
        self.open.side_effect = [
            io.BytesIO(json.dumps(self.metadata()).encode()),
            io.BytesIO(self.data),
        ]
        status, output, errors = self.run_cli("--latest")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn(f"Rex {NEW_VERSION} ({NEW_COMMIT})", output)
        self.assertEqual([call.args[0] for call in self.open.call_args_list],
                         [update.PREVIEW_METADATA_URL, NEW_URL])
        self.assertEqual(
            self.file.read_bytes(),
            DOCKERFILE.replace(OLD_DIGEST.encode(), self.digest.encode())
            .replace(OLD_URL.encode(), NEW_URL.encode())
            .replace(b"0.1.0-preview.24", NEW_VERSION.encode()),
        )

    def test_bad_latest_metadata_leaves_pin_unchanged(self):
        missing = self.metadata()
        missing["artifacts"].pop()
        duplicate = self.metadata()
        duplicate["artifacts"].append(duplicate["artifacts"][-1])
        for payload in (b"{", json.dumps(missing).encode(), json.dumps(duplicate).encode(),
                        b" " * (update.MAX_METADATA_BYTES + 1)):
            with self.subTest(length=len(payload)):
                self.open.reset_mock(side_effect=True)
                self.open.side_effect = [io.BytesIO(payload)]
                status, _, errors = self.run_cli("--latest")
                self.assertEqual(status, 1)
                self.assertIn("preview release metadata", errors)
                self.open.assert_called_once()
                self.assertEqual(self.file.read_bytes(), DOCKERFILE)

    def test_latest_still_rejects_checksum_mismatch(self):
        self.open.side_effect = [
            io.BytesIO(json.dumps(self.metadata(digest="0" * 64)).encode()),
            io.BytesIO(self.data),
        ]
        status, _, errors = self.run_cli("--latest")
        self.assertEqual(status, 1)
        self.assertIn("does not match", errors)
        self.assertEqual(self.file.read_bytes(), DOCKERFILE)

    def test_explicit_cli_skips_metadata(self):
        status, _, errors = self.run_cli("--version", NEW_VERSION, "--url", NEW_URL,
                                         "--sha256", self.digest)
        self.assertEqual((status, errors), (0, ""))
        self.open.assert_called_once_with(NEW_URL, timeout=update.IO_TIMEOUT)

    def test_cli_rejects_mixed_and_incomplete_inputs_before_downloading(self):
        for args in (("--latest", "--version", NEW_VERSION), ("--version", NEW_VERSION), ()):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.run_cli(*args)
            self.assertEqual(error.exception.code, 2)
        self.open.assert_not_called()
        self.assertEqual(self.file.read_bytes(), DOCKERFILE)


class RedirectTests(unittest.TestCase):
    def test_official_cdn_redirect_preserves_channel_and_commit(self):
        redirect = update.ReleaseRedirect(NEW_URL)
        target = NEW_URL.replace("blob.superlogical.com/download", "dl.superlogical.com/releases")
        origin = Request(NEW_URL)
        self.assertEqual(redirect.redirect_request(origin, None, 307, "", {}, target).full_url, target)
        for invalid in (target.replace("/preview/", "/stable/"), target + "?token=unexpected"):
            with self.assertRaisesRegex(ValueError, "Unexpected redirect"):
                redirect.redirect_request(origin, None, 307, "", {}, invalid)


    def test_only_one_matching_storage_redirect_is_allowed(self):
        redirect = update.ReleaseRedirect(NEW_URL)
        origin = Request(NEW_URL)
        blob = (
            "https://store123.private.blob.vercel-storage.com"
            f"/releases/rex/preview/{NEW_COMMIT}/rex-linux-amd64.tar.gz"
            "?vercel-blob-delegation=test&vercel-blob-signature=test"
        )
        self.assertEqual(redirect.redirect_request(origin, None, 307, "", {}, blob).full_url, blob)
        for request, target in (
            (origin, blob.replace("https:", "http:")),
            (origin, blob.replace("store123.private.blob.vercel-storage.com", "example.com")),
            (origin, blob.replace(NEW_COMMIT, OLD_COMMIT)),
            (origin, blob.split("?")[0]),
            (Request(blob), blob),
        ):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "Unexpected redirect"):
                redirect.redirect_request(request, None, 307, "", {}, target)
        with self.assertRaisesRegex(ValueError, "Unexpected redirect"):
            update.ReleaseRedirect().redirect_request(
                Request(update.PREVIEW_METADATA_URL), None, 307, "", {}, blob
            )


if __name__ == "__main__":
    unittest.main()

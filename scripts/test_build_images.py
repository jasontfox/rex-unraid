"""Offline tests for dual-channel resolution and builds."""

import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import build_images as builder


def release(channel):
    commit = "a" * 40 if channel == "stable" else "b" * 40
    version = "1.0.1" if channel == "stable" else "1.1.0-preview.3"
    return {
        "version": version,
        "commit": commit,
        "url": f"https://blob.superlogical.com/download/rex/{channel}/{commit}/rex-linux-amd64.tar.gz",
        "sha256": "f" * 64,
    }


class BuildTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.manifest = Path(directory) / "release.json"
        self.pins = {channel: release(channel) for channel in builder.rex.CHANNELS}

    def test_resolve_writes_both_validated_pins(self):
        with patch.object(builder.rex, "resolve_release", side_effect=release), patch.object(
            builder.rex, "validate_download"
        ) as validate:
            builder.resolve(self.manifest)
        self.assertEqual(builder.read_manifest(self.manifest), self.pins)
        self.assertEqual([call.args for call in validate.call_args_list],
                         [(pin["url"], pin["sha256"]) for pin in self.pins.values()])

    def test_failed_resolution_preserves_saved_manifest(self):
        self.manifest.write_text("original")
        with patch.object(builder.rex, "resolve_release", side_effect=release), patch.object(
            builder.rex, "validate_download", side_effect=[None, ValueError("checksum")]
        ):
            with self.assertRaisesRegex(ValueError, "checksum"):
                builder.resolve(self.manifest)
        self.assertEqual(self.manifest.read_text(), "original")

    def test_mismatched_saved_commit_is_rejected(self):
        self.pins["stable"]["commit"] = self.pins["preview"]["commit"]
        self.manifest.write_text(json.dumps(self.pins))
        with self.assertRaisesRegex(ValueError, "Invalid commit"):
            builder.read_manifest(self.manifest)

    def test_both_smoke_builds_use_pinned_dockerfile_even_after_failure(self):
        self.manifest.write_text(json.dumps(self.pins))
        args = argparse.Namespace(
            channel="both", manifest=self.manifest, version="0.2.8", smoke=True,
            build_id="123.1", repository="example/image", apparmor_profile="test",
        )
        original = builder.rex.DOCKERFILE.read_bytes()

        def smoke(image, dockerfile, labels, channel, apparmor):
            self.assertEqual(image, f"example/image:0.2.8-{channel}-123.1")
            self.assertEqual(apparmor, "test")
            pin = self.pins[channel]
            text = dockerfile.read_text()
            self.assertIn(pin["url"], text)
            self.assertIn(f'test "$version" = {pin["version"]};', text)
            for label in (
                "org.opencontainers.image.revision=source",
                "org.opencontainers.image.version=0.2.8",
                f"io.rex-unraid.channel={channel}",
                f"io.rex-unraid.version={pin['version']}",
                f"io.rex-unraid.sha256={pin['sha256']}",
                "io.rex-unraid.build=123.1",
            ):
                self.assertIn(label, labels)
            return int(channel == "stable")

        with patch.object(builder, "smoke", side_effect=smoke) as run, patch.object(
            builder.subprocess, "check_output", return_value="source\n"
        ):
            self.assertEqual(builder.build(args), 1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(builder.rex.DOCKERFILE.read_bytes(), original)

    def test_local_aliases_only_follow_successful_builds(self):
        self.manifest.write_text(json.dumps(self.pins))
        args = argparse.Namespace(
            channel="preview", manifest=self.manifest, version="0.2.8", smoke=False,
            build_id="local", repository="example/image",
        )
        with patch.object(builder.subprocess, "check_output", return_value="source\n"):
            with patch.object(builder, "run", return_value=1) as run:
                self.assertEqual(builder.build(args), 1)
                run.assert_called_once()
            with patch.object(builder, "run", return_value=0) as run:
                self.assertEqual(builder.build(args), 0)
        self.assertEqual([call.args for call in run.call_args_list[1:]], [
            ("docker", "tag", "example/image:0.2.8-preview-local", "example/image:latest-preview"),
            ("docker", "tag", "example/image:0.2.8-preview-local", "example/image:preview"),
        ])


if __name__ == "__main__":
    unittest.main()

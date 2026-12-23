import unittest
from unittest.mock import Mock, patch

import registry


STABLE_DIGEST = "sha256:" + "a" * 64
PREVIEW_DIGEST = "sha256:" + "b" * 64


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.releases = {
            "stable": {"version": "1.0.9", "sha256": "a" * 64},
            "preview": {"version": "1.1.0-preview.9", "sha256": "b" * 64},
        }

    def test_unchanged_and_independent_advances(self):
        self.assertFalse(registry.needs_build(self.releases, self.releases))
        for stable, preview in (
            ("1.0.10", "1.1.0-preview.9"),
            ("1.0.9", "1.1.0-preview.10"),
            ("1.0.10", "1.1.0-preview.10"),
        ):
            with self.subTest(stable=stable, preview=preview):
                updated = {"stable": {"version": stable, "sha256": "a" * 64},
                           "preview": {"version": preview, "sha256": "b" * 64}}
                self.assertTrue(registry.needs_build(self.releases, updated))

    def test_rejects_downgrade_changed_checksum_and_malformed_version(self):
        for version, checksum, error in (
            ("1.0.8", "a" * 64, "downgrade"),
            ("1.0.9", "c" * 64, "checksum changed"),
            ("1.0.09", "a" * 64, "Invalid stable Rex version"),
        ):
            with self.subTest(version=version, checksum=checksum):
                updated = dict(self.releases, stable={"version": version, "sha256": checksum})
                with self.assertRaisesRegex(ValueError, error):
                    registry.needs_build(self.releases, updated)

    def test_bootstrap_requires_original_digest_and_absent_companions(self):
        remote = Mock()
        aliases = {"latest": registry.BASELINE}
        remote.digest.side_effect = aliases.get
        self.assertEqual(registry.pair_state(remote, bootstrap_tags={"stable": "new-stable", "preview": "new-preview"})[1], {})
        with self.assertRaisesRegex(ValueError, "inconsistent stable aliases"):
            registry.pair_state(remote)
        aliases["preview"] = PREVIEW_DIGEST
        with self.assertRaisesRegex(ValueError, "Unexpected preview alias"):
            registry.pair_state(remote, bootstrap_tags={"stable": "new-stable", "preview": "new-preview"})
        aliases["new-preview"] = PREVIEW_DIGEST
        self.assertEqual(registry.pair_state(
            remote, bootstrap_tags={"stable": "new-stable", "preview": "new-preview"})[1], {})

    def test_pair_requires_matched_aliases_and_common_build(self):
        remote = Mock()
        aliases = {"latest": STABLE_DIGEST, "stable": STABLE_DIGEST,
                   "latest-preview": PREVIEW_DIGEST, "preview": PREVIEW_DIGEST}
        remote.digest.side_effect = aliases.get
        labels = {
            digest: {
                registry.CHANNEL: channel,
                registry.BUILD: "123.1",
                registry.REVISION: "c" * 40,
                registry.CONTAINER_VERSION: "0.2.8",
                registry.REX_VERSION: self.releases[channel]["version"],
                registry.CHECKSUM: self.releases[channel]["sha256"],
            }
            for channel, digest in (("stable", STABLE_DIGEST), ("preview", PREVIEW_DIGEST))
        }
        remote.labels.side_effect = labels.get
        self.assertEqual(registry.pair_state(remote), (aliases, self.releases))
        labels[PREVIEW_DIGEST][registry.BUILD] = "124.1"
        with self.assertRaisesRegex(ValueError, "different builds"):
            registry.pair_state(remote)
        aliases["preview"] = STABLE_DIGEST
        with self.assertRaisesRegex(ValueError, "inconsistent preview aliases"):
            registry.pair_state(remote)

    def test_restores_previous_alias_and_reports_new_alias_after_failure(self):
        remote = Mock()
        current = {"latest": STABLE_DIGEST}
        previous = {"latest": STABLE_DIGEST, "preview": None}
        remote.digest.side_effect = current.get

        def promote(tag, digest):
            current[tag] = digest
            if tag == "preview":
                raise ValueError("response lost")

        remote.promote.side_effect = promote
        with patch.object(registry, "evidence") as evidence:
            with self.assertRaisesRegex(ValueError, "response lost"):
                registry.promote_moving(remote, previous, {
                    "latest": PREVIEW_DIGEST, "preview": PREVIEW_DIGEST,
                })
        self.assertEqual(current, {"latest": STABLE_DIGEST, "preview": PREVIEW_DIGEST})
        self.assertIn("has no predecessor", evidence.call_args_list[0].args[0])
        self.assertIn("Restored", evidence.call_args_list[1].args[0])

    def test_permanent_tag_checks_image_id_before_accepting_retry(self):
        remote = registry.Registry("example.com/test")
        remote.digest = Mock(return_value=STABLE_DIGEST)
        remote.image = Mock(return_value=("tested", {}))
        with patch.object(registry, "docker") as docker:
            self.assertEqual(remote.push("existing", "tested"), STABLE_DIGEST)
            with self.assertRaisesRegex(ValueError, "does not contain tested image"):
                remote.push("existing", "different")
            docker.assert_not_called()


    def test_merge_then_preview_only_update_releases_both_without_moving_merge_tags(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory

        repo = registry.Registry("example.com/rex")
        tags = {"latest": registry.BASELINE}
        metadata = {}
        repo.digest = tags.get
        repo.labels = metadata.get
        repo.promote = tags.__setitem__

        def push(tag, image_id):
            tags[tag] = image_id
            return image_id

        repo.push = push
        release = self.releases
        revision = "c" * 40
        with TemporaryDirectory() as tmp, patch.object(registry, "require_current_main"), \
                patch.object(registry, "read_manifest", return_value=release), \
                patch.object(registry, "image_info") as inspect, patch.object(registry, "evidence"):
            directory = Path(tmp)
            for event, build, chars in [("push", "123.1", "ab"), ("schedule", "124.1", "de")]:
                if event == "schedule":
                    release["preview"]["version"] = "1.1.0-preview.10"
                (directory / "build-id").write_text(build)
                images = {}
                for channel, char in zip(("stable", "preview"), chars):
                    image_id = "sha256:" + char * 64
                    (directory / f"{channel}.id").write_text(image_id)
                    metadata[image_id] = {
                        registry.CHANNEL: channel, registry.BUILD: build,
                        registry.REVISION: revision, registry.CONTAINER_VERSION: "0.2.8",
                        registry.REX_VERSION: release[channel]["version"],
                        registry.CHECKSUM: release[channel]["sha256"],
                    }
                    images[f"example.com/rex:0.2.8-{channel}-{build}"] = image_id, metadata[image_id]
                inspect.side_effect = images.__getitem__
                with patch.dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_SHA=revision):
                    registry.publish(repo, "0.2.8", release, directory)
                for channel, aliases in registry.ALIASES.items():
                    for alias in aliases:
                        self.assertEqual(tags[alias], tags[f"0.2.8-{channel}-{build}"])
                self.assertEqual(tags["0.2.8"], STABLE_DIGEST)
                self.assertEqual(tags["0.2.8-stable"], STABLE_DIGEST)
                self.assertEqual(tags["0.2.8-preview"], PREVIEW_DIGEST)
                self.assertFalse(registry.needs_build(registry.pair_state(repo)[1], release))


if __name__ == "__main__":
    unittest.main()

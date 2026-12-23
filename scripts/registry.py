#!/usr/bin/env python3
"""Check and publish the tested stable and preview image pair."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from build_images import ALIASES, read_manifest


BASELINE = "sha256:369994c9c8c39feced210a7ec64b5b57242e2e8aa10e3556982579b2abdb78d5"
REVISION = "org.opencontainers.image.revision"
CONTAINER_VERSION = "org.opencontainers.image.version"
CHANNEL = "io.rex-unraid.channel"
REX_VERSION = "io.rex-unraid.version"
CHECKSUM = "io.rex-unraid.sha256"
BUILD = "io.rex-unraid.build"
SHA256 = r"[0-9a-f]{64}"
DIGEST = rf"sha256:{SHA256}"
COMMIT = r"[0-9a-f]{40}"
BUILD_ID = r"[0-9]+\.[0-9]+"
NUMBER = r"(0|[1-9][0-9]*)"
SEMVER = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"


def version_key(channel, version):
    pattern = SEMVER if channel == "stable" else rf"{SEMVER}-preview\.{NUMBER}"
    match = re.fullmatch(pattern, version)
    if not match:
        raise ValueError(f"Invalid {channel} Rex version {version!r}")
    return tuple(map(int, match.groups()))


def docker(*args, allow_missing=False):
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if result.returncode:
        if allow_missing and re.search(r"(?:not found|manifest unknown)\s*$", result.stderr, re.I):
            return None
        raise ValueError(f"docker {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


class Registry:
    def __init__(self, repository):
        self.repository = repository

    def digest(self, tag):
        digest = docker("buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}",
                        f"{self.repository}:{tag}", allow_missing=True)
        if digest is not None and not re.fullmatch(DIGEST, digest):
            raise ValueError(f"Invalid registry digest for {tag}: {digest!r}")
        return digest

    def labels(self, digest):
        return json.loads(docker(
            "buildx", "imagetools", "inspect", "--format", "{{json .Image.Config.Labels}}",
            f"{self.repository}@{digest}",
        )) or {}

    def image(self, digest):
        reference = f"{self.repository}@{digest}"
        docker("pull", "--platform", "linux/amd64", reference)
        return image_info(reference)

    def promote(self, tag, digest):
        docker("buildx", "imagetools", "create", "--prefer-index=false",
               "--tag", f"{self.repository}:{tag}", f"{self.repository}@{digest}")
        self.require_digest(tag, digest)

    def require_digest(self, tag, digest):
        if self.digest(tag) != digest:
            raise ValueError(f"Registry tag {tag} does not resolve to {digest}")

    def push(self, tag, image_id):
        digest = self.digest(tag)
        if digest is None:
            docker("push", f"{self.repository}:{tag}")
            digest = self.digest(tag)
        if digest is None or self.image(digest)[0] != image_id:
            raise ValueError(f"Permanent tag {tag} does not contain tested image {image_id}")
        return digest


def image_info(reference):
    record, = json.loads(docker("image", "inspect", reference))
    if (record["Os"], record["Architecture"]) != ("linux", "amd64"):
        raise ValueError(f"Expected a Linux amd64 image at {reference}")
    return record["Id"], record["Config"]["Labels"] or {}


def pair_state(registry, *, bootstrap_tags=None, expected_revision=None):
    previous = {tag: registry.digest(tag) for tags in ALIASES.values() for tag in tags}
    if bootstrap_tags is not None and previous["latest"] == BASELINE:
        for channel, tags in ALIASES.items():
            occupied = {previous[tag] for tag in tags if tag != "latest" and previous[tag]}
            if occupied and occupied != {registry.digest(bootstrap_tags[channel])}:
                raise ValueError(f"Unexpected {channel} alias during bootstrap")
        return previous, {}
    published = {}
    identities = set()
    for channel, (alias, companion) in ALIASES.items():
        digest = previous[alias]
        if digest is None or digest != previous[companion]:
            raise ValueError(f"Missing or inconsistent {channel} aliases")
        labels = registry.labels(digest)
        if labels.get(CHANNEL) != channel:
            raise ValueError(f"Unexpected channel label on {alias}")
        identity = tuple(labels.get(label, "") for label in (REVISION, CONTAINER_VERSION, BUILD))
        if any(not re.fullmatch(pattern, value)
               for pattern, value in zip((COMMIT, SEMVER, BUILD_ID), identity)):
            raise ValueError(f"Invalid pair identity labels on {alias}")
        identities.add(identity)
        rex_version = labels.get(REX_VERSION, "")
        version_key(channel, rex_version)
        checksum = labels.get(CHECKSUM, "")
        if not re.fullmatch(SHA256, checksum):
            raise ValueError(f"Invalid Rex checksum label on {alias}")
        published[channel] = {"version": rex_version, "sha256": checksum}
    if len(identities) != 1:
        raise ValueError("Moving aliases refer to different builds")
    if expected_revision and next(iter(identities))[0] != expected_revision:
        raise ValueError("Moving tags do not yet contain the merged main revision")
    return previous, published


def needs_build(published, releases):
    changes = []
    for channel, release in releases.items():
        current = published[channel]
        old = version_key(channel, current["version"])
        new = version_key(channel, release["version"])
        if new < old:
            raise ValueError(f"{channel} downgrade from {current['version']} to {release['version']}")
        if new == old and current["sha256"] != release["sha256"]:
            raise ValueError(f"{channel} Rex {release['version']} checksum changed")
        changes.append(new > old)
    return any(changes)


def evidence(message):
    print(message, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            output.write(f"{message}\n\n")


def fixed_tags(version):
    return {version: "stable", f"{version}-stable": "stable", f"{version}-preview": "preview"}


def require_merged_release(registry, version, revision):
    pinned = {}
    for tag, channel in fixed_tags(version).items():
        digest = registry.digest(tag)
        if digest is None:
            raise ValueError(f"Publish the merged release first: missing {tag}")
        if channel in pinned and pinned[channel][0] != digest:
            raise ValueError("Merged release tags do not agree")
        labels = registry.labels(digest)
        if any(labels.get(key) != value for key, value in
               {REVISION: revision, CONTAINER_VERSION: version, CHANNEL: channel}.items()):
            raise ValueError(f"{tag} does not point to the merged release for {revision}")
        build_id = labels.get(BUILD, "")
        if not re.fullmatch(BUILD_ID, build_id):
            raise ValueError(f"{tag} has an invalid build label")
        registry.require_digest(f"{version}-{channel}-{build_id}", digest)
        pinned[channel] = (digest, build_id)
    if len({build_id for _, build_id in pinned.values()}) != 1:
        raise ValueError("Merged release tags refer to different builds")


def promote_moving(registry, previous, targets):
    attempted = []
    try:
        for tag, digest in targets.items():
            if previous[tag] != digest:
                attempted.append(tag)
                registry.promote(tag, digest)
        for tag, digest in targets.items():
            registry.require_digest(tag, digest)
    except (OSError, ValueError, KeyboardInterrupt):
        for tag in reversed(attempted):
            try:
                if previous[tag] is not None:
                    registry.promote(tag, previous[tag])
                    evidence(f"Restored `{tag}` to `{previous[tag]}`")
                elif (digest := registry.digest(tag)) is not None:
                    evidence(f"`{tag}` has no predecessor and remains at `{digest}`")
            except (OSError, ValueError) as error:
                evidence(f"Could not verify recovery of `{tag}`: {error}")
        raise


def require_current_main(revision):
    repository = os.environ["GITHUB_REPOSITORY"]
    current = subprocess.check_output(
        ["gh", "api", f"repos/{repository}/git/ref/heads/main", "--jq", ".object.sha"],
        text=True,
    ).strip()
    if current != revision:
        raise ValueError(f"Main advanced to {current} during publication")


def publish(registry, version, releases, directory=Path("release")):
    event = os.environ["GITHUB_EVENT_NAME"]
    if event not in ("push", "schedule"):
        raise ValueError(f"Publication is unavailable for {event}")
    revision = os.environ["GITHUB_SHA"]
    build_id = (directory / "build-id").read_text().strip()
    if not re.fullmatch(BUILD_ID, build_id) or not re.fullmatch(COMMIT, revision):
        raise ValueError("Invalid tested build ID or revision")
    tested = read_manifest(directory / "release.json")
    if tested != releases:
        raise ValueError("Rex feeds changed since the tested build")
    images = {}
    for channel, release in tested.items():
        tag = f"{version}-{channel}-{build_id}"
        expected_id = (directory / f"{channel}.id").read_text().strip()
        actual_id, labels = image_info(f"{registry.repository}:{tag}")
        expected = {REVISION: revision, CONTAINER_VERSION: version, CHANNEL: channel,
                    REX_VERSION: release["version"], CHECKSUM: release["sha256"], BUILD: build_id}
        if not re.fullmatch(DIGEST, expected_id) or expected_id != actual_id or any(
            labels.get(key) != value for key, value in expected.items()
        ):
            raise ValueError(f"Saved image {tag} does not match tested ID and release labels")
        images[channel] = (tag, expected_id)

    bootstrap_tags = {channel: tag for channel, (tag, _) in images.items()} if event == "push" else None
    previous, published = pair_state(registry, bootstrap_tags=bootstrap_tags,
                                     expected_revision=revision if event == "schedule" else None)
    changed = needs_build(published, tested) if published else True

    if event == "schedule":
        require_merged_release(registry, version, revision)
        if not changed:
            print("Both tested Rex releases are already published")
            return

    for tag, digest in previous.items():
        evidence(f"Previous `{tag}` = `{digest or 'absent'}`")
    digests = {}
    for channel, (tag, expected_id) in images.items():
        digests[channel] = registry.push(tag, expected_id)
        evidence(f"Tested {channel} Rex {tested[channel]['version']} at "
                 f"`{registry.repository}@{digests[channel]}` (image ID `{expected_id}`, tag `{tag}`)")

    require_current_main(revision)
    if event == "push":
        pins = {tag: digests[channel] for tag, channel in fixed_tags(version).items()}
        existing = {tag: registry.digest(tag) for tag in pins}
        for tag, digest in pins.items():
            if existing[tag] not in (None, digest):
                raise ValueError(f"Fixed release tag {tag} conflicts with {digest}")
        for tag, digest in pins.items():
            if existing[tag] is None:
                registry.promote(tag, digest)
            evidence(f"Fixed `{tag}` = `{digest}`")
    targets = {tag: digests[channel] for channel, tags in ALIASES.items() for tag in tags}
    if not published:
        targets["latest"] = targets.pop("latest")
    require_current_main(revision)
    promote_moving(registry, previous, targets)
    for tag, digest in targets.items():
        evidence(f"Published `{tag}` = `{digest}`")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "publish"))
    parser.add_argument("--repository", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        version_key("stable", args.version)
        registry = Registry(args.repository)
        releases = read_manifest(Path("release.json"))
        if args.command == "publish":
            publish(registry, args.version, releases)
        else:
            revision = os.environ["GITHUB_SHA"] if os.getenv("GITHUB_REF") == "refs/heads/main" else None
            if revision:
                require_merged_release(registry, args.version, revision)
            _, current = pair_state(registry, expected_revision=revision)
            for channel, pin in releases.items():
                evidence(f"{channel.capitalize()} published {current[channel]['version']}, upstream {pin['version']}")
            result = f"build={str(needs_build(current, releases)).lower()}"
            evidence(result)
            if output := os.getenv("GITHUB_OUTPUT"):
                with Path(output).open("a") as stream:
                    stream.write(f"{result}\n")
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()

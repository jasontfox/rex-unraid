# Theme — Stable and preview Rex images for Unraid

Give Unraid users a choice between stable and preview. Build both Linux amd64 images from one Dockerfile and one script. Whenever either channel advances, test and release the pair together.

This document covers planning only. Implementation, publication and deployment are separate future work.

## 1. Design the shared build and tags

- Extend `scripts/prepare_rex_update.py` to resolve both [stable](https://blob.superlogical.com/api/releases/rex/stable) and [preview](https://blob.superlogical.com/api/releases/rex/preview). On December 23, 2026 the feeds returned `1.0.1` and `1.1.0-preview.3` respectively. Resolve again at build time.
- Add one entry point, proposed as `python3 scripts/build_images.py --channel both`, with single-channel options for local troubleshooting. Default to local builds. Keep registry credentials and publication in Actions.
- Resolve both releases once per run. Save a manifest with each channel, Rex version, commit, official download URL and SHA-256. Require exactly one matching Linux amd64 archive per channel. Reuse the existing digest, archive and executable checks.
- Pass those pins into one Dockerfile, retain a pinned stable default for direct builds and verify the installed `rex version`. Label each image with its channel, Rex version, archive digest, container version and source revision.
- Keep `scripts/image_version.py` for the container project version. A nightly build can reuse the same Git commit, so include the Actions run ID and attempt in permanent build tags. Never overwrite a permanent tag with a different digest.

| Channel | Moving tags | Example permanent tags for one build |
| --- | --- | --- |
| Stable | `:latest`, `:stable` | `:0.2.8-stable-12345.1` |
| Preview | `:latest-preview`, `:preview` | `:0.2.8-preview-12345.1` |

On a merged release also publish `:0.2.8` and `:0.2.8-stable` for stable and `:0.2.8-preview` for preview, using the actual calculated version. Leave these pins fixed during nightly updates. Include both upstream versions and digest references in the run summary.

## 2. Design nightly detection and promotion

- Extend `.github/workflows/container-image.yml` with a nightly schedule at 06:17 UTC and a manual check that can run without publishing. Keep existing PR, merge and manual smoke-test triggers.
- Compare the two upstream versions with labels on the published `:latest` and `:latest-preview` images. Bootstrap the first pair through the rollout PR. If both versions match, skip builds. If either advances, rebuild both from the saved manifest.
- Fail visibly on an unavailable feed or registry, malformed metadata, a downgrade or a changed digest for an unchanged version. Keep the previous tags and require investigation. Compare versions numerically within each channel.
- Keep the merged-PR check for publication. Allow scheduled publication only from the current tip of main with verified merged-PR provenance. Give package write permission only to the publishing job. PRs and manual checks remain read-only for packages.
- Run the existing container, SSH, Homebrew, Codex sandbox and HTTPS dashboard checks on each image. Keep separate evidence for both channels and adapt `scripts/ci` and PR reporting to surface either failure under the existing **Build image** gate.
- Publish the exact tested archives only after both pass. Verify checksums, image IDs, revision labels and registry digests. Serialize promotion across nightly and merge runs, then recheck main and the release versions to prevent stale promotion.
- Record previous digest mappings before moving aliases. Registry tag updates are separate operations. Verify all four mappings, restore prior mappings on partial failure and report any failed restoration. Reconcile mismatched aliases before treating a later check as unchanged.

## 3. Implement and shepherd the release

1. Implement the resolver and shared build first, then the workflow, reporting and operator documentation on a feature branch. Include fixture tests for stable-only, preview-only, both changed, unchanged, invalid metadata, digest mismatch and failed promotion.
2. Exercise both builds and a no-publish nightly simulation. Rehearse upgrade and rollback on disposable appdata, checking client connectivity, SSH identity, saved sessions and the dashboard. Include the transition from the current `0.1.0-preview.26` image.
3. Before moving `:latest` to stable, document the switch in the README and PR. Give existing preview users a way to stay on preview by pinning their current digest until `:latest-preview` is verified. Record the old digest and back up stopped appdata before deployment.
4. Open a PR against main. Wait for the full Container image workflow and PR report, resolve failures and merge through the usual release process. Monitor the merge run through GHCR publication.
5. Verify both channel pairs by pulling their aliases, comparing digests with the tested releases and checking the running Rex versions. Confirm the plain container SemVer points to stable and previous pins still resolve.
6. Observe the first scheduled check. Confirm an unchanged pair skips builds and a simulated one-channel update selects both builds. Record the PR, workflow runs, versions, digests and rollback targets in the release notes.

## Completion and recovery

The theme is complete when both channels are independently selectable, the nightly check avoids unchanged builds, and a failed channel cannot promote an untested pair. Keep live Unraid deployment separate from registry publication.

If the release fails after promotion, pause scheduled promotion, restore the previous verified aliases by digest and verify them again. For an affected Unraid installation, restore the previous image and matching appdata snapshot before resuming service.

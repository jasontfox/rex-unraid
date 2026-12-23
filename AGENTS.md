# Development agent workflow

- When the user asks for a visual design, open the resulting visual treatment in Leaf in a new Rex tab for review.
- The parent agent coordinates work, assigns scope and reviews evidence. Execution workers own implementation, testing, builds and release verification. Start each worker with fresh context (`fork_turns: "none"`). Default to `gpt-6.2-sol` with low reasoning effort for execution workers. Follow the shared EGM instructions for Goldfish reviewers.
- Give each worker the repository path, exact branch and worktree, authorized actions, requirements, expected checks and evidence. Ask workers to report changes, commit or release identifiers, verification results and blockers. Keep credentials out of prompts and logs.

## Theme iteration

Treat “plan a theme” and similar requests as planning only. Document ordered increments, their dependencies and completion checks. Include implementation and delivery as future work when requested. Stop after planning. Visual approval records a design decision. Wait for a separate instruction to execute the theme.

Treat “iterate on theme <x>” and similar requests as instructions to execute the existing design or plan. Start at the next unfinished increment, respect dependencies and complete the full [feature iteration](#feature-iteration) for each increment in order until the theme is complete.

## Feature iteration

Treat “iterate a feature for <x>” and similar requests as instructions to run the following workflow.

1. Research as needed, design the feature and document it. Commit and push the initial design on a new feature branch from `main`. Reuse the existing branch for work in flight.
2. Send the design to fresh-context Goldfish reviewers. Resolve findings and repeat review until clean.
3. Write an implementation plan identifying dependencies, ownership for builders and testers, and which tasks can run in parallel.
4. Send the implementation plan to fresh-context Goldfish reviewers. Resolve findings and repeat review until clean.
5. Coordinate multiple implementation and testing workers in parallel wherever tasks are independent. Make small, frequent commits and push as work progresses.
6. Once tests pass, follow the [branch and release process](#branches-and-releases). Verify delivery and report the PR, merge SHA, workflow run, image versions and digests, and any outstanding checks.

## Branches and releases

| Branch | Role |
| --- | --- |
| `main` | Integration history and source of published container releases. |
| `feature/<name>` | Short-lived feature branch from `main`. |
| `hotfix/<name>` | Short-lived fix from `main` or a historical release revision. Carry the fix forward through a PR to `main`. |

- Open one PR per change against `main`. Keep it up to date, require **Build image** to pass and wait for the full **Container image** workflow, including the PR smoke report. Use a merge commit.
- Include release notes and verification steps in the PR. Follow the [container release process](README.md#build-and-publish-with-github-actions) for SemVer. Use `scripts/image_version.py` for patch increments and update `VERSION` in the PR for a new minor or major release.
- Monitor the [publication workflow](.github/workflows/container-image.yml) for the exact merge SHA. Verify that the tested image reached private GHCR, its revision and digest match the run, and each applicable moving tag points to the intended release. Respect the current-main check when a newer merge supersedes the run. Retain the previous verified digest for rollback.
- Before deleting a temporary branch, verify the merge and confirm all its changes are preserved in `main` or a durable release tag. Preserve pending work and remove the branch once verified.

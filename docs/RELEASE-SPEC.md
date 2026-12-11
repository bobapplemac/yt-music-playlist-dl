# Make, release revisions, and GHCR

Implement a local, operator-run release workflow. Keep Make as the public interface and put build and publishing logic in a small script. Use the target project's GitHub repository, Dockerfile, and test commands.

## Make targets

| Command | Behavior |
| --- | --- |
| `make` / `make build` | Build `$(IMAGE):build-amd64` and `$(IMAGE):build-arm64` separately without a build cache. Use `build` as the default and sole build target. |
| `make help` | List all targets, defaults, and overrides. |
| `make test` | Build both images and run the project's tests in disposable containers with networking and image pulls disabled. |
| `make smoke` | Build and run offline deployment and release-workflow checks. |
| `make publish` | Test both existing images, allocate the next official revision, and publish a combined tag to GHCR. |
| `make publish-beta` | Test both existing images and publish a combined prerelease tag to GHCR. |

Declare the targets `.PHONY`. Expose `IMAGE` (default `ghcr.io/<owner>/<repo>`), `SOURCE_URL` (default the project's GitHub URL), and `DOCKER` (default `docker`). Neither publish target rebuilds or requires a `TAG` argument.

## Build provenance

Build both images for a clean checkout from the same `git archive HEAD` and stamp the full commit SHA in `org.opencontainers.image.revision` on each image. Allow dirty working-tree builds for development and omit the revision label on those builds. Set `org.opencontainers.image.source` from `SOURCE_URL`. Build and load one platform per Buildx invocation. This works with Docker's classic image store. Require both images for a release candidate.

## Versioning and publishing

- **Official releases** use `r1`, `r2`, and so on. Allocate the next number as one greater than the highest remote Git tag on `origin` matching `^r[1-9][0-9]*$`, starting at `r1`. The Git and GHCR tags share the same name. No version-file edit or bump commit is required.
- **Betas** use `rN-beta.<sha>`, where `rN` is the next unreserved official revision and `<sha>` is the first 12 hex characters of the source commit SHA. For example, after `r7`, publish `r8-beta.a1b2c3d4e5f6`. Beta tags leave official numbering and `:latest` unchanged. The same local image pair can later become the official release.
- **Preflight and tests.** Require a clean checkout, including untracked files, and verify `HEAD` is reachable from a freshly fetched `origin/main`. Resolve each candidate to its local image ID, verify its platform and revision label, and run offline tests by image ID on a native or emulated runner. Recheck the checkout, commit, and both image IDs after testing.
- **Reserve and assemble.** Push an annotated Git tag on the source commit without force. Use `Release <tag>` as the subject and record `Image:` (the full GHCR reference), `Image-ID-linux-amd64:`, and `Image-ID-linux-arm64:` in the body. Upload each tested image under a staging tag derived from its image ID and architecture. Assemble **one GHCR release tag containing both `linux/amd64` and `linux/arm64`** from the two uploaded manifest digests. Verify the exact platform-to-digest mapping before promoting an official release. For official releases, point `:latest` at the verified index by digest only if a fresh remote tag check confirms the revision is still the highest. Coordinate official publishers across hosts so the check and `:latest` promotion run in order.
- **Retry safely.** Look for a matching reservation before allocating a new tag. Rerunning publish for the same release kind, commit, image repository, and pair of image IDs reuses that reservation. Reuse a published index only when it matches both expected manifest digests. A changed pair takes the next official number. If a beta name is reserved for a different pair, fail with a clear collision message. Preserve conflicting reservations and published tags.

## Operator flow and acceptance

Authenticate Docker to GHCR with package write access. Run `make`, then `make publish` or `make publish-beta`. Publishing uses Buildx, Docker's platform-specific image push, and `jq` to verify the registry manifests. Compose references the shared release tag or index digest and lets Docker select the host's platform variant automatically. Leave the service's `platform` unset by default.

Verify the Make interface and use a temporary Git remote plus a local or fake registry to test sequential releases, beta naming, unchanged `latest` after beta, combined tag verification before promotion, retry after a partial variant upload, and rejection of dirty or unpushed commits, missing variants, stale builds, failed tests, changed candidate tags, and a conflicting registry index. Verify that the deployment smoke passes for each variant. These checks should run without GHCR credentials.

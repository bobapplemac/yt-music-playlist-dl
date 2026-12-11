# Operations

## Provision directories

Create and assign ownership before Compose starts. Use the service UID and a shared GID that the importer can access.

| Host path | Container path | Suggested mode |
|---|---|---|
| `data` on a local filesystem | `/data` | `0700`, owned by the service UID |
| `output` on the target filesystem | `/output` | `0750`, traversable by the importer |
| `output/staging` | `/output/staging` | `0700`, owned by the service UID |
| `output/import` | `/output/import` | `2770` if the importer moves files with the shared group |

Published files use mode `0640`. Put the shared GID in `PGID` and configure it on the importer as well. Compose interpolates `PUID` and `PGID` from `.env` or the shell. Put service variables in `config.env`. When the host's `output` is a symlink, verify its target before creating the container. Inside the container the paths must resolve directly and both subdirectories must share one mount. Compose refuses to create missing host bind sources. Keep the entire music library out of the downloader container.

Point DroppedNeedle's drop-import watcher at the import directory only. The service briefly uses a private, dot-prefixed directory for its filesystem probe. Published audio arrives as one flat, complete file. Use a disposable target to test whether the importer accepts incomplete albums as single tracks, can organize AAC/M4A and Ogg Opus with artwork, and can upgrade those imports without deleting the initial copy when no upgrade is available.

## Authentication and playlist configuration

Run `docker compose run --rm yt-music-playlist-dl auth` in a terminal. Use the browser account you want the service to watch.

1. Sign in to YouTube Music. Open Developer Tools, select **Network**, and filter for `browse`.
2. Click **Library** or reload. Select a successful `200` **POST** named `browse` on `music.youtube.com`.
3. In Firefox, right-click that request and choose **Copy → Copy Request Headers**. In Chrome or Edge, open **Headers → Request Headers → view source** and copy the raw block. Include `authorization`, `cookie`, `x-goog-authuser`, and `origin` or `x-origin`.
4. Paste the raw headers into the local `auth` prompt. It displays which required headers it found and keeps their values hidden. Press **Enter** to save. If your terminal does not show a receipt after pasting, press **Enter** on a blank line to finish the paste. Use **Ctrl+C** to cancel.

The generated file is stored under `/data` with mode `0600`. Repeat the same procedure when credentials expire. [ytmusicapi browser authentication](https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html)

This implementation uses manual browser authentication. Cookie export for yt-dlp is separate and optional. If present, the Netscape-format cookie file at `YTDLP_COOKIE_FILE` must be private and owned by the service UID. The worker uses a disposable copy for each job. `test-auth` checks FFmpeg, FFprobe, Deno, the pinned EJS package and a private Liked Music response. Media access remains untested by this command.

Boolean values are `true` or `false`. List one or more IDs or YouTube/YouTube Music HTTPS playlist URLs separated by commas. Regular playlists always use full snapshots. Liked Music first initializes from all pages, then polls the first `LIKED_MUSIC_LIMIT` rows, up to 100. During outages or bursts, likes outside the window can be missed. Set `BACKFILL_EXISTING=true` before adding a new playlist only if the existing items should be eligible. `init` baselines new playlists by default. Use `init --backfill` to queue everything the initialization scan returns.

If Liked Music supplies a nonempty set of pages but stops before the count in its header, normal initialization fails. To explicitly accept the available rows as a one-time baseline, run `init --allow-short-liked-baseline`. This option applies only to new Liked Music state. It still rejects missing or malformed continuation pages. Status records `baseline_complete=false` and the next poll uses the usual recent window. An older item outside the baseline can become eligible if it reappears in that window.

Removing a playlist from configuration preserves its history. Recreating the container after configuration changes preserves state when the same data bind is used.

## Commands and monitoring

| Command | Effect |
|---|---|
| `run` | Poll continuously, sleeping for `POLL_INTERVAL` after each cycle |
| `sync` | Perform one polling and delivery cycle |
| `init [--backfill] [--allow-short-liked-baseline]` | Baseline new playlists or queue the initial scan with `--backfill`, without acquisition or a health push |
| `backfill-liked` | Queue up to 100 of the most recent baseline IDs from the latest 200 Liked Music rows |
| `approve-video VIDEO_ID [VIDEO_ID ...]` | Queue selected blocked videos for original audio |
| `skip-video VIDEO_ID [VIDEO_ID ...]` | Mark selected catalog blocks skipped and preserve their reason and history |
| `auth` | Write private browser credentials interactively |
| `test-auth` | Check local dependencies and private playlist access |
| `dry-run` | Print the unseen IDs and proposed disposition without writing state or acquiring |
| `status` | Show playlist timestamps, track counts, last health outcome, and retry or block reasons |
| `reconcile DELIVERY_ID --mark-delivered` | Record an operator-confirmed delivery |
| `reconcile DELIVERY_ID --retry` | Explicitly allow another try after verifying the destination and downstream state |

Exit codes are 0 for success, 1 for operational failure, 2 for configuration or usage, and 3 for a busy manual mutating command. Poll and health results go to container logs. `status` shows the last completed poll per playlist and makes no next-poll prediction.

Create a Kuma **Push** monitor with a heartbeat interval of **1800 seconds**. With the default 300-second sleep and 900-second cycle budget, consecutive pushes can be up to about 1200 seconds apart. Leave **Retries** and **Resend Notification** at `0` for an immediate missed-heartbeat alert without recurring reminders. Leave **Upside Down Mode** unchecked and enable the notification channels you want.

Set `KUMA_ENABLED=true` and `KUMA_PUSH_URL` to the generated HTTPS URL in your private `config.env`. The service sets `status`, `msg`, and `ping` on each push. Reset the token before using a URL whose token appeared in a screenshot or was otherwise shared. Loopback HTTP is available for trusted local tests when explicitly enabled. Each enabled `run` or `sync` cycle attempts one final push and records any failure alongside the original outcome. During a long download batch, progress pushes include the current queue and use the same DOWN rules. They default to every 120 seconds. Set `KUMA_PROGRESS_INTERVAL_SECONDS=0` to disable them. Check for the first heartbeat after a cycle completes. Use a disposable monitor to verify DOWN and recovery.

`backfill-liked` preserves observations and delivery history and skips existing jobs. The regular worker processes the queue. The command itself does not acquire media or push health.

`approve-video` is for explicit review of uploaded content or music videos without a confident catalog audio match. It queues the original video, preserves identity and duration checks, and uses the original video’s YouTube Music thumbnail for embedded cover art when offered. The video thumbnail retains its aspect ratio. If YouTube supplies no album, the track title and credited artist form a local single-release album. The custom album-source tag identifies this fallback. Approve only media you are authorized to download.

When Liked Music itself is your download-intent signal, set `TRUST_LIKED_MUSIC=true`. Newly seen LM entries are eligible even when YouTube Music labels them as regular videos. The worker prefers a verified catalog match and otherwise takes audio from the original video. It uses the video title, falls back to the channel name for artist credit, and embeds a verified video thumbnail when available. If YouTube provides only a combined video and audio stream, the worker extracts the audio for delivery. This applies to new LM observations and does not opt baseline backfill or other playlists into the policy. Only enable this for likes you are authorized to download. `skip-video` records an operator decision without deleting history or counting the skipped track as a Kuma failure.

Pending backlog alone can remain UP. Retries, blocked work, and failed snapshots keep the result DOWN. Retries use capped exponential delay. An auth or rate-limit error defers additional work on the affected source until a later cycle. External operations are time-limited. Signals interrupt blocking runtime workers and prevent new jobs. Filesystem calls in an unresponsive kernel mount may still outlive the userspace deadline.

## Inspect state and retry delivery

`data/downloaded.state` is the global list of completed video IDs. A new handoff records the artist, title and available album details, final duration and codec, approximate container bitrate, whether the audio was preserved or transcoded, cover dimensions when embedded, UTC handoff time, and filename. The bitrate is measured from the finished container, which can include artwork and tags. A separate original video ID uses a short `alias_of=<canonical-ID>` comment. Only the ID is used for deduplication, and the delivered count in `status` and Kuma includes alias IDs.

`data/pending.state` has one JSON line per queued job, blocked entry, or retained skip or ignore decision. Its records hold source metadata and retry details. Its comment lines hold playlist baselines and the latest health outcome. Both state files have mode `0600`. Stop the worker before editing or copying the files together.

A delivery is recorded after the completed file is moved into the watch folder. If the worker is interrupted before recording it, the job remains queued. A retry leaves an identical file already at the destination in place and blocks on a different file. If the importer already consumed the file, the retry may hand it off again.

Before acquiring a track, the worker checks watch-folder filenames ending in its resolved video ID. A readable audio file with the same embedded source ID is recorded as `matched_existing` without changing the file. Earlier filename conflicts are rechecked at the start of each processing cycle. A matching file clears the block without another download. A conflicting file without a verified match remains blocked.

Use `status` to find a retrying or blocked ID. Check importer history before using `reconcile ID --mark-delivered`. To try again, resolve any conflicting destination and use `reconcile ID --retry`. Then run `sync` or wait for the worker.

Always retain the original downstream file when testing upgrade eligibility. If native imports work but downstream upgrade requires MP3, set `AUDIO_MODE=mp3` for future jobs after testing. MP3 conversion uses 320 kbps and cannot improve fidelity. The default preserves supported codecs, including remuxing WebM Opus to Ogg Opus. The pipeline compares container duration with catalog duration using the greater of five seconds or three percent and fully decodes the output. Missing required catalog fields block publication. Disc numbering is omitted because the verified catalog shape provides no reliable values.

## Pull and update the deployment

Keep `compose.yaml`, `config.env`, `data` and `output` in the deployment directory. The Compose file pulls `ghcr.io/bobapplemac/yt-music-playlist-dl:latest` by default. Set `YTMUSIC_IMAGE` in the shell or Compose `.env` to select a tag or digest. If GHCR requires authentication, use `docker login ghcr.io` with package read access before pulling.

```sh
docker compose pull
docker compose up -d
```

## Build, test, and publish from source

Run these from the source checkout.

```sh
make help
make test smoke
```

`make` and `make build` use Buildx to load `:build-amd64` and `:build-arm64` separately. Use native or emulated execution for both platforms. The build bypasses the cache so Python packages resolve from `requirements.in` each time. The Debian and Deno base digests and the Debian archive timestamp remain pinned. The validated lock records an earlier tested dependency set. Review upstream playlist, catalog, and EJS compatibility when resolved versions change. Builds use public package and image registries. Tests and the Compose smoke run both variants with pulls and container networking disabled. With both images already built, run `sh scripts/image.sh test ghcr.io/bobapplemac/yt-music-playlist-dl` and `sh scripts/image.sh smoke ghcr.io/bobapplemac/yt-music-playlist-dl` to skip the build. Run `sh tests/publish_smoke.sh` to exercise the release workflow with a local Git remote and fake Docker and registry. [Validated lock](requirements-validated.lock), [Docker multi-platform builds](https://docs.docker.com/build/building/multi-platform/)

Use the optional, Git-ignored `Makefile.local` for host-specific settings such as restoring emulation before Make targets run. With the classic Docker image store, the two local tags can share the same daemon as the deployment.

On a clean checkout, `make build` archives the commit and records its full SHA on each variant. Dirty working-tree builds are available for development. Both publishing targets require a clean checkout, a commit reachable from freshly fetched `origin/main`, and two local images built from that commit. They test both variants by image ID. Install `jq` for registry verification and sign Docker in with package write access. Set `IMAGE` and `SOURCE_URL` consistently across build and publish when targeting a fork. The source URL links the image package to its GitHub repository. [GHCR publishing](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#pushing-container-images)

`make publish` automatically reserves the next official `rN` as an annotated Git tag on `origin`. It uploads both variants under image-ID-based staging tags and assembles one GHCR release index from their manifest digests. It updates `:latest` to the verified index if the revision is still the highest. Coordinate official publishes so only one operator updates `:latest` at a time. `make publish-beta` uses `rN-beta.<12-character-sha>` for the upcoming official revision and leaves `:latest` unchanged. A beta and its official release can use the same pair of images. Compose selects the host variant from the shared release tag or index digest. [Release specification](RELEASE-SPEC.md)

If an upload is interrupted, rerun the same publish command with the original `:build-amd64` and `:build-arm64` images. The remote reservation records both image IDs. A rebuild that changes either image ID takes a new official number. Publishing a different pair under an already reserved beta name fails. Earlier official Git tags still count toward the sequence. Use `git fetch --tags origin` to bring the remote release tags into your checkout.

For development without Docker, install `requirements.in` in a Python 3.13 virtualenv and put FFmpeg, FFprobe and Deno 2.6 or later on PATH. Run `PYTHONPATH=src python -m unittest discover -s tests -v`.

## Start a fresh pull

Stop the worker and back up both state files together before resetting. For a deployment coming from SQLite, archive `state.db` outside the active data directory or use a fresh data directory with the required credentials. The worker refuses to start with a legacy `state.db` in the active directory so it cannot silently forget earlier work. Keep credential backups private and preserve the original owner and file modes.

With fresh state, use the following command before starting the worker. Add `--allow-short-liked-baseline` only if you accept the rows returned by a valid Liked Music scan that ends before the reported count.

```sh
docker compose run --rm yt-music-playlist-dl init --backfill
```

The command queues the full scan and leaves delivery for the next worker cycle. Plan for collisions with files still in the watch folder and possible duplicates in the downstream library. A verified catalog source or original video is selected using the active playlist policy.

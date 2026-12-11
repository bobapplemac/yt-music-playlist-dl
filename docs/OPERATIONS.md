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

Boolean values are `true` or `false`. Set `YTMUSIC_PLAYLISTS` to comma-separated playlist IDs or YouTube/YouTube Music HTTPS playlist URLs. The default `LM` watches Liked Music.

On a routine poll, the worker checks the reported count and the first page. It stops after that page if both are unchanged or if the count increase matches a set of new leading IDs followed by an ordered overlap with the previous head. Any other change, or a missing reported count, triggers full pagination from the same response. The worker also sweeps all pages on initialization and at the first poll after `FULL_SWEEP_INTERVAL_SECONDS` since the last full scan. The default is 86400 seconds (24 hours). Changes deep in the list that leave both the count and head unchanged can wait until that sweep.

On first launch or when adding a playlist, the worker queues the initial entries by default. Set `SKIP_BACKFILL=true` before the first scan to record those items as a baseline and pick up future additions. The worker resumes existing queues with either setting. To stage the initial queue without acquiring media, run `init`. Use `init --backfill` to explicitly queue a new playlist when `SKIP_BACKFILL=true`.

If a nonempty Liked Music scan reaches the last page below its reported count, the worker logs both counts and processes the rows it received. Status shows `last_full_scan_complete=false` and keeps the timestamp of the last complete scan. Kuma stays UP if the rest of the cycle is healthy. An intentional first-page check leaves full-scan status unchanged. During manual initialization, `init --allow-short-liked-baseline` explicitly accepts the shortfall. Malformed or missing continuation pages fail the scan and report DOWN during a worker cycle.

Removing a playlist from configuration preserves its history. Recreating the container after configuration changes preserves state when the same data bind is used.

## Commands and monitoring

| Command | Effect |
|---|---|
| `run` | Poll continuously, sleeping for `POLL_INTERVAL` after each cycle |
| `sync` | Perform one polling and delivery cycle |
| `init [--backfill] [--allow-short-liked-baseline]` | Apply the first-scan policy without acquisition or a health push. `--backfill` overrides `SKIP_BACKFILL` |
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

All five inclusion flags default to `true`. Set a flag to `false` to exclude that type.

| Type | Playlist entries |
|---|---|
| `INCLUDE_ATV` | Official catalog audio |
| `INCLUDE_OMV` | Official music video |
| `INCLUDE_UGC` | User-uploaded video |
| `INCLUDE_OFFICIAL_SOURCE_MUSIC` | YouTube Music's official-source music category |
| `INCLUDE_OTHER` | Entries without a recognized type after a successful lookup |

The filter uses the original entry before resolving a canonical match. With `INCLUDE_UGC=false`, for example, an upload stays excluded even if it has a catalog match. A previously excluded item can be queued when it appears in a later scan with its type enabled. Eligible entries use verified catalog metadata when available and fall back to the original video's audio, available title and channel, and verified thumbnail. Lookup failures still retry. `skip-video` preserves an explicit operator decision without counting it as a Kuma failure.

Pending backlog alone can remain UP. Retries, blocked work, and failed snapshots keep the result DOWN. Retries use capped exponential delay. An auth or rate-limit error defers additional work on the affected source until a later cycle. External operations are time-limited. Signals interrupt blocking runtime workers and prevent new jobs. Filesystem calls in an unresponsive kernel mount may still outlive the userspace deadline.

## Inspect state and retry delivery

`data/processed.state` is the readable ledger. Downloaded IDs have a delivery comment or an `alias_of=<canonical-ID>` entry. `baseline=<playlist>` entries suppress existing likes for that playlist only. `excluded=<type>` records a type filter decision, and `skipped` records an operator decision. These entries remain distinct from delivery counts. Normal delivery comments show final duration, codec, approximate container bitrate, audio preservation or conversion, cover dimensions, UTC handoff time, and filename.

`data/queue.state` contains queued, retrying and blocked jobs. The JSON file for each playlist, such as `data/playlists/LM.json`, holds the ordered IDs seen on the last full scan, the latest first-page IDs and reported count, and the scan timestamps and completeness. A first-page check leaves the full ordered list intact. The last health outcome is recorded in `data/health.json`.

State files have mode `0600`. Stop the worker before editing or copying them together. On the first write after upgrading, the worker migrates legacy `pending.state` jobs and playlist checkpoints and imports history from `downloaded.state` when needed. The old files remain available for recovery. To preserve conversion when upgrading a deployment that used `AUDIO_MODE=mp3`, set `TRANSCODE_CODEC=mp3`.

A delivery is recorded after the completed file is moved into the watch folder. If the worker is interrupted before recording it, the job remains queued. A retry leaves an identical file already at the destination in place and blocks on a different file. If the importer already consumed the file, the retry may hand it off again.

Before acquiring a track, the worker checks watch-folder filenames ending in its resolved video ID. A readable audio file with the same embedded source ID is recorded as `matched_existing` without changing the file. Earlier filename conflicts are rechecked at the start of each processing cycle. A matching file clears the block without another download. A conflicting file without a verified match remains blocked.

Use `status` to find a retrying or blocked ID. Check importer history before using `reconcile ID --mark-delivered`. To try again, resolve any conflicting destination and use `reconcile ID --retry`. Then run `sync` or wait for the worker.

## Audio conversion

The worker normally preserves yt-dlp's best available audio stream. It remuxes supported codecs when needed for tagging, such as WebM Opus to Ogg Opus. If a video only offers a combined stream, it extracts the audio. Unsupported native codecs report a clear block so you can decide whether to enable conversion.

Set `TRANSCODE_CODEC=aac` to standardize output to AAC-LC in M4A with the FFmpeg 9.1 NMR encoder, speed 0 and CBR. The default bitrate is `256k`. Set `TRANSCODE_CODEC=mp3` for LAME MP3 at `320k` by default, or set `TRANSCODE_BITRATE` explicitly. Both conversion presets re-encode audio, including sources already using the chosen codec. Conversion uses the remaining cycle budget, so long videos may need a larger budget and a corresponding Kuma interval. Conversion can help importer compatibility and cannot improve the source quality. Keep original and previously imported files when testing.

The pipeline compares container duration with catalog duration using the greater of five seconds or three percent, and fully decodes the output. Missing required catalog fields block publication. Disc numbering is omitted because the verified catalog shape provides no reliable values.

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

`make` and `make build` use Buildx to load `:build-amd64` and `:build-arm64` separately. Use native or emulated execution for both platforms. The build bypasses the cache so Python packages resolve from `requirements.in` each time. The Debian and Deno base digests, Debian archive timestamp, and per-platform [FFmpeg 9.1 binaries](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45) remain pinned. The validated lock records an earlier tested dependency set. Review upstream playlist, catalog, and EJS compatibility when resolved versions change. Builds use public package and image registries. Tests and the Compose smoke run both variants with pulls and container networking disabled. With both images already built, run `sh scripts/image.sh test ghcr.io/bobapplemac/yt-music-playlist-dl` and `sh scripts/image.sh smoke ghcr.io/bobapplemac/yt-music-playlist-dl` to skip the build. Run `sh tests/publish_smoke.sh` to exercise the release workflow with a local Git remote and fake Docker and registry. [Validated lock](requirements-validated.lock), [Docker multi-platform builds](https://docs.docker.com/build/building/multi-platform/)

Use the optional, Git-ignored `Makefile.local` for host-specific settings such as restoring emulation before Make targets run. With the classic Docker image store, the two local tags can share the same daemon as the deployment.

On a clean checkout, `make build` archives the commit and records its full SHA on each variant. Dirty working-tree builds are available for development. Both publishing targets require a clean checkout, a commit reachable from freshly fetched `origin/main`, and two local images built from that commit. They test both variants by image ID. Install `jq` for registry verification and sign Docker in with package write access. Set `IMAGE` and `SOURCE_URL` consistently across build and publish when targeting a fork. The source URL links the image package to its GitHub repository. [GHCR publishing](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#pushing-container-images)

`make publish` automatically reserves the next official `rN` as an annotated Git tag on `origin`. It uploads both variants under image-ID-based staging tags and assembles one GHCR release index from their manifest digests. It updates `:latest` to the verified index if the revision is still the highest. Coordinate official publishes so only one operator updates `:latest` at a time. `make publish-beta` uses `rN-beta.<12-character-sha>` for the upcoming official revision and leaves `:latest` unchanged. A beta and its official release can use the same pair of images. Compose selects the host variant from the shared release tag or index digest. [Release specification](RELEASE-SPEC.md)

If an upload is interrupted, rerun the same publish command with the original `:build-amd64` and `:build-arm64` images. The remote reservation records both image IDs. A rebuild that changes either image ID takes a new official number. Publishing a different pair under an already reserved beta name fails. Earlier official Git tags still count toward the sequence. Use `git fetch --tags origin` to bring the remote release tags into your checkout.

For development without Docker, install `requirements.in` in a Python 3.13 virtualenv and put FFmpeg and FFprobe 9.1 or later and Deno 2.6 or later on PATH. Run `PYTHONPATH=src python -m unittest discover -s tests -v`.

## Start a fresh pull

Stop the worker and archive `processed.state`, `queue.state`, `playlists/`, `health.json`, and any legacy `pending.state` or `downloaded.state` together before resetting. For a deployment coming from SQLite, archive `state.db` outside the active data directory or use a fresh data directory with the required credentials. The worker refuses to start with a legacy `state.db` in the active directory so it cannot silently forget earlier work. Keep credential backups private and preserve the original owner and file modes.

With fresh state, starting the worker queues the initial scan when `SKIP_BACKFILL` is unset or false. Run `docker compose run --rm yt-music-playlist-dl init --backfill` to stage it explicitly before starting the worker. Add `--allow-short-liked-baseline` if you want this initialization command to return success for a valid scan that ends short of the reported count.

Plan for collisions with files still in the watch folder and possible duplicates in the downstream library. A verified catalog source or original video is selected using the active playlist policy.

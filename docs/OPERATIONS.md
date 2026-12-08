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

Use browser headers from an authenticated YouTube Music POST. Run `docker compose run --rm yt-music-playlist-dl auth` in a terminal and follow the prompt. Paste the headers locally and finish with Ctrl-D. Terminal echo is disabled while reading. Keep the generated file under `/data` with mode `0600`. Replace it the same way when credentials expire. Use the account picker in your browser to select the intended account before copying the headers. [ytmusicapi browser authentication](https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html)

This implementation uses manual browser authentication. Cookie export for yt-dlp is separate and optional. If present, the Netscape-format cookie file at `YTDLP_COOKIE_FILE` must be private and owned by the service UID. The worker uses a disposable copy for each job. `test-auth` checks FFmpeg, FFprobe, Deno, the pinned EJS package and a private Liked Music response. Media access remains untested by this command.

Boolean values are `true` or `false`. List one or more IDs or YouTube/YouTube Music HTTPS playlist URLs separated by commas. Regular playlists always use full snapshots. Liked Music first initializes from all pages, then polls the first `LIKED_MUSIC_LIMIT` rows, up to 100. During outages or bursts, likes outside the window can be missed. Set `BACKFILL_EXISTING=true` before adding a new playlist only if the existing items should be eligible. `init` always baselines new playlists. Removing a playlist from configuration preserves its history. Recreating the container after configuration changes preserves state when the same data bind is used.

## Commands and monitoring

| Command | Effect |
|---|---|
| `run` | Poll continuously, sleeping for `POLL_INTERVAL` after each cycle |
| `sync` | Perform one polling and delivery cycle |
| `init` | Baseline each new playlist without media acquisition or a health push |
| `auth` | Write private browser credentials interactively |
| `test-auth` | Check local dependencies and private playlist access |
| `dry-run` | Print the unseen IDs and proposed disposition without writing state or acquiring |
| `status` | Show playlist timestamps, track counts, last health outcome, journal attention, and recent reconciliation |
| `reconcile DELIVERY_ID --mark-delivered` | Record an operator-confirmed delivery |
| `reconcile DELIVERY_ID --retry` | Explicitly allow another try after verifying the destination and downstream state |

Exit codes are 0 for success, 1 for operational failure, 2 for configuration or usage, and 3 for a busy manual mutating command. Poll and health results go to container logs. `status` shows the last completed poll per playlist and makes no next-poll prediction.

Create a Kuma **Push** monitor with a heartbeat interval of **1800 seconds**. With the default 300-second sleep and 900-second cycle budget, consecutive pushes can be up to about 1200 seconds apart. Leave **Retries** and **Resend Notification** at `0` for an immediate missed-heartbeat alert without recurring reminders. Leave **Upside Down Mode** unchecked and enable the notification channels you want.

Set `KUMA_ENABLED=true` and `KUMA_PUSH_URL` to the generated HTTPS URL in your private `config.env`. The service sets `status`, `msg`, and `ping` on each push. Reset the token before using a URL whose token appeared in a screenshot or was otherwise shared. Loopback HTTP is available for trusted local tests when explicitly enabled. Each enabled `run` or `sync` cycle attempts one push and records any push failure alongside the original outcome. Check for the first heartbeat after a cycle completes. Use a disposable monitor to verify DOWN and recovery.

Pending backlog alone can remain UP. Retries, blocked or uncertain work, and failed snapshots keep the result DOWN. Retries use capped exponential delay. An auth or rate-limit error defers additional work on the affected source until a later cycle. External operations are time-limited. Signals interrupt blocking runtime workers and prevent new jobs. Filesystem calls in an unresponsive kernel mount may still outlive the userspace deadline.

## Delivery recovery

Delivery means the application successfully handed the file to the watch directory. Import and upgrades are handled independently. The app flushes the completed stage and records its expected destination and SHA-256 before publishing. If it restarts with a prepared journal, it verifies a matching destination or resumes from a matching stage. A different destination blocks the job. If both paths are gone, the importer may have consumed the file between rename and state commit. The app reports `uncertain_delivery` and waits for operator reconciliation.

1. Use `status` to obtain the delivery ID, staged and final relative paths, digest, and reason.
2. Check importer history and the library. If handoff is confirmed, use `reconcile ID --mark-delivered`.
3. When you have established there is no downstream copy and want another handoff, resolve any destination conflict and use `reconcile ID --retry`. This flag is explicit authorization to try again. The command rejects a present destination or a mismatched stage. An intact prepared artifact is reused. When no journal exists, use the blocked job's original video ID to clear a retry cap.
4. Run `sync` or wait for the next worker cycle.

Always retain the original downstream file when testing upgrade eligibility. If native imports work but downstream upgrade requires MP3, set `AUDIO_MODE=mp3` for future jobs after testing. MP3 conversion uses 320 kbps and cannot improve fidelity. The default preserves supported codecs, including remuxing WebM Opus to Ogg Opus. The pipeline compares container duration with catalog duration using the greater of five seconds or three percent and fully decodes the output. Missing required catalog fields block publication. Disc numbering is omitted because the verified catalog shape provides no reliable values.

## Build and test

Docker uses pinned Debian and Deno image digests, Debian archive indexes dated `20261207T000000Z`, and a Python wheel lock with hashes. Refresh these deliberately. Review the pinned ytmusicapi playlist and catalog shapes and confirm yt-dlp's EJS requirement and Deno version. Update image digests and the Debian snapshot, regenerate the lock with Python 3.13, rebuild, rerun the offline suite, and repeat relevant authorized deployment checks. The build uses the public package and image registries. Test execution requires no network.

```sh
uv pip compile --python-version 3.13 --generate-hashes --upgrade requirements.in -o requirements.lock
docker build -t yt-music-playlist-dl:local .
docker run --rm --network none \
  --mount "type=bind,source=$PWD/tests,target=/app/tests,readonly" \
  --env PYTHONPATH=/app --entrypoint python yt-music-playlist-dl:local \
  -m unittest discover -s /app/tests -v
sh tests/container_smoke.sh
```

For development without Docker, install the hash lock in a Python 3.13 virtualenv and put FFmpeg, FFprobe and Deno 2.6 or later on PATH. Run `PYTHONPATH=src python -m unittest discover -s tests -v`.

Back up the SQLite file with SQLite's backup API or stop the service before a filesystem copy. Keep credentials separate from backups unless the backup destination is authorized for secrets. A stopped state directory can be restored with its original owner and modes. Preserve the state on updates. For an intentional reset, make a backup and use a fresh data directory. Backfill against existing library contents can create duplicates.

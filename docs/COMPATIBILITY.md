# Compatibility and release evidence

The initial offline implementation used public dependency registries and upstream documentation. The later authorized test deployment is recorded separately below.

## Phase 0

- The [archived Phase 0 Python 3.13 hash lock](requirements-validated.lock) resolves ytmusicapi 1.12.4, yt-dlp 2026.12.6, EJS 0.9.0, Mutagen 1.48.1, Requests 2.34.2, and Pillow 13.0.0. The installed yt-dlp wheel declares an exact EJS 0.9.0 dependency for the default extra. Its Python options use a dictionary for `js_runtimes`, and `remote_components=[]` disables remote solver fetches. Upstream documents Deno 2.3 or newer, and the EJS project currently lists 2.6 or newer. [yt-dlp EJS](https://github.com/yt-dlp/yt-dlp/wiki/EJS) · [EJS project](https://github.com/yt-dlp/ejs)
- Registry digests were verified with Docker pull. Debian 13 slim uses `sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0`. Deno 2.6.0 uses `sha256:e76562c56fbcbda664e9ca7dce0a934496401fe78c0f64d03f76b9b62b3064b8`.
- Inspected the locked ytmusicapi wheel's `mixins/playlists.py`, `parsers/playlists.py` and `continuations.py`. `get_liked_songs` authenticates and delegates to `get_playlist("LM", limit)`. `None` requests all rows, but the parser can stop on a missing/malformed continuation, and the normal limit is passed to the continuation loop after the first page. Header counts cannot independently establish completeness. The application uses the pinned request and row parser with explicit cursor and page validation. It preserves response order and caps LM after 100 rows by default. Live newest-first ordering remains unverified. More than 100 new likes between cycles can escape discovery. [ytmusicapi release](https://pypi.org/project/ytmusicapi/1.12.4/)
- Inspected the wheel's `mixins/browsing.py`, `parsers/search.py`, and `models/content/enums.py`. Playlist and search rows expose `videoType` when available. Player lookup exposes `videoDetails.videoId`, `lengthSeconds`, and can expose `musicVideoType`. ATV and OMV are official audio and video evidence respectively. UGC is not conclusive nonmusic evidence. The playlist row parser recognizes `MUSIC_PAGE_TYPE_NON_MUSIC_AUDIO_TRACK_PAGE` for items such as podcast episodes. `get_album` exposes album artists, thumbnails, year, and track rows with number and duration. The pinned parser can fill empty row artists from album artists, so catalog track credits take precedence. The inspected shape gives no reliable disc number or disc total.
- Mutagen supports MP4 cover atoms, ID3 APIC and Vorbis picture blocks. The DroppedNeedle documentation lists M4A and Opus support and describes FLAC/MP3 acquisition tiers. Flat single-track import, native-format upgrade eligibility, and retention on failed upgrade require an authorized instance test. [Mutagen](https://mutagen.readthedocs.io/en/latest/) · [DroppedNeedle library](https://droppedneedle.com/docs/library) · [DroppedNeedle downloads](https://www.droppedneedle.com/docs/downloads)
- Kuma's push router reads `status`, `msg` and `ping` from the query and sends JSON containing `ok`. An explicit `down` bypasses its retry logic in the inspected upstream source. [Kuma router](https://github.com/louislam/uptime-kuma/blob/master/server/routers/api-router.js)
- Linux no-clobber publication requires `renameat2(RENAME_NOREPLACE)` and cross-directory rename on the same mounted filesystem. The deployment must provision both siblings, and each worker cycle probes the actual directories. [Linux rename manual](https://man7.org/linux/man-pages/man2/rename.2.html)

## Executed verification

Verified on Linux amd64 on December 7, 2026 (America/New_York). The initial filesystem probe verified successful cross-directory file rename, preservation of an existing destination, and directory fsync. Generated tones and square synthetic artwork later verified the complete tag, probe and decode pipeline. The EJS test compared the packaged core and library SHA3-512 hashes with yt-dlp's expected hashes and loaded both in Deno with network and npm imports disabled.

The build used the signed Debian indexes at archive timestamp `20261207T000000Z`. The resulting image contained Python 3.13.5 (Debian `python3.13` package `3.13.5-2+deb13u5`), FFmpeg/FFprobe `7:7.1.6-0+deb13u1`, CA certificates `20250419+deb13u1`, and Deno 2.6.0. Docker Engine 26.1.5 and Compose 2.39.4 were used. `pip check` reported no broken requirements. [Debian snapshots](https://snapshot.debian.org/)

| Command | Observed result |
|---|---|
| `PYTHONPATH=src python -m unittest discover -s tests -q` with locked dependencies and verified FFmpeg/Deno on PATH | 42 passed |
| `docker build -t yt-music-playlist-dl:local .` | Built successfully, image ID `sha256:b8cf6a4680a2a32ef4a1367d126d6e3df73e3af23c0f798bf2c63eacea36fcda` |
| `docker run --rm --network none --mount "type=bind,source=$PWD/tests,target=/app/tests,readonly" --env PYTHONPATH=/app --entrypoint python yt-music-playlist-dl:local -m unittest discover -s /app/tests -v` | 42 passed with network disabled |
| `sh tests/container_smoke.sh` with the verified standalone Compose binary selected through `DOCKER_COMPOSE_BIN` | Passed with temporary bind sources and network disabled. Verified non-root configuration, init, capability drop, no published ports or named volumes, refusal to create a missing source, file rename and directory fsync, and 0600 SQLite state surviving separate containers |

## Acceptance results

| Gate | Result | Evidence |
|---|---|---|
| A01 | Pass | Fixtures covered full initialization, a one-request count-and-overlap check, and full pagination when the head and count disagree or the sweep is due |
| A02 | Pass | Malformed continuation and injected transaction failure left zero baseline rows and no initialized marker |
| A03 | Pass | An empty raw shelf initialized normally and a subsequent addition queued |
| A04 | Pass | Database reopen and separate Compose containers retained state. Alias restart produced one acquisition |
| A05 | Pass | Regular append beyond item 100 was detected and reorder produced no duplicate |
| A06 | Pass | Per-playlist baseline did not suppress a new addition elsewhere. Shared IDs produced one job |
| A07 | Pass | Backfill queued existing items on a new playlist while preserving prior baseline |
| A08 | Pass | Removal and readdition preserved baseline suppression and pending work |
| A09 | Pass | A retrying job remained due after it disappeared from Liked Music |
| A10 | Pass | Original types filtered before catalog matching. Eligible regular uploads and unmatched videos used original audio, and lookup failures propagated |
| A11 | Pass | Artist identity, version and duration checks guarded OMV resolution. ATV and OMV shared one handoff |
| A12 | Pass | Compilation album artist, multiple track artists, track number, total and year round-tripped |
| A13 | Pass | AAC, Opus, MP3, FLAC and Vorbis fixture codecs and artwork round-tripped. WebM Opus became Ogg Opus |
| A14 | Pass | Native fixtures stayed native. FFprobe confirmed the requested 192 kb/s MP3 stream and AAC-LC produced with the FFmpeg 9.1 NMR preset |
| A15 | Pass | Bad artwork, corrupt audio and duration mismatch rejected. Failed acquisition left import empty and recorded a retry |
| A16 | Pass | Hostile metadata produced a bounded filename. Untrusted artwork hosts were rejected and subprocess arguments were never shell-interpolated |
| A17 | Pass | The local import directory contained no stage file. Atomic publication exposed the complete 0640 artifact |
| A18 | Pass | Missing mount paths and injected EXDEV, permission and unsupported-rename failures stopped work. Compose rejected a missing bind source |
| A19 | Pass | An interrupted job stayed queued across restart. It was reacquired and handed off |
| A20 | Pass | After interruption between rename and recording, a byte-identical retry recorded the handoff without replacing the existing file |
| A21 | Pass | A simulated fast importer consumed an unrecorded handoff. The restarted worker delivered again. A saved downloaded ID suppressed a stale queue record |
| A22 | Pass | A destination conflict preserved both the existing file and staged artifact |
| A23 | Pass | Concurrent CLI sync returned exit 3 while the first process held the lock. Only the lock holder attempted a heartbeat |
| A24 | Pass | The successful job committed in a mixed cycle with one DOWN. Unavailable state also produced one DOWN |
| A25 | Pass | Injected auth and rate-limit errors deferred additional related work and sent DOWN |
| A26 | Pass | Failed mock push left the original outcome and committed state intact. Sync returned nonzero without logging the token |
| A27 | Pass | Empty successful cycle sent one mock UP. Push URL generation preserved other query parameters |
| A28 | Pass | SIGTERM woke the CLI during sleep and interrupted work without partial publication. Runtime child cancellation was also exercised |
| A29 | Pass | Status and dry-run left fresh and existing DB state unchanged and made no acquisition or push |
| A30 | Pass | Hash-locked build, dependency and EJS load checks, offline suite and Compose smoke passed on Linux amd64 |
| A31 | Pass | Invalid configuration and synthetic invalid browser headers failed without printing the credential value |
| A32 | Pass | A real subprocess hit the cycle deadline. Normal backlog stayed UP, exponential retry was capped, and unresolved retries stayed DOWN |
| A33 | Pass | Explicit retry preserved a conflicting destination. Marking the handoff delivered recorded the ID and stopped further attempts |
| A34 | Pending | No authorized DroppedNeedle instance was used |

## Authorized test deployment

A read-only private Liked Music probe passed using the operator's configured browser authentication. Full Liked Music initialization reached an apparent final page while the reported track count remained higher than the number of returned rows. An additional full initialization attempt produced the same failure. The service reported `playlist_count_short`, left the playlist uninitialized, and the worker was kept stopped. Private playlist access is verified for this deployment. Snapshot completeness, live newest-first ordering, and media access remain open.

The operator later authorized a baseline of the available Liked Music rows. Initialization recorded `baseline_complete=false` with zero queued tracks. The worker started under `/opt` and the first normal poll completed UP with Kuma disabled and zero eligible observations. The follow-up image passed 49 tests with Docker networking disabled, including strict and opt-in short playlist handling and the state schema upgrade. [Upstream report of shorter playlist snapshots](https://github.com/sigma67/ytmusicapi/issues/778)

### Deployment follow-up verification

The Docker build now resolves current Python wheels from `requirements.in`. The archived hashes record the tested Phase 0 dependency set. A cache-free build and the network-disabled Compose smoke passed after the build-policy change. The later video-artwork image built successfully and passed all 62 tests with Docker networking disabled. Run the suite using the Docker command in [Operations](OPERATIONS.md#build-and-test).

An authorized live test confirmed private playlist access and audio handoff to the watch folder. The operator-approved original-video path delivered audio and used local single-release tags where catalog album metadata was missing. YouTube Music supplied rectangular thumbnails for that path. The deployed retag operation embedded them and verified that the example's audio stream hash was unchanged.

The worker's terminal Kuma UP and DOWN pushes were acknowledged during the test deployment. The offline suite exercised progress pushes and confirmed that a progress heartbeat preserves DOWN when unresolved work exists. Importer pickup and upgrade eligibility remain deployment checks.

### Trusted Liked Music video fallback

All 64 tests passed with the edited source and tests mounted read-only in the published `r1` runtime and Docker networking disabled. Synthetic fixtures verified regular-video eligibility, channel and title tags, thumbnail selection and embedding, audio extraction from a combined stream, and delivery when a thumbnail is unavailable. Live validation of this change is pending.

### File-based state

A cache-free local build passed all 66 network-disabled unit and integration tests. The disposable Compose smoke and offline publishing guards passed independently. The CLI test queued all 175 rows in a synthetic short Liked Music initialization with explicit backfill. Fault tests exercised failure before handoff, failure after handoff before the downloaded list was saved, and restart after recording success before rewriting the queue. A fixture verified that the worker leaves a legacy `state.db` untouched and requires an explicit cutover. Live cutover and the fresh pull are pending.

With the delivery comments added, all 67 tests passed with the edited source mounted read-only in the `r2` runtime and Docker networking disabled. The tests read back comments from a synthetic handoff, checked short alias records and missing optional fields, and verified the reported media properties against generated audio and artwork.

The existing-file check passed all 69 tests with the edited source mounted read-only in the `r3` runtime and Docker networking disabled. Generated audio verified embedded source-ID checks across all supported containers, rejection of mismatched IDs and symlinks, and clearing a prior conflict without reacquisition.

### Playlist filtering and optional conversion

The retained FFmpeg 9.1 build packages `n9.1-7-gb19b76de55-20261130`. The Dockerfile verifies each architecture's archive by SHA-256. [Published FFmpeg archives](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45)

All 73 tests and the offline Compose smoke passed on both Linux AMD64 and ARM64. The offline publishing guards passed. Synthetic tests exercised first-run baselines, explicit backfill, short scans, migration from `downloaded.state`, preservation of queued jobs, filtering the original video type, and conversion with embedded tags. Live deployment of these revisions is pending.

After making preload the default and splitting the type flags, all 76 tests and the offline Compose smoke passed on both platforms. Fixtures confirmed default queuing of a 175-item snapshot, first-run opt-out, later delivery of new likes, a short initial scan, and each inclusion flag's default and opt-out.

After changing routine Liked Music polling, all 80 tests and the offline Compose smoke passed on both platforms. Fixtures verified the fast first-page check, immediate full pagination on anchor loss, the hourly sweep finding an older entry, and delivery from a short full scan without recording it as complete.

With per-playlist JSON caches and `queue.state`, all 81 offline tests and the Compose smoke passed on AMD64 and ARM64. Fixtures verified unchanged heads, verified prepends, count and order anomalies, configurable sweep timing, migration from `pending.state`, and a restart after queue persistence but before the playlist checkpoint was written.

The deployed `r5` worker reached the end of its Liked Music cursor sequence with 400 returned entries and a reported count of 445. The cause of the mismatch is unconfirmed. The health change passed all 81 tests on AMD64 and ARM64 using Docker with `--network none`, the edited source and tests mounted read-only at `/app` and `/offline-tests`, and `PYTHONPATH=/app python -m unittest discover -s /offline-tests -v`. Fixtures verified UP for both progress and terminal pushes after a clean short scan, and DOWN when a job was blocked during the same short scan. Live verification of the health change is pending.

## Release checklist

- [x] Pass A01–A33 offline or with the reproducible container and Compose checks above.
- [ ] On an authorized test account, verify complete LM and regular pagination, live newest-first LM ordering, actual album responses and artwork, and yt-dlp access to explicitly authorized canonical media. Exact live catalog shapes and extractable bitrates remain unverified. Unknown pagination and catalog shapes fail closed.
- [ ] On a disposable DroppedNeedle instance, feed authorized single-track M4A and Ogg Opus fixtures with cover art through the real watcher. Verify organization, upgrade eligibility, and retention if an upgrade is unavailable. Record the tested DroppedNeedle version and whether flat single-track import works.
- [ ] Verify missed-heartbeat detection and recovery with a disposable Kuma push monitor.
- [ ] Confirm copyright holder and year before publishing under MIT.

The offline results establish handoff behavior on the tested local filesystem. Deployment-dependent checks require authorization before accessing any account, importer, storage mount or monitor.

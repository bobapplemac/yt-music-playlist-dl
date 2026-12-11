# Acceptance checklist

All automated tests offline with fake playlist/catalog/acquisition/health adapters and temporary paths. Use generated tones and synthetic artwork for media tests. Live tests opt-in, no account/production side effects by default.

| ID | Scenario | Expected |
|---|---|---|
| A01 | New LM with 150+ items | Full baseline, zero downloads; next poll limited to 100 |
| A02 | Init pagination failure | No initialized marker or partial baseline |
| A03 | Valid empty playlist | Initializes normally; first addition queued |
| A04 | Rebuild/restart | State retained; no duplicate work |
| A05 | Regular playlist append/reorder | Full scan detects append; reorder no duplicate |
| A06 | Multiple playlists, shared IDs | One canonical job; baseline in A does not suppress new addition in B |
| A07 | Backfill true on new playlist | Existing eligible items queued; no reset of older playlists |
| A08 | Unliked/reliked or removed/readded | No deletion; same ID suppressed |
| A09 | Failed item ages out of last 100 | Durable pending job still retried |
| A10 | Nonmusic, official audio, OMV ambiguous, missing fields | Correct ignore/accept/block/retry distinctions |
| A11 | OMV and ATV alias | One canonical delivery; no title-only matching |
| A12 | Compilation and multiple artists | Correct album artist, track artist and optional tags |
| A13 | AAC, Opus, MP3 fixtures | Native codec preserved; correct extension/container and embedded artwork |
| A14 | MP3 fallback | Only when configured/needed; no lossy-to-FLAC |
| A15 | Bad art, corrupt audio, duration mismatch | Invalid catalog art or audio prevents publication and is retried or blocked. Original-video audio can publish when its optional thumbnail is unavailable |
| A16 | Hostile filename, metadata, URL | No traversal, shell execution, secret disclosure or arbitrary fetch |
| A17 | Watch folder sees only completed file | Atomic no-clobber handoff; no partial files |
| A18 | EXDEV / missing mount / unwritable dir | Fail closed; no copy or wrong-directory publish |
| A19 | Interruption before handoff | Persist the pending job and retry after restart |
| A20 | Interruption after handoff before recording success, destination exists | A byte-identical retry records success without replacing the existing file |
| A21 | Interruption after handoff before recording success, importer consumed file | A retry can hand off the file again. An already recorded ID takes precedence over a stale pending entry |
| A22 | Destination conflict | Never overwrite; operator intervention |
| A23 | Two simultaneous sync processes | One worker; busy command does not push health |
| A24 | Mixed success and error | One DOWN per cycle, successes committed |
| A25 | Auth error / rate limit | No aggressive retries; deferred work; DOWN |
| A26 | Kuma unreachable | Sanitized log, nonzero sync exit, state intact |
| A27 | Empty successful poll | One UP heartbeat |
| A28 | SIGTERM during sleep/processing | Timely shutdown or recoverable journal; no partial publish |
| A29 | Dry-run/status | No DB mutation, acquisition or health push |
| A30 | Container build | Fresh Python dependency resolution, Deno/EJS/FFmpeg available, nonroot, no exposed ports or named volumes |
| A31 | Invalid config/credentials | Clear failure, no secret output |
| A32 | Cycle budget and retry | Bounded time; pending normal backlog not an error; retry state stays DOWN |
| A33 | Operator resolution | Retry a blocked job or mark a confirmed handoff delivered. Existing different files stay protected |
| A34 | Actual DroppedNeedle instance | Authorized fixture single-track imports in M4A and Opus with artwork; eligibility for lossless upgrades tested; existing copy retained if none found |

Release gate: A01–A33 automated or documented reproducible checks, A34 explicitly reported as passed or pending deployment validation. Do not claim end-to-end compatibility until tested. Include test command and results in docs/COMPATIBILITY.md.

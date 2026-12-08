# Upstream references and Phase 0 checks

Reviewed 2026-12-07: yt-dlp EJS upstream documentation describes bundled solver package and supported runtimes (Deno >=2.3); DroppedNeedle v3.1.0 documentation lists native Opus/M4A and other audio support, but automated acquisition quality tiers are FLAC/MP3. Import compatibility does not prove upgrade eligibility.

- https://github.com/yt-dlp/yt-dlp/wiki/EJS
- https://github.com/yt-dlp/ejs
- https://github.com/yt-dlp/yt-dlp
- https://droppedneedle.com/docs/library
- https://www.droppedneedle.com/docs/downloads
- https://droppedneedle.com/docs/configuration

Agent must verify exact versions, API signatures and fixture response shapes for the following (not independently rechecked for this package):
- https://ytmusicapi.readthedocs.io/ (auth, complete playlist pagination, LM ordering, catalog fields, album metadata)
- https://github.com/sigma67/ytmusicapi
- https://mutagen.readthedocs.io/ (format-specific tagging)
- https://github.com/louislam/uptime-kuma (push monitor semantics and heartbeat)
- https://docs.docker.com/compose/ (bind mounts, signal handling, UID/GID)
- https://docs.python.org/3/library/sqlite3.html

Record pinned versions, exact API evidence, test commands/results, unresolved issues, and live-test authorization in COMPATIBILITY.md. No live credentials, actual downloads or DroppedNeedle/MooseFS integration tests were performed in preparing this seed.

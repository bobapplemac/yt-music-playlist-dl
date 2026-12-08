# yt-music-playlist-dl

A small Dockerized Python utility that watches YouTube Music playlists and delivers validated, tagged audio from authorized sources to a local import directory. Defaults to Liked Music (`LM`), forward-only. Designed to work with DroppedNeedle without depending on its API.

**Status:** specification-only repository seed; application not implemented. Start with `AGENTS.md`, `SPEC.md`, and `docs/ACCEPTANCE.md`. Templates are supplied for implementation, not a working deployment.

## Intended deployment

Clone into `/opt/yt-music-playlist-dl`. Copy `config.env.example` to `config.env`, create `data` and `output/{staging,import}`, set ownership to the chosen service UID/GID, and keep credentials private. `output` may be a symlink to a common storage directory (e.g. MooseFS); state should reside on local storage. Configure DroppedNeedle to watch only `output/import`. After implementation:

```sh
docker compose build
docker compose run --rm yt-music-playlist-dl auth
docker compose run --rm yt-music-playlist-dl test-auth
docker compose run --rm yt-music-playlist-dl init
docker compose up -d
docker compose exec yt-music-playlist-dl status
docker compose logs -f
```

`init` snapshots existing tracks without acquiring them. Subsequent additions are eligible. Use only media you have permission to download; a streaming subscription alone is not permission to export files. No DRM/access-control bypass, rate-limit evasion, or third-party acquisition service integration is in scope.

See `docs/OPERATIONS.md` for planned operational behavior and `docs/REFERENCES.md` for upstream validation tasks.

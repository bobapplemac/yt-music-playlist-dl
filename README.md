# yt-music-playlist-dl

A synchronous Python service that watches YouTube Music playlists and hands complete, tagged audio files to an independent importer. It defaults to Liked Music (`LM`) and records existing items as a baseline. Removals and reorders leave queued work and delivered files intact.

Configure only playlists whose eligible media you are authorized to download, including canonical audio selected for music-video aliases. If Liked Music contains mixed-rights material, use a dedicated playlist. A streaming subscription alone does not grant export rights.

## Run with Docker Compose

1. Copy `config.env.example` to `config.env` and set `YTMUSIC_PLAYLISTS`. Configure non-root `PUID` and `PGID` in Compose's `.env` or the shell when the defaults of 1000 are unsuitable.
2. Provision `data` on local storage and `output/staging` and `output/import` under one output mount. The service UID owns `data` with mode `0700`. Give the importer access to `output/import` through the shared group.
3. Configure browser authentication and take a baseline before starting the watcher.

```sh
docker compose build
docker compose run --rm yt-music-playlist-dl auth
docker compose run --rm yt-music-playlist-dl test-auth
docker compose run --rm yt-music-playlist-dl init
docker compose up -d
docker compose exec yt-music-playlist-dl status
```

The Compose service has no inbound ports and uses bind mounts. See [Operations](docs/OPERATIONS.md) for permissions, commands, build and test instructions, and delivery recovery. The [compatibility report](docs/COMPATIBILITY.md) maps every acceptance gate to its evidence. Live DroppedNeedle import and upgrade eligibility remain deployment checks.

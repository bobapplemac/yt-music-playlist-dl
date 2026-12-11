# yt-music-playlist-dl

A synchronous Python service that watches YouTube Music playlists and hands complete, tagged audio files to an independent importer. It defaults to Liked Music (`LM`) and records existing items as a baseline. Removals and reorders leave queued work and delivered files intact.

Configure only playlists whose eligible media you are authorized to download, including canonical audio selected for music-video aliases. If Liked Music contains mixed-rights material, use a dedicated playlist. A streaming subscription alone does not grant export rights.

## Run the published image

Copy [compose.yaml](compose.yaml) and [config.env.example](config.env.example) into a deployment directory. Rename the second file to `config.env`, make it private, and configure your playlists. Create `data` on local storage with mode `0700` and provision `output/staging` and `output/import` under one output mount. Set non-root `PUID` and `PGID` in your shell or Compose `.env` if your service uses IDs other than 1000. See [directory permissions](docs/OPERATIONS.md#provision-directories).

The default image is `ghcr.io/bobapplemac/yt-music-playlist-dl:latest`. Use `docker pull ghcr.io/bobapplemac/yt-music-playlist-dl:latest` to fetch it directly, or use Compose from the deployment directory.

```sh
docker compose pull
docker compose run --rm yt-music-playlist-dl auth
docker compose run --rm yt-music-playlist-dl test-auth
docker compose run --rm yt-music-playlist-dl init
docker compose up -d
docker compose exec yt-music-playlist-dl status
```

Choose a different package tag or digest with `YTMUSIC_IMAGE` in Compose's `.env` or your shell. If the package is private, sign in to `ghcr.io` with an account that can read it. [GitHub Container Registry authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#authenticating-to-the-container-registry)

## Build and publish from source

Clone the repository when developing or publishing an image.

```sh
make help
make test smoke
```

Use `make image` for a local build. To publish, start from a clean commit already on `origin/main` and sign Docker into `ghcr.io` with package write access. Run `make image TAG=r1` followed by `make publish TAG=r1` for the first release. Use the next integer for each new release. Publishing records an annotated Git tag on the source commit, tests and pushes the existing image, and updates `:latest`. The release number does not require a source commit. The image's source label links the package to this GitHub repository. First-time GHCR packages are private until their visibility is changed. [GitHub Container Registry publishing](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#pushing-container-images)

The Compose service has no inbound ports and uses bind mounts. See [Operations](docs/OPERATIONS.md) for permissions, commands, build and test instructions, and delivery recovery. The [compatibility report](docs/COMPATIBILITY.md) maps every acceptance gate to its evidence. Live DroppedNeedle import and upgrade eligibility remain deployment checks.

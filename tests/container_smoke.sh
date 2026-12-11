#!/bin/sh
set -eu

docker_bin="${DOCKER:-docker}"
image="${YTMUSIC_IMAGE:-yt-music-playlist-dl:local}"
test_platform="${YTMUSIC_TEST_PLATFORM:-}"
unset YTMUSIC_IMAGE

compose() {
    if [ -n "${DOCKER_COMPOSE_BIN:-}" ]; then
        "$DOCKER_COMPOSE_BIN" "$@"
    else
        "$docker_bin" compose "$@"
    fi
}

fixture="$(mktemp -d)"
trap 'rm -rf -- "$fixture"' EXIT
cp compose.yaml "$fixture/compose.yaml"
install -d -m 0700 "$fixture/data" "$fixture/output/staging" "$fixture/output/import"
printf '%s\n' KUMA_ENABLED=false > "$fixture/config.env"
export PUID="$(id -u)" PGID="$(id -g)"
test "$PUID" != 0
test "$PGID" != 0
cat > "$fixture/offline.yaml" <<'YAML'
services:
  yt-music-playlist-dl:
    network_mode: none
    pull_policy: never
YAML
case "$test_platform" in
    '') ;;
    linux/amd64|linux/arm64) printf '    platform: %s\n' "$test_platform" >> "$fixture/offline.yaml" ;;
    *) printf 'Unsupported smoke platform: %s\n' "$test_platform" >&2; exit 1 ;;
esac
project="ytm-smoke-$(basename "$fixture" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-')"
export COMPOSE_PROJECT_NAME="$project"
cd "$fixture"

if [ -n "$test_platform" ]; then
    "$docker_bin" image inspect --platform "$test_platform" "$image" > image.json
else
    "$docker_bin" image inspect "$image" > image.json
fi
compose config --format json > resolved.json
python3 - <<'PY'
import json
import os

with open("image.json") as file:
    image = json.load(file)[0]["Config"]
assert image["User"] == "1000:1000"
assert not image.get("ExposedPorts") and not image.get("Volumes")
with open("resolved.json") as file:
    config = json.load(file)
service = config["services"]["yt-music-playlist-dl"]
assert service["user"] == f"{os.environ['PUID']}:{os.environ['PGID']}"
assert service["init"] and service["cap_drop"] == ["ALL"]
assert "build" not in service
assert service["image"] == "ghcr.io/bobapplemac/yt-music-playlist-dl:latest"
assert not service.get("ports") and not config.get("volumes")
assert {mount["target"] for mount in service["volumes"]} == {"/data", "/output"}
assert all(mount["type"] == "bind" and not mount.get("bind", {}).get("create_host_path")
           for mount in service["volumes"])
PY

export YTMUSIC_IMAGE="$image"

fixture_run() {
    compose -f compose.yaml -f offline.yaml run --rm --no-deps "$@"
}

fixture_run yt-music-playlist-dl status
test ! -e data/processed.state
test ! -e data/queue.state
mv output output.saved
if fixture_run yt-music-playlist-dl status > missing-output.log 2>&1; then
    echo "Compose started with a missing bind source" >&2
    exit 1
fi
test ! -e output
mv output.saved output
fixture_run --entrypoint python yt-music-playlist-dl -c '
from config import Config, local_data, private
from delivery import validate_output
from state import State
from worker import dependencies
import os

os.umask(0o077)
config = Config.load()
private(config.data, directory=True)
local_data(config.data)
dependencies()
validate_output(config)
State(config.data).snapshot("LM", [], backfill=False)
'
fixture_run yt-music-playlist-dl status > status.json
python3 - <<'PY'
import json
with open("status.json") as file:
    status = json.load(file)
assert status["playlists"]["LM"]["initialized_at"] and status["tracks"]["pending"] == 0
PY
test "$(stat -c '%a' data/processed.state)" = 600
test "$(stat -c '%a' data/queue.state)" = 600
test "$(stat -c '%a' data/playlists/LM.json)" = 600
test -z "$(find output -mindepth 2 -print -quit)"
echo "Offline Compose smoke passed"

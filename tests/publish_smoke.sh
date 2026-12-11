#!/bin/sh
set -eu

fixture="$(mktemp -d)"
trap 'rm -rf -- "$fixture"' EXIT
mkdir "$fixture/work" "$fixture/work/scripts"
cp Makefile "$fixture/work/"
cp scripts/image.sh "$fixture/work/scripts/"
export DOCKER_TRACE="$fixture/trace"
export FAKE_IMAGE_STATE="$fixture/image"
docker_fake="$fixture/docker"
cat > "$docker_fake" <<'SH'
#!/bin/sh
set -eu
printf '%s\n' "$*" >> "$DOCKER_TRACE"
case "$1" in
    build)
        revision=
        for arg do
            case "$arg" in
                org.opencontainers.image.revision=*) revision="${arg#*=}" ;;
            esac
        done
        if [ -n "$revision" ]; then
            tar -xOf - marker.txt | grep -qx committed
        fi
        printf '%s\n' sha256:built "$revision" > "$FAKE_IMAGE_STATE"
        ;;
    image)
        test -f "$FAKE_IMAGE_STATE"
        case "$*" in
            *org.opencontainers.image.revision*) sed -n '2p' "$FAKE_IMAGE_STATE" ;;
            *) sed -n '1p' "$FAKE_IMAGE_STATE" ;;
        esac
        ;;
    run)
        case "${TEST_MODE:-pass}" in
            fail) exit 1 ;;
            retag) printf '%s\n' sha256:replacement > "$FAKE_IMAGE_STATE" ;;
        esac
        ;;
esac
SH
chmod +x "$docker_fake"

git init -q --bare "$fixture/origin"
cd "$fixture/work"
git init -q -b main
git config user.name "Offline fixture"
git config user.email fixture@example.invalid
printf 'committed\n' > marker.txt
git add .
git commit -qm "Fixture release"
git remote add origin "$fixture/origin"
git push -q origin main

run_make() {
    make "$1" DOCKER="$docker_fake" TAG=r1
}

reject_publish() {
    : > "$DOCKER_TRACE"
    if run_make publish > "$fixture/publish.log" 2>&1; then
        printf 'Publish unexpectedly succeeded.\n' >&2
        exit 1
    fi
    if grep -Eq '^(push|build) ' "$DOCKER_TRACE"; then
        printf 'Rejected publish attempted a build or push.\n' >&2
        exit 1
    fi
}

reject_publish
grep -q 'make image before publishing' "$fixture/publish.log"

printf 'local edit\n' > marker.txt
run_make image
reject_publish
grep -q 'clean Git working tree' "$fixture/publish.log"
git restore marker.txt
reject_publish
grep -q 'current clean commit' "$fixture/publish.log"

run_make image
git commit -q --allow-empty -m "Local-only commit"
reject_publish
grep -q 'not on origin/main' "$fixture/publish.log"
git push -q origin main
reject_publish
grep -q 'current clean commit' "$fixture/publish.log"

run_make image
TEST_MODE=fail reject_publish
grep -q '^run .*sha256:built ' "$DOCKER_TRACE"
TEST_MODE=retag reject_publish
grep -q 'image tag changed' "$fixture/publish.log"

run_make image
: > "$DOCKER_TRACE"
run_make publish
grep -q '^run .*sha256:built ' "$DOCKER_TRACE"
grep -qx 'push ghcr.io/bobapplemac/yt-music-playlist-dl:r1' "$DOCKER_TRACE"
test "$(tail -n 1 "$DOCKER_TRACE")" = 'push ghcr.io/bobapplemac/yt-music-playlist-dl:latest'
test "$(git rev-parse r1^{commit})" = "$(git rev-parse HEAD)"
git for-each-ref --format='%(contents)' refs/tags/r1 | grep -qx 'Image-ID: sha256:built'
git ls-remote --exit-code --refs origin refs/tags/r1 > /dev/null
run_make publish
if make publish DOCKER="$docker_fake" TAG=r3 > "$fixture/publish.log" 2>&1; then exit 1; fi
grep -q 'The next release is r2' "$fixture/publish.log"
printf '%s\n' sha256:replacement "$(git rev-parse HEAD)" > "$FAKE_IMAGE_STATE"
reject_publish
grep -q 'already reserved for a different commit or image' "$fixture/publish.log"
if grep -q '^build ' "$DOCKER_TRACE"; then
    exit 1
fi
echo 'Offline publish guards passed'

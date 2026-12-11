#!/bin/sh
set -eu

fixture="$(mktemp -d)"
trap 'rm -rf -- "$fixture"' EXIT
# Keep Git and registry fixtures local even if the surrounding checkout has a real origin.
export GIT_ALLOW_PROTOCOL=file
mkdir -p "$fixture/work/scripts" "$fixture/work/tests" "$fixture/images" "$fixture/registry"
cp Makefile "$fixture/work/"
cp scripts/image.sh "$fixture/work/scripts/"
cat > "$fixture/work/tests/container_smoke.sh" <<'SH'
#!/bin/sh
set -eu
printf 'compose %s %s\n' "$YTMUSIC_IMAGE" "$YTMUSIC_TEST_PLATFORM" >> "$DOCKER_TRACE"
SH
export DOCKER_TRACE="$fixture/trace"
export FAKE_IMAGES="$fixture/images"
export FAKE_REGISTRY="$fixture/registry"
export FIXTURE_ORIGIN="$fixture/origin"
docker_fake="$fixture/docker"
cat > "$docker_fake" <<'SH'
#!/bin/sh
set -eu
printf '%s\n' "$*" >> "$DOCKER_TRACE"

state_file() {
    printf '%s/%s\n' "$FAKE_IMAGES" "$(printf '%s' "$1" | tr / _)"
}

case "$1" in
    buildx)
        shift
        ;;
esac

case "$1" in
    build)
        [ "$2 $3" = '--load --platform' ]
        case "$4" in linux/amd64|linux/arm64) ;; *) exit 1 ;; esac
        platform="$4"
        [ "$5 $6 $7" = '--no-cache --provenance=false --sbom=false' ]
        revision=
        while [ "$#" -gt 1 ]; do
            case "$1" in
                org.opencontainers.image.revision=*) revision="${1#*=}" ;;
                --tag) reference="$2" ;;
            esac
            shift
        done
        if [ -n "$revision" ]; then
            [ "$1" = - ]
            tar -xOf - marker.txt | grep -qx committed
        else
            [ "$1" = . ]
        fi
        id="sha256:$(printf '%s:%s' "${BUILD_SEED:-built}" "$platform" | sha256sum | cut -d ' ' -f1)"
        printf '%s %s %s\n' "$platform" "$id" "$revision" > "$(state_file "$reference")"
        ;;
    image)
        case "$2" in
            inspect)
                case "$4" in
                    '{{.Id}}') cut -d ' ' -f 2 "$(state_file "$5")" ;;
                    '{{.Os}}/'*) cat "$(state_file "$5")" ;;
                    *) exit 1 ;;
                esac
                ;;
            tag)
                for arch in amd64 arm64; do
                    data="$(cat "$(state_file "$IMAGE:build-$arch")")"
                    case "$data" in
                        "linux/$arch $3 "*) printf '%s\n' "$data" > "$(state_file "$4")"; exit 0 ;;
                    esac
                done
                exit 1
                ;;
            push)
                [ "$3" = --platform ]
                read -r platform id revision < "$(state_file "$5")"
                [ "$platform" = "$4" ]
                arch="${platform#linux/}"
                git --git-dir="$FIXTURE_ORIGIN" for-each-ref --format='%(contents)' refs/tags |
                    grep -Fx "Image-ID-linux-$arch: $id" >/dev/null
                [ "${FAIL_PUSH:-}" != "$arch" ]
                digest="sha256:$(printf 'manifest:%s' "$id" | sha256sum | cut -d ' ' -f1)"
                printf '%s\n' "$arch" > "$FAKE_REGISTRY/$digest"
                printf '%s: digest: %s size: 1\n' "${5##*:}" "$digest"
                ;;
            *) exit 1 ;;
        esac
        ;;
    run)
        [ "$2 $3 $4 $5 $6 $7" = '--rm --pull never --network none --platform' ]
        arch="${8#linux/}"
        read -r platform id revision < "$(state_file "$IMAGE:build-$arch")"
        [ "$8" = "$platform" ] && [ "${15}" = "$id" ]
        case "${TEST_MODE:-pass}:$arch" in
            fail:arm64) exit 1 ;;
            retag:arm64) printf 'linux/arm64 sha256:replacement %s\n' "$revision" > "$(state_file "$IMAGE:build-arm64")" ;;
        esac
        ;;
    imagetools)
        case "$2" in
            inspect)
                [ "$3 $4" = '--format {{json .Manifest}}' ]
                name="${5##*:}"
                if [ "${INSPECT_ERROR:-}" = "$name" ]; then
                    printf '%s\n' 'registry access denied' >&2
                    exit 1
                fi
                if [ ! -f "$FAKE_REGISTRY/$name" ]; then
                    printf '%s\n' 'manifest unknown' >&2
                    exit 1
                fi
                if [ "${WRONG_MANIFEST:-}" = "$name" ]; then
                    jq '.manifests[1].digest = .manifests[0].digest' "$FAKE_REGISTRY/$name"
                else
                    cat "$FAKE_REGISTRY/$name"
                fi
                ;;
            create)
                [ "$3" = --tag ]
                name="${4##*:}"
                amd64="${5##*@}"
                if [ "$name" = latest ]; then
                    [ "$#" -eq 5 ]
                    cp "$FAKE_REGISTRY/$amd64.json" "$FAKE_REGISTRY/latest"
                else
                    [ "$#" -eq 6 ]
                    arm64="${6##*@}"
                    [ "$(cat "$FAKE_REGISTRY/$amd64")" = amd64 ]
                    [ "$(cat "$FAKE_REGISTRY/$arm64")" = arm64 ]
                    digest="sha256:$(printf '%s %s' "$amd64" "$arm64" | sha256sum | cut -d ' ' -f1)"
                    jq -cn --arg index "$digest" --arg amd "$amd64" --arg arm "$arm64" '
                        {digest: $index, manifests: [
                            {platform: {os:"linux", architecture:"amd64"}, digest:$amd},
                            {platform: {os:"linux", architecture:"arm64"}, digest:$arm}
                        ]}' > "$FAKE_REGISTRY/$name"
                    cp "$FAKE_REGISTRY/$name" "$FAKE_REGISTRY/$digest.json"
                fi
                ;;
            *) exit 1 ;;
        esac
        ;;
    *) exit 1 ;;
esac
SH
chmod +x "$docker_fake"

export IMAGE=ghcr.io/fixture/project
export SOURCE_URL=https://github.com/fixture/project
git init -q --bare "$FIXTURE_ORIGIN"
cd "$fixture/work"
git init -q -b main
git config user.name "Offline fixture"
git config user.email fixture@example.invalid
printf 'committed\n' > marker.txt
git add .
git commit -qm "Fixture release"
git remote add origin "$FIXTURE_ORIGIN"
git push -q origin main

run_make() {
    make DOCKER="$docker_fake" IMAGE="$IMAGE" SOURCE_URL="$SOURCE_URL" "$@"
}

reject_publish() {
    : > "$DOCKER_TRACE"
    if run_make "$1" > "$fixture/publish.log" 2>&1; then
        printf 'Publish unexpectedly succeeded.\n' >&2
        exit 1
    fi
    if grep -Eq '^(image (tag|push)|buildx (build|imagetools create)) ' "$DOCKER_TRACE"; then
        printf 'Rejected publish attempted a build, tag, or push.\n' >&2
        exit 1
    fi
}

publish() {
    : > "$DOCKER_TRACE"
    run_make "$1"
    if grep -q '^buildx build ' "$DOCKER_TRACE"; then
        printf 'Publish unexpectedly built an image.\n' >&2
        exit 1
    fi
}

check_registry_writes() {
    awk '$1 == "image" && $2 == "push" { print $5 }
         $1 == "buildx" && $2 == "imagetools" && $3 == "create" { print $5 }' \
        "$DOCKER_TRACE" > "$fixture/actual-writes"
    printf '%s\n' "$@" > "$fixture/expected-writes"
    diff -u "$fixture/expected-writes" "$fixture/actual-writes"
}

candidate_ids() {
    amd64_id="$(cut -d ' ' -f 2 "$FAKE_IMAGES/ghcr.io_fixture_project:build-amd64")"
    arm64_id="$(cut -d ' ' -f 2 "$FAKE_IMAGES/ghcr.io_fixture_project:build-arm64")"
    amd64_staging="$IMAGE:sha256-${amd64_id#sha256:}-amd64"
    arm64_staging="$IMAGE:sha256-${arm64_id#sha256:}-arm64"
}

check_reservation() {
    test "$(git --git-dir="$FIXTURE_ORIGIN" rev-parse "refs/tags/$1^{commit}")" = "$(git rev-parse HEAD)"
    note="$(git --git-dir="$FIXTURE_ORIGIN" for-each-ref --format='%(contents)' "refs/tags/$1")"
    test "$note" = "$(printf 'Release %s\n\nImage: %s:%s\nImage-ID-linux-amd64: %s\nImage-ID-linux-arm64: %s' \
        "$1" "$IMAGE" "$1" "$amd64_id" "$arm64_id")"
}

run_make help > "$fixture/help"
grep -q 'build .* (default)' "$fixture/help"
grep -q 'publish-beta ' "$fixture/help"
test ! -e "$DOCKER_TRACE"
reject_publish publish
grep -q 'missing linux/amd64' "$fixture/publish.log"

printf 'local edit\n' > marker.txt
: > "$DOCKER_TRACE"
run_make
for arch in amd64 arm64; do
    grep -Fqx "buildx build --load --platform linux/$arch --no-cache --provenance=false --sbom=false --build-arg SOURCE_URL=$SOURCE_URL --tag $IMAGE:build-$arch ." "$DOCKER_TRACE"
done
reject_publish publish
grep -q 'clean Git working tree' "$fixture/publish.log"
git restore marker.txt
reject_publish publish
grep -q 'current clean commit' "$fixture/publish.log"

run_make build
touch untracked.txt
reject_publish publish-beta
grep -q 'clean Git working tree' "$fixture/publish.log"
rm untracked.txt
git commit -q --allow-empty -m "Local-only commit"
reject_publish publish-beta
grep -q 'not on origin/main' "$fixture/publish.log"
git push -q origin main
reject_publish publish
grep -q 'current clean commit' "$fixture/publish.log"

run_make build
rm "$FAKE_IMAGES/ghcr.io_fixture_project:build-arm64"
reject_publish publish
grep -q 'missing linux/arm64' "$fixture/publish.log"
cp "$FAKE_IMAGES/ghcr.io_fixture_project:build-amd64" "$FAKE_IMAGES/ghcr.io_fixture_project:build-arm64"
reject_publish publish
grep -q 'not a valid linux/arm64 image' "$fixture/publish.log"
run_make build
candidate_ids
TEST_MODE=fail reject_publish publish
grep -F -- "--platform linux/amd64 --mount" "$DOCKER_TRACE" | grep -Fq "python $amd64_id "
grep -F -- "--platform linux/arm64 --mount" "$DOCKER_TRACE" | grep -Fq "python $arm64_id "
TEST_MODE=retag reject_publish publish-beta
grep -q 'candidate image changed' "$fixture/publish.log"
test -z "$(git ls-remote --tags origin)"

run_make test
DOCKER="$docker_fake" sh scripts/image.sh smoke "$IMAGE"
grep -Fqx "compose $IMAGE:build-amd64 linux/amd64" "$DOCKER_TRACE"
grep -Fqx "compose $IMAGE:build-arm64 linux/arm64" "$DOCKER_TRACE"
short_revision="$(git rev-parse HEAD | cut -c1-12)"
beta="r1-beta.$short_revision"
publish publish-beta
check_registry_writes "$amd64_staging" "$arm64_staging" "$IMAGE:$beta"
check_reservation "$beta"
publish publish-beta
check_registry_writes "$amd64_staging" "$arm64_staging"

BUILD_SEED=replacement run_make build
reject_publish publish-beta
grep -q "$beta is already reserved" "$fixture/publish.log"
run_make build
candidate_ids

: > "$DOCKER_TRACE"
if FAIL_PUSH=arm64 run_make publish > "$fixture/publish.log" 2>&1; then
    printf 'Failed ARM64 upload unexpectedly succeeded.\n' >&2
    exit 1
fi
check_registry_writes "$amd64_staging" "$arm64_staging"
test ! -e "$FAKE_REGISTRY/r1"
check_reservation r1
reserved_r1="$(git --git-dir="$FIXTURE_ORIGIN" rev-parse refs/tags/r1)"

: > "$DOCKER_TRACE"
if INSPECT_ERROR=r1 run_make publish > "$fixture/publish.log" 2>&1; then
    printf 'Registry inspection error unexpectedly succeeded.\n' >&2
    exit 1
fi
grep -q 'Could not verify whether' "$fixture/publish.log"
check_registry_writes "$amd64_staging" "$arm64_staging"

: > "$DOCKER_TRACE"
if WRONG_MANIFEST=r1 run_make publish > "$fixture/publish.log" 2>&1; then
    printf 'Registry manifest mismatch unexpectedly succeeded.\n' >&2
    exit 1
fi
grep -q 'does not reference both tested manifests' "$fixture/publish.log"
check_registry_writes "$amd64_staging" "$arm64_staging" "$IMAGE:r1"

# A fresh local Git repository must recover from the remote annotation alone.
git clone -q --no-local --no-tags --branch main "$FIXTURE_ORIGIN" "$fixture/retry"
cd "$fixture/retry"
git config user.name 'Offline retry'
git config user.email retry@example.invalid
if git cat-file -e "$reserved_r1" 2>/dev/null; then
    printf 'Retry fixture already has the remote tag object.\n' >&2
    exit 1
fi
publish publish
check_registry_writes "$amd64_staging" "$arm64_staging" "$IMAGE:latest"
cmp "$FAKE_REGISTRY/r1" "$FAKE_REGISTRY/latest"
check_reservation r1
test "$(git --git-dir="$FIXTURE_ORIGIN" rev-parse refs/tags/r1)" = "$reserved_r1"

BUILD_SEED=next run_make build
candidate_ids
next_beta="r2-beta.$short_revision"
publish publish-beta
check_registry_writes "$amd64_staging" "$arm64_staging" "$IMAGE:$next_beta"
check_reservation "$next_beta"
cmp "$FAKE_REGISTRY/r1" "$FAKE_REGISTRY/latest"
publish publish
check_registry_writes "$amd64_staging" "$arm64_staging" "$IMAGE:r2" "$IMAGE:latest"
cmp "$FAKE_REGISTRY/r2" "$FAKE_REGISTRY/latest"
check_reservation r2

run_make build
candidate_ids
publish publish
check_registry_writes "$amd64_staging" "$arm64_staging"
test -z "$(git ls-remote --refs --tags origin refs/tags/r3)"
printf '%s\n' 'Offline official and beta publish checks passed'

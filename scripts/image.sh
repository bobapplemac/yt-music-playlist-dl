#!/bin/sh
set -eu

docker_bin="${DOCKER:-docker}"
repository="$2"
architectures='amd64 arm64'

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

require_clean() {
    changes="$(git status --porcelain --untracked-files=all)"
    [ -z "$changes" ] || fail "Publishing requires a clean Git working tree."
}

test_image() {
    "$docker_bin" run --rm --pull never --network none --platform "$1" \
        --mount "type=bind,source=$PWD/tests,target=/app/tests,readonly" \
        --env PYTHONPATH=/app --entrypoint python "$2" \
        -m unittest discover -s /app/tests -v
}

image_id() {
    "$docker_bin" image inspect --format '{{.Id}}' "$1"
}

valid_digest() {
    printf '%s\n' "$1" | grep -Eq '^sha256:[0-9a-f]{64}$'
}

read_candidate() {
    platform="linux/$1"
    candidate="$repository:build-$1"
    details="$("$docker_bin" image inspect --format \
        '{{.Os}}/{{.Architecture}} {{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' \
        "$candidate")" || fail "The candidate is missing $platform. Build both images with make build."
    read -r image_platform id image_revision <<EOF
$details
EOF
    [ "$image_platform" = "$platform" ] && valid_digest "$id" || fail "$candidate is not a valid $platform image."
    if [ -n "${revision:-}" ] && [ "$image_revision" != "$revision" ]; then
        fail "Build $platform from the current clean commit before publishing."
    fi
    printf '%s\n' "$id"
}

read_candidates() {
    amd64_id="$(read_candidate amd64)"
    arm64_id="$(read_candidate arm64)"
}

check_candidates() {
    [ "$(image_id "$repository:build-amd64")" = "$amd64_id" ] &&
        [ "$(image_id "$repository:build-arm64")" = "$arm64_id" ] || fail "A candidate image changed during checks."
}

test_candidates() {
    printf '%s\n' 'Running the offline suite for linux/amd64.'
    test_image linux/amd64 "$amd64_id"
    printf '%s\n' 'Running the offline suite for linux/arm64.'
    test_image linux/arm64 "$arm64_id"
}

build_image() {
    arch="$1"
    shift
    "$docker_bin" buildx build --load --platform "linux/$arch" --no-cache --provenance=false --sbom=false \
        --build-arg "SOURCE_URL=$source_url" --tag "$repository:build-$arch" "$@"
}

release_tags() {
    git ls-remote --tags origin 'r*'
}

last_release_number() {
    awk '$2 ~ /^refs\/tags\/r[1-9][0-9]*$/ {
        number = substr($2, 12) + 0
        if (number > latest) latest = number
    } END { printf "%.0f\n", latest + 0 }'
}

release_note() {
    printf 'Release %s\n\nImage: %s:%s\nImage-ID-linux-amd64: %s\nImage-ID-linux-arm64: %s\n' \
        "$1" "$repository" "$1" "$amd64_id" "$arm64_id"
}

find_reservation() {
    # Only annotated tags peeled to this commit can match the candidate.
    candidates="$(printf '%s\n' "$tags" | awk -v revision="$revision" -v pattern="$release_pattern" '
        $1 == revision && $2 ~ /\^\{\}$/ {
            ref = substr($2, 1, length($2) - 3)
            if (ref ~ pattern) print ref
        }')"
    for ref in $candidates; do
        object="$(printf '%s\n' "$tags" | awk -v ref="$ref" '$2 == ref { print $1 }')"
        if ! git cat-file -e "$object^{tag}" 2>/dev/null; then
            git fetch --no-tags --no-write-fetch-head origin "$ref" >&2 || return 1
        fi
        annotation="$(git cat-file tag "$object")" || return 1
        name="${ref#refs/tags/}"
        if [ "$(printf '%s\n' "$annotation" | sed '1,/^$/d')" = "$(release_note "$name")" ]; then
            printf '%s\n' "$name"
            return
        fi
    done
}

reserve_release() {
    tags="$(release_tags)"
    release_pattern='^refs/tags/r[1-9][0-9]*$'
    if [ "$mode" = publish-beta ]; then
        release_pattern='^refs/tags/r[1-9][0-9]*-beta\.[0-9a-f]{12}$'
    fi
    release="$(find_reservation)"
    [ -z "$release" ] || return 0

    highest="$(printf '%s\n' "$tags" | last_release_number)"
    release="r$((highest + 1))"
    if [ "$mode" = publish-beta ]; then
        short_revision="$(printf '%.12s' "$revision")"
        release="$release-beta.$short_revision"
    fi
    release_ref="refs/tags/$release"
    if printf '%s\n' "$tags" | awk -v ref="$release_ref" '
        $2 == ref { found = 1 } END { exit !found }'; then
        fail "$release is already reserved for a different commit or image. Retry with its original build."
    fi

    # Create the tag object without a local ref. Only a successful remote push reserves it.
    tagger="$(git var GIT_COMMITTER_IDENT)"
    tag_object="$(
        printf 'object %s\ntype commit\ntag %s\ntagger %s\n\n' "$revision" "$release" "$tagger"
        release_note "$release"
    )"
    object="$(printf '%s\n' "$tag_object" | git mktag)"
    git -c push.followTags=false push origin "$object:$release_ref" ||
        fail "Could not reserve $release on origin. Check the push error and rerun to refresh release tags."
}

upload_variant() {
    arch="$1"
    id="$2"
    staging="$repository:sha256-${id#sha256:}-$arch"
    "$docker_bin" image tag "$id" "$staging" >&2 || return 1
    [ "$(image_id "$staging")" = "$id" ] || fail "Staging tag $staging changed before upload."
    uploaded="$("$docker_bin" image push --platform "linux/$arch" "$staging")" || return 1
    printf '%s\n' "$uploaded" >&2
    manifest_digest="$(printf '%s\n' "$uploaded" | awk '$2 == "digest:" { print $3 }')"
    valid_digest "$manifest_digest" || fail "Could not identify the uploaded linux/$arch manifest digest."
    printf '%s\n' "$manifest_digest"
}

inspect_registry() {
    "$docker_bin" buildx imagetools inspect --format '{{json .Manifest}}' "$1"
}

assemble_release() {
    destination="$repository:$release"
    if manifest="$(inspect_registry "$destination" 2>"$inspect_error")"; then
        :
    elif grep -Eqi 'manifest unknown|manifest_unknown|: not found[[:space:]]*$' "$inspect_error"; then
        "$docker_bin" buildx imagetools create --tag "$destination" \
            "$repository@$amd64_manifest" "$repository@$arm64_manifest" >&2 || return 1
        manifest="$(inspect_registry "$destination")" || return 1
    else
        cat "$inspect_error" >&2
        fail "Could not verify whether $destination already exists."
    fi
    printf '%s\n' "$manifest" | jq -er --arg amd64 "$amd64_manifest" --arg arm64 "$arm64_manifest" '
        select(([.manifests[] | {os: .platform.os, arch: .platform.architecture, digest}] | sort_by(.arch))
            == [{os:"linux", arch:"amd64", digest:$amd64}, {os:"linux", arch:"arm64", digest:$arm64}])
        | .digest | select(test("^sha256:[a-f0-9]{64}$"))' ||
        fail "Registry tag $destination does not reference both tested manifests."
}

case "$1" in
    build)
        source_url="$3"
        changes="$(git status --porcelain --untracked-files=all)"
        if [ -n "$changes" ]; then
            printf '%s\n' 'Building from the working tree for local development.'
            for arch in $architectures; do build_image "$arch" .; done
        else
            revision="$(git rev-parse HEAD)"
            archive="$(mktemp)"
            trap 'rm -f -- "$archive"' EXIT
            git archive --format=tar --output="$archive" "$revision"
            for arch in $architectures; do
                build_image "$arch" --label "org.opencontainers.image.revision=$revision" - < "$archive"
            done
        fi
        read_candidates
        ;;
    test)
        read_candidates
        test_candidates
        check_candidates
        ;;
    smoke)
        read_candidates
        for arch in $architectures; do
            check_candidates
            YTMUSIC_IMAGE="$repository:build-$arch" YTMUSIC_TEST_PLATFORM="linux/$arch" sh tests/container_smoke.sh
        done
        check_candidates
        ;;
    publish|publish-beta)
        mode="$1"
        command -v jq >/dev/null || fail "Publishing requires jq to verify registry manifests."
        require_clean
        revision="$(git rev-parse HEAD)"
        git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main
        git merge-base --is-ancestor "$revision" refs/remotes/origin/main ||
            fail "The checked-out commit is not on origin/main."

        read_candidates
        test_candidates
        require_clean
        [ "$(git rev-parse HEAD)" = "$revision" ] || fail "The checked-out commit changed during tests."
        check_candidates
        reserve_release
        amd64_manifest="$(upload_variant amd64 "$amd64_id")"
        arm64_manifest="$(upload_variant arm64 "$arm64_id")"
        inspect_error="$(mktemp)"
        trap 'rm -f -- "$inspect_error"' EXIT
        index="$(assemble_release)"

        if [ "$mode" = publish ]; then
            tags="$(release_tags)"
            if [ "$release" = "r$(printf '%s\n' "$tags" | last_release_number)" ]; then
                "$docker_bin" buildx imagetools create --tag "$repository:latest" "$repository@$index"
                latest="$(inspect_registry "$repository:latest" | jq -er '.digest')"
                [ "$latest" = "$index" ] || fail "Registry tag $repository:latest does not reference the verified index $index."
            fi
        fi
        ;;
    *)
        fail "Unknown image operation."
        ;;
esac

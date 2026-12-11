#!/bin/sh
set -eu

docker_bin="${DOCKER:-docker}"
reference="$2"

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

require_clean() {
    changes="$(git status --porcelain --untracked-files=all)"
    [ -z "$changes" ] || fail "Publishing requires a clean Git working tree."
}

test_image() {
    "$docker_bin" run --rm --pull never --network none \
        --mount "type=bind,source=$PWD/tests,target=/app/tests,readonly" \
        --env PYTHONPATH=/app --entrypoint python "$1" \
        -m unittest discover -s /app/tests -v
}

image_id() {
    "$docker_bin" image inspect --format '{{.Id}}' "$1"
}

release_tags() {
    git ls-remote --refs --tags origin 'r*'
}

last_release_number() {
    awk '$2 ~ /^refs\/tags\/r[1-9][0-9]*$/ {
        number = substr($2, 12) + 0
        if (number > latest) latest = number
    } END { printf "%.0f\n", latest + 0 }'
}

reserve_release() {
    tags="$(release_tags)"
    release_ref="refs/tags/$release"
    release_note="$(printf 'Release %s\n\nImage: %s\nImage-ID: %s' "$release" "$reference" "$built_id")"
    if printf '%s\n' "$tags" | awk -v ref="$release_ref" '
            $2 == ref { found = 1 } END { exit !found }'; then
        git fetch --no-tags origin "$release_ref:$release_ref"
    else
        next="$(printf '%s\n' "$tags" | last_release_number)"
        next="r$((next + 1))"
        [ "$release" = "$next" ] || fail "The next release is $next."
        if ! git show-ref --verify --quiet "$release_ref"; then
            git tag -a -m "$release_note" "$release" "$revision"
        fi
    fi
    [ "$(git rev-parse "$release_ref^{commit}")" = "$revision" ] &&
        [ "$(git for-each-ref --format='%(contents)' "$release_ref")" = "$release_note" ] ||
        fail "$release is already reserved for a different commit or image. Use its original build or the next release."
    git push origin "$release_ref:$release_ref"
}

case "$1" in
    image)
        changes="$(git status --porcelain --untracked-files=all)"
        if [ -n "$changes" ]; then
            printf '%s\n' 'Building from the working tree for local development.'
            "$docker_bin" build --no-cache --build-arg "SOURCE_URL=$3" --tag "$reference" .
        else
            revision="$(git rev-parse HEAD)"
            archive="$(mktemp)"
            trap 'rm -f -- "$archive"' EXIT
            git archive --format=tar --output="$archive" "$revision"
            "$docker_bin" build --no-cache --build-arg "SOURCE_URL=$3" \
                --label "org.opencontainers.image.revision=$revision" --tag "$reference" - < "$archive"
        fi
        ;;
    test)
        test_image "$reference"
        ;;
    publish)
        release="${reference##*:}"
        printf '%s\n' "$release" | grep -Eq '^r[1-9][0-9]*$' ||
            fail "Publish with a release tag such as TAG=r1."
        require_clean
        revision="$(git rev-parse HEAD)"
        git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main
        git merge-base --is-ancestor "$revision" refs/remotes/origin/main ||
            fail "The checked-out commit is not on origin/main."

        built_id="$(image_id "$reference")" ||
            fail "Build $reference with make image before publishing."
        built_revision="$("$docker_bin" image inspect \
            --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$built_id")"
        [ "$built_revision" = "$revision" ] ||
            fail "Build $reference with make image from the current clean commit before publishing."

        test_image "$built_id"
        require_clean
        [ "$(git rev-parse HEAD)" = "$revision" ] || fail "The checked-out commit changed during tests."
        [ "$(image_id "$reference")" = "$built_id" ] || fail "The image tag changed during tests."
        reserve_release
        [ "$(image_id "$reference")" = "$built_id" ] || fail "The image tag changed before push."
        "$docker_bin" push "$reference"

        tags="$(release_tags)"
        if [ "$release" = "r$(printf '%s\n' "$tags" | last_release_number)" ]; then
            latest="${reference%:*}:latest"
            "$docker_bin" tag "$built_id" "$latest"
            "$docker_bin" push "$latest"
        fi
        ;;
    *)
        fail "Unknown image operation."
        ;;
esac

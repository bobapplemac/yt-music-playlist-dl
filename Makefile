.DEFAULT_GOAL := build

-include Makefile.local

DOCKER ?= docker
IMAGE ?= ghcr.io/bobapplemac/yt-music-playlist-dl
SOURCE_URL ?= https://github.com/bobapplemac/yt-music-playlist-dl

.PHONY: help build test smoke publish publish-beta

help:
	@printf '%s\n' \
	  'Usage: make [target] [VARIABLE=value ...]' \
	  '' \
	  'Targets' \
	  '  build         Build local :build-amd64 and :build-arm64 images (default).' \
	  '  help          Show all targets and options.' \
	  '  test          Build and run offline tests on both platforms.' \
	  '  smoke         Build and check both platforms and the release workflow offline.' \
	  '  publish       Test both local images and publish the next combined official release.' \
	  '  publish-beta  Test both local images and publish a combined beta.' \
	  '' \
	  'Options' \
	  '  IMAGE           Image repository (default ghcr.io/bobapplemac/yt-music-playlist-dl).' \
	  '  SOURCE_URL      GitHub source URL for the image label (default this repo).' \
	  '  DOCKER          Docker executable (default docker).' \
	  '  DOCKER_COMPOSE_BIN  Optional standalone Compose executable for smoke.'

build:
	DOCKER="$(DOCKER)" sh scripts/image.sh build "$(IMAGE)" "$(SOURCE_URL)"

test: build
	DOCKER="$(DOCKER)" sh scripts/image.sh test "$(IMAGE)"

smoke: build
	sh tests/publish_smoke.sh
	DOCKER="$(DOCKER)" DOCKER_COMPOSE_BIN="$(DOCKER_COMPOSE_BIN)" sh scripts/image.sh smoke "$(IMAGE)"

publish publish-beta:
	DOCKER="$(DOCKER)" sh scripts/image.sh "$@" "$(IMAGE)"

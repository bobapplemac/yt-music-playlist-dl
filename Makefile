.DEFAULT_GOAL := help

DOCKER ?= docker
IMAGE ?= ghcr.io/bobapplemac/yt-music-playlist-dl
TAG ?= latest
SOURCE_URL ?= https://github.com/bobapplemac/yt-music-playlist-dl

.PHONY: help image build test smoke publish

help:
	@printf '%s\n' \
	  'Usage: make [target] [VARIABLE=value ...]' \
	  '' \
	  'Targets' \
	  '  help       Show all targets and options (default).' \
	  '  image      Build a Docker image from scratch.' \
	  '  build      Alias for image.' \
	  '  test       Build and run the tests in a network-disabled container.' \
	  '  smoke      Build and check the deployment and publishing workflow offline.' \
	  '  publish    Test the existing image and publish the next r-number release.' \
	  '' \
	  'Options' \
	  '  IMAGE           Image repository (default ghcr.io/bobapplemac/yt-music-playlist-dl).' \
	  '  TAG             Image tag (default latest for local builds, r-number required to publish).' \
	  '  SOURCE_URL      GitHub source URL for the image label (default this repo).' \
	  '  DOCKER          Docker executable (default docker).' \
	  '  DOCKER_COMPOSE_BIN  Optional standalone Compose executable for smoke.'

image:
	DOCKER="$(DOCKER)" sh scripts/image.sh image "$(IMAGE):$(TAG)" "$(SOURCE_URL)"

build: image

test: image
	DOCKER="$(DOCKER)" sh scripts/image.sh test "$(IMAGE):$(TAG)"

smoke: image
	sh tests/publish_smoke.sh
	DOCKER="$(DOCKER)" DOCKER_COMPOSE_BIN="$(DOCKER_COMPOSE_BIN)" YTMUSIC_IMAGE="$(IMAGE):$(TAG)" sh tests/container_smoke.sh

publish:
	DOCKER="$(DOCKER)" sh scripts/image.sh publish "$(IMAGE):$(TAG)"

FROM denoland/deno:bin-2.6.0@sha256:e76562c56fbcbda664e9ca7dce0a934496401fe78c0f64d03f76b9b62b3064b8 AS deno
FROM debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS debian-snapshot

# Pin the signed Debian indexes as well as the base image. Disable their age
# check for this immutable archive. Signature and package hashes stay required.
RUN rm /etc/apt/sources.list.d/debian.sources \
    && printf '%s\n' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261207T000000Z/ trixie main' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261207T000000Z/ trixie-updates main' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20261207T000000Z/ trixie-security main' \
       > /etc/apt/sources.list

FROM debian-snapshot AS ffmpeg
ARG TARGETARCH
# Use a retained month-end release. Daily BtbN archives are pruned.
RUN apt-get -o Acquire::Retries=2 update \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && case "${TARGETARCH}" in \
         amd64) platform=linux64; sha=bf268ec74d429d326b1aabcce78012d463f383ada0a2d1c438f9343a753cb1d6 ;; \
         arm64) platform=linuxarm64; sha=73e935cda863b75a3b6d7ff9e4ce69c6a07620de345f6bca4d4a1052ae011f34 ;; \
         *) exit 1 ;; \
       esac \
    && artifact="ffmpeg-n9.1-7-gb19b76de55-${platform}-lgpl-9.1" \
    && curl --fail --silent --show-error --location --retry 2 -o /tmp/ffmpeg.tar.xz \
       "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/${artifact}.tar.xz" \
    && printf '%s  %s\n' "$sha" /tmp/ffmpeg.tar.xz | sha256sum --check --strict \
    && tar -xJf /tmp/ffmpeg.tar.xz -C /tmp "${artifact}/bin/ffmpeg" "${artifact}/bin/ffprobe" "${artifact}/LICENSE.txt" \
    && install -D "/tmp/${artifact}/bin/ffmpeg" /opt/ffmpeg/ffmpeg \
    && install -D "/tmp/${artifact}/bin/ffprobe" /opt/ffmpeg/ffprobe \
    && install -m 0644 "/tmp/${artifact}/LICENSE.txt" /opt/ffmpeg/LICENSE.txt

FROM debian-snapshot
ARG SOURCE_URL=https://github.com/bobapplemac/yt-music-playlist-dl
LABEL org.opencontainers.image.source="${SOURCE_URL}"
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=ffmpeg /opt/ffmpeg /opt/ffmpeg

RUN apt-get -o Acquire::Retries=2 update \
    && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:/opt/ffmpeg:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /app
COPY requirements.in .
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: -r requirements.in \
    && pip check
COPY src/ /app/
USER 1000:1000
ENTRYPOINT ["python", "/app/main.py"]
CMD ["run"]

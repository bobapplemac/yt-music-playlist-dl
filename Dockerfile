FROM denoland/deno:bin-2.6.0@sha256:e76562c56fbcbda664e9ca7dce0a934496401fe78c0f64d03f76b9b62b3064b8 AS deno
FROM debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
ARG SOURCE_URL=https://github.com/bobapplemac/yt-music-playlist-dl
LABEL org.opencontainers.image.source="${SOURCE_URL}"

COPY --from=deno /deno /usr/local/bin/deno

# Pin the signed Debian indexes as well as the base image. Disable their age
# check for this immutable archive. Signature and package hashes stay required.
RUN rm /etc/apt/sources.list.d/debian.sources \
    && printf '%s\n' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261207T000000Z/ trixie main' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/20261207T000000Z/ trixie-updates main' \
       'deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/20261207T000000Z/ trixie-security main' \
       > /etc/apt/sources.list \
    && apt-get -o Acquire::Retries=2 update \
    && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /app
COPY requirements.in .
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: -r requirements.in \
    && pip check
COPY src/ /app/
USER 1000:1000
ENTRYPOINT ["python", "/app/main.py"]
CMD ["run"]

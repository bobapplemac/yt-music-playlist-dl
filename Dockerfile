# Starter template: Phase 0 must pin image digests, Deno version and lock dependencies.
# Intentionally not buildable until requirements.lock and src/ exist.
FROM denoland/deno:bin-2.6.0 AS deno
FROM debian:13-slim
COPY --from=deno /deno /usr/local/bin/deno
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /app
COPY requirements.lock .
RUN pip install --require-hashes -r requirements.lock
COPY src/ /app/
USER 1000:1000
ENTRYPOINT ["python", "/app/main.py"]
CMD ["run"]

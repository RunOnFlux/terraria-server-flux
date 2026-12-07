# Terraria dedicated server for Flux: vanilla and TShock in one image. See README.md.
#
# Neither server is baked in: the supervisor downloads the edition and version asked for onto the
# data volume, so a new Terraria release needs no new image. The base is the .NET runtime TShock
# needs; vanilla brings its own Mono. CI pins the base to the digest it resolved
# (.github/ci/needs-rebuild.sh).
ARG BASE_IMAGE=mcr.microsoft.com/dotnet/runtime:9.0-bookworm-slim
FROM ${BASE_IMAGE}

ARG DEBIAN_FRONTEND=noninteractive
ARG FLUX_IMAGE_VERSION=dev

# python3, NOT python3-minimal: the supervisor needs json, zipfile, tarfile, urllib, http.server.
RUN apt-get update -y && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends ca-certificates python3 tzdata && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

COPY scripts/fluxterraria.py /opt/flux/
RUN chmod 0755 /opt/flux/fluxterraria.py && \
    ln -s /opt/flux/fluxterraria.py /usr/local/bin/flux-terraria

ENV FLUX_IMAGE_VERSION=${FLUX_IMAGE_VERSION} PYTHONUNBUFFERED=1

VOLUME ["/tshock", "/plugins"]

EXPOSE 7777/tcp 7777/udp 7878/tcp

HEALTHCHECK --interval=60s --timeout=15s --start-period=15m --retries=3 \
    CMD flux-terraria status | grep -Eq '"state": "(running|installing|starting|restarting|blocked)"' || exit 1

# ENTRYPOINT, so a spec's `commands` (the launch arguments TShock servers already carry) arrive as
# arguments to the supervisor instead of replacing it.
ENTRYPOINT ["/opt/flux/fluxterraria.py"]

# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

ARG PYTHON_IMAGE=public.ecr.aws/docker/library/python
ARG PYTHON_VERSION=3.14-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv
ARG UV_VERSION=0.11
# deno runtime, for yt-dlp
ARG DENO_IMAGE=denoland/deno
ARG DENO_VERSION=bin-2.7.14@sha256:4c99106eadea6645640dacf35967c97ae34814d54fc417f4f9e9746245e8633f

FROM ${UV_IMAGE}:${UV_VERSION} AS uv
FROM ${DENO_IMAGE}:${DENO_VERSION} AS deno
FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS builder

ENV DEBIAN_FRONTEND=noninteractive
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    pkg-config \
    portaudio19-dev

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /code
ENV UV_CACHE_DIR=/root/.cache/uv \
    UV_COMPILE_BYTECODE=1 \
    UV_FROZEN=1 \
    UV_LINK_MODE=copy \
    UV_NO_MANAGED_PYTHON=1 \
    UV_PROJECT_ENVIRONMENT=/code/.venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_REQUIRE_HASHES=1 \
    UV_VERIFY_HASHES=1 \
    VIRTUAL_ENV=/code/.venv

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=/code/uv.lock \
    --mount=type=bind,source=pyproject.toml,target=/code/pyproject.toml \
    uv sync --no-install-project --no-dev

COPY tools/cyberdrop/pyproject.toml tools/cyberdrop/uv.lock /opt/cyberdrop/
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=/opt/cyberdrop/.venv uv sync --project /opt/cyberdrop --no-install-project --no-dev

FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS jbig2enc
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake libleptonica-dev pkg-config

ADD --checksum=sha256:2914e156b203c63d157d368be3d17f6c35ef7a460ce48101347b6e31fcfc9b61 \
    https://codeload.github.com/agl/jbig2enc/tar.gz/309b2d55c7dfdcf0ab6afccb6d88834afc0bf2c0 /tmp/jbig2enc.tar.gz
RUN mkdir /tmp/jbig2enc \
    && tar -xzf /tmp/jbig2enc.tar.gz -C /tmp/jbig2enc --strip-components=1 \
    && cmake -S /tmp/jbig2enc -B /tmp/jbig2enc/build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
    && cmake --build /tmp/jbig2enc/build --target jbig2 --parallel 2 \
    && /tmp/jbig2enc/build/jbig2 --version

FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS runtime

ARG UID=1000
ARG GID=1000

ENV DEBIAN_FRONTEND=noninteractive
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    ( \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
    sed -i 's/^Components: main$/Components: main contrib non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources; \
    else \
    echo 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] http://deb.debian.org/debian bookworm main contrib non-free non-free-firmware' > /etc/apt/sources.list.d/nonfree.list; \
    fi \
    ) \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
    aria2 \
    bash \
    brotli \
    curl \
    ffmpeg \
    findutils \
    ghostscript \
    jq \
    liblept5 \
    libportaudio2 \
    mime-support \
    p7zip-full \
    p7zip-rar \
    pngquant \
    unpaper \
    poppler-utils \
    tesseract-ocr \
    tesseract-ocr-ara \
    tesseract-ocr-eng

COPY --from=uv /uv /usr/local/bin/uv

COPY --from=deno /deno /usr/local/bin/deno
COPY --from=jbig2enc /tmp/jbig2enc/build/jbig2 /usr/local/bin/jbig2

RUN groupadd -g ${GID} appuser && useradd -m -u ${UID} -g ${GID} appuser \
    && mkdir -p /code/app \
    && chown -R appuser:appuser /code/app

WORKDIR /code
ENV PATH="/code/.venv/bin:/opt/cyberdrop/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_NO_MANAGED_PYTHON=1 \
    UV_PROJECT_ENVIRONMENT=/code/.venv \
    UV_PYTHON_DOWNLOADS=never \
    VIRTUAL_ENV=/code/.venv

COPY --from=builder --chown=appuser:appuser /code/.venv /code/.venv
COPY --from=builder /opt/cyberdrop/.venv /opt/cyberdrop/.venv
COPY --chown=appuser:appuser src /code/app/src

RUN mkdir -p /code/app/state \
    && chown -R appuser:appuser /code/app/state

USER appuser

WORKDIR /code/app
CMD ["python", "-m", "src"]

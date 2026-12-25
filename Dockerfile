FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.2 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev


FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=builder --chown=app:app /app /app
# 볼륨은 처음 만들 때 이 폴더의 주인을 따라간다
RUN mkdir logs videos && chown app:app logs videos

ENV PATH="/app/.venv/bin:$PATH"
USER app

CMD ["python", "-c", "import adapters.checkpoint, adapters.db, adapters.drive, adapters.llm, adapters.slack, common.config, mcp_server.server, reelforge.graph, storyboard.pilot; print('reelforge import ok')"]
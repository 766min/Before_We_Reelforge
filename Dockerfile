FROM python:3.15-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.2 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev


FROM node:26-trixie-slim AS remotion

WORKDIR /app/remotion
COPY remotion/package.json remotion/package-lock.json ./
# 화면을 그릴 브라우저도 이때 받아 둔다. 실행 중에는 아무것도 내려받지 않는다
RUN npm ci --omit=dev \
    && node --input-type=module -e "import { ensureBrowser } from '@remotion/renderer'; await ensureBrowser()"


FROM remotion AS remotion-build

RUN npm ci
COPY remotion ./
RUN npm run build


FROM python:3.15-slim

# ffmpeg는 소리를 합치고 영상을 검사한다. 나머지는 브라우저가 쓰는 라이브러리와 한글, 이모지 글꼴이다
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        fonts-noto-cjk fonts-noto-color-emoji \
        libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libcairo2 libcups2t64 libdbus-1-3 \
        libgbm1 libnss3 libpango-1.0-0 libxcomposite1 libxdamage1 libxfixes3 libxkbcommon0 libxrandr2 \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=builder --chown=app:app /app /app
COPY --from=remotion /usr/local/bin/node /usr/local/bin/node
COPY --from=remotion /app/remotion/node_modules ./remotion/node_modules
COPY --from=remotion-build /app/remotion/build ./remotion/build
COPY remotion/render.mjs remotion/package.json ./remotion/
# 볼륨은 처음 만들 때 이 폴더의 주인을 따라간다
RUN mkdir logs videos && chown app:app logs videos

ENV PATH="/app/.venv/bin:$PATH"
USER app

CMD ["python", "-c", "import adapters.checkpoint, adapters.db, adapters.drive, adapters.llm, adapters.slack, adapters.video, common.config, mcp_server.server, reelforge.graph, storyboard.pilot; print('reelforge import ok')"]
FROM node:22-bookworm-slim AS claude
# Reject base images missing the October 2026 security release.
RUN node -e "const [major, minor, patch] = process.versions.node.split('.').map(Number); if (major !== 22 || minor < 23 || (minor === 23 && patch < 4)) process.exit(1)"
ARG CLAUDE_CODE_VERSION=2.1.332
RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} && claude --version

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# npm selects the matching amd64/arm64 native Claude Code binary during each image build.
COPY --from=claude /usr/local/lib/node_modules/@anthropic-ai /usr/local/lib/node_modules/@anthropic-ai
RUN ln -s ../lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
    && claude --version

RUN useradd --uid 1000 --create-home shigoto && install -d -o shigoto -g shigoto /data

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md config.yaml ./
COPY src ./src
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH" \
    SHIGOTO_CONFIG=/app/config.yaml \
    SHIGOTO_DB=/data/shigoto.db \
    GOOGLE_APPLICATION_CREDENTIALS=/secrets/google.json
USER shigoto
VOLUME /data
CMD ["shigoto", "serve"]

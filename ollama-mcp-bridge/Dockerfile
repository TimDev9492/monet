FROM ghcr.io/jonigl/ollama-mcp-bridge:latest

# Install a pinned version of mcp-remote into the image.
# This happens at image-build time, not container startup.
RUN npm install --global mcp-remote@0.18.0

# Verify that the executable is installed.
RUN command -v mcp-remote && mcp-remote --help

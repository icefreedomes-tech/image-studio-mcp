FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

LABEL io.modelcontextprotocol.server.name="io.github.icefreedomes-tech/image-studio-mcp" \
      org.opencontainers.image.source="https://github.com/icefreedomes-tech/image-studio-mcp" \
      org.opencontainers.image.version="1.1.1" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY requirements.txt constraints.txt ./
RUN pip install -r requirements.txt

COPY image_mcp ./image_mcp

RUN groupadd --gid 10001 image-mcp && useradd --uid 10001 --gid 10001 --no-create-home image-mcp \
    && mkdir -p /app/data /data && chown 10001:10001 /app/data /data
USER 10001:10001

CMD ["python", "-m", "image_mcp.app"]

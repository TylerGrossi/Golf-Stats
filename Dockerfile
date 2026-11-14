# Golf MCP server for Google Cloud Run (remote connector for claude.ai / Claude mobile).
# Built by scripts/deploy_cloud_run.py; the data files are baked in, so redeploy after
# logging rounds. Only the files whitelisted in .gcloudignore / .dockerignore are sent.
FROM python:3.14-slim

WORKDIR /app
COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt

COPY paths.py golf_mcp.py ./
COPY data/raw/ data/raw/
COPY data/derived/ data/derived/

# GOLF_MCP_REMOTE: charts say "image attached" instead of a container file path.
# Cloud Run sets PORT, which switches golf_mcp.py to Streamable HTTP at /$GOLF_MCP_SECRET/mcp.
ENV GOLF_MCP_REMOTE=1 MPLCONFIGDIR=/tmp/matplotlib PYTHONUNBUFFERED=1
CMD ["python", "-X", "utf8", "golf_mcp.py"]

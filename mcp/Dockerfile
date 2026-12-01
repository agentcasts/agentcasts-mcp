# Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
# Copyright (c) 2026 agentcasts-mcp contributors
# Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agentcasts_mcp.py ui.html ./
# Persist the SQLite db on a volume; set RELAY_ADMIN_TOKEN to require auth.
ENV PORT=8765 \
    RELAY_DB=/data/relay.db
VOLUME ["/data"]
EXPOSE 8765
ENTRYPOINT ["python", "agentcasts_mcp.py"]

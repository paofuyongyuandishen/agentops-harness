FROM python:3.12-slim

WORKDIR /app

# 评测本身只需要标准库 + pydantic；fastapi/uvicorn 只有 Web 层要。
RUN pip install --no-cache-dir pydantic fastapi 'uvicorn[standard]' httpx

COPY src ./src
COPY fixtures ./fixtures
COPY scripts ./scripts
COPY tests ./tests
COPY docs ./docs
COPY README.md .

ENV PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/app/src \
    AGENTOPS_WEB_RUNS=/app/runs/web

RUN mkdir -p /app/runs/web

EXPOSE 8848

CMD ["python", "scripts/serve_web.py", "--host", "0.0.0.0", "--port", "8848"]

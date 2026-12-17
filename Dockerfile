FROM python:3.12-slim

ARG APP_UID=1000
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PM_DATA_DIR=/data \
    PM_MODULE_PATH=/app/modules:/data/modules

RUN useradd -m -u ${APP_UID} pm
WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY modules ./modules
COPY fixtures ./fixtures

USER pm
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=10s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz', timeout=5)"

CMD ["pm", "serve", "--host", "0.0.0.0", "--port", "8080"]

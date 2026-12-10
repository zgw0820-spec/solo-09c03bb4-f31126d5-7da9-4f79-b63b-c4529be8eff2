FROM python:3.12-slim

# Standard-library-only application: no pip dependencies.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WORKBENCH_HOST=0.0.0.0 \
    WORKBENCH_PORT=8080 \
    WORKBENCH_HOME=/data

WORKDIR /app

COPY app/ ./app/

RUN mkdir -p /data && \
    python -c "from app.samplegen import ensure_samples; ensure_samples('/data/samples')"

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "app.server"]

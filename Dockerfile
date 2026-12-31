FROM python:3.14-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MVP_PUBLIC=1 HOST=0.0.0.0 PORT=8765 MVP_RUNTIME_DIR=/app/runtime
RUN pip install --no-cache-dir waitress==3.0.2
COPY src ./src
COPY vektor ./vektor
COPY vendor ./vendor
COPY web ./web
COPY data ./data
COPY evaluation ./evaluation
RUN useradd --system --uid 10001 --home-dir /app vektor && mkdir -p /app/runtime && chown -R vektor:vektor /app/runtime
USER 10001
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=4s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"]
CMD ["waitress-serve", "--call", "--listen=0.0.0.0:8765", "--threads=6", "--connection-limit=40", "--channel-timeout=360", "--max-request-body-size=2800000", "vektor.webapp:create_app"]

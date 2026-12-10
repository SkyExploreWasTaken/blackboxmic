FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN pip install --no-cache-dir .

VOLUME ["/data/recordings", "/data/config"]
EXPOSE 8765

CMD ["blackboxmic-server", "--config", "/data/config/config.toml"]

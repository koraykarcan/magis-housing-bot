FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . && \
    useradd --create-home --uid 10001 magisbot && \
    mkdir -p /data && \
    chown -R magisbot:magisbot /data

USER magisbot

VOLUME ["/data"]

ENTRYPOINT ["magisbot", "--config", "/data/config.json"]
CMD ["run"]

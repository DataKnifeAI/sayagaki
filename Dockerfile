# Sayagaki review service for Harbor library/sayagaki.
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --uid 1000 --create-home --shell /usr/sbin/nologin sayagaki \
    && mkdir -p /data \
    && chown sayagaki:sayagaki /data

USER 1000:1000
ENV SAYAGAKI_STATE_DIR=/data
EXPOSE 8080
CMD ["sayagaki", "serve", "--host", "0.0.0.0", "--port", "8080"]

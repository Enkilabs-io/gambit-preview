# Pinned by digest for reproducible builds. To update: pull python:3.12-slim-bookworm,
# read its new digest, and replace the sha256 below.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GAMBIT_DATA_DIR=/data \
    TZ=America/New_York

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY gambit/ gambit/
COPY examples/ examples/
# Readable by the non-root user whatever the checkout's umask was (a clone
# made under umask 077 has 0600 files). A RUN step, because older builders
# ignore a symbolic COPY --chmod.
RUN chmod -R a+rX /app/gambit /app/examples

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN useradd --create-home --uid 10001 gambit \
    && mkdir -p /data && chown gambit:gambit /data \
    && chmod 0755 /usr/local/bin/docker-entrypoint.sh \
    && command -v setpriv >/dev/null
VOLUME ["/data"]

# Starts as root only to pick a non-root uid for the mounted /data (see
# docker-entrypoint.sh), then drops privileges before any Python runs.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["schedule"]

FROM python:3.12-slim

# Unprivileged user; compose can override the uid/gid with PUID/PGID.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin savesync \
 && mkdir -p /data && chown savesync:savesync /data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py manifest.py run.py ./

ENV SAVESYNC_DATA=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8420
USER savesync
CMD ["python", "run.py"]

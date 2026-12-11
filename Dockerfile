FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NIGHT_WATCH_DB=/var/lib/night-watch/bank.sqlite3

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /var/lib/night-watch \
    && chown 10001:10001 /var/lib/night-watch

COPY night_watch ./night_watch
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "night_watch.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py entrypoint.sh ./

# App berjalan sebagai user biasa (bukan root); entrypoint menurunkan hak akses
RUN useradd --create-home --uid 1000 fetchbox \
    && mkdir -p /data && chown fetchbox:fetchbox /data \
    && chmod +x /app/entrypoint.sh

ENV DOWNLOAD_DIR=/data \
    PORT=9000 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % __import__('os').environ.get('PORT','9000')).status == 200 else 1)"

ENTRYPOINT ["/app/entrypoint.sh"]
# Satu worker saja: daftar job disimpan di memori proses
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --workers 1"]

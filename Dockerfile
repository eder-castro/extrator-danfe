FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data \
    OMP_THREAD_LIMIT=1
# OCR de PDF escaneado: Tesseract (com português) e zbar (código de barras da DANFE)
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-por zbar-tools \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
RUN useradd -r -u 1000 extrator && mkdir -p /data && chown extrator /data
USER extrator
VOLUME /data
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/saude')"
# 1 processo + N threads de leitura (MAX_WORKERS): a fila justa e o controle de
# concorrência ficam em um único lugar. Para escalar horizontalmente, use PostgreSQL.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# descarga el modelo de transcripción al construir, así el primer video no espera
ENV HF_HOME=/opt/modelos
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"

COPY analizar.py app.py senales_ia.md ./

ENV DATA_DIR=/data PORT=10000
EXPOSE 10000
CMD gunicorn -w 1 --threads 8 --timeout 0 -b 0.0.0.0:${PORT} app:app

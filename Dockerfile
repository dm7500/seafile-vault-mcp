FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    INDEX_DB_PATH=/data/index.db

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY seafile.py index.py server.py ./

RUN mkdir -p /data

EXPOSE 8000

CMD ["python", "server.py"]

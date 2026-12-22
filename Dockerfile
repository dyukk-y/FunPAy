# Образ для хостингов, которые собирают бота из Dockerfile (BotHost, Amvera, VPS с Docker).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Moscow

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt requirements-security.txt ./
# Второй шаг — обновления безопасности поверх (aiohttp 3.14.5, см. requirements-security.txt),
# затем проверка, что всё импортируется и стоит нужная версия
RUN pip install --upgrade pip \
    && pip install -r requirements.txt \
    && pip install --no-deps -r requirements-security.txt \
    && python -c "import aiohttp, aiogram, requests, urllib3; assert aiohttp.__version__ == '3.14.5', aiohttp.__version__"

COPY . .

# main.py запускает «сторожа», который сам перезапускает бота при падении
CMD ["python", "main.py"]

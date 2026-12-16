FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --create-home botuser && mkdir -p /app/data && chown -R botuser /app
USER botuser

VOLUME ["/app/data"]
ENV DB_PATH=/app/data/ratebot.sqlite3

CMD ["python", "bot/bot.py"]
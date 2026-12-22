FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install iputils-ping so ICMP ping targets work inside the container
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/

RUN mkdir -p /app/data \
    && useradd --create-home --shell /bin/bash botuser \
    && chown -R botuser:botuser /app

USER botuser

EXPOSE 1234

CMD ["python", "-m", "bot.main"]

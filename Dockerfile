FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Cyrillic-capable fonts: Inter for the schedule card, DejaVu as a fallback and for map labels
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-inter fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY bot ./bot

VOLUME ["/app/data"]
CMD ["python", "-m", "bot"]

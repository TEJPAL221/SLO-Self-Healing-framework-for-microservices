FROM python:3.11-slim

WORKDIR /app

FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y curl docker.io && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/results

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

EXPOSE 8010

CMD ["python", "-u", "main.py"]

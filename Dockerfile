FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# Bake Kronos into the image so start.py does not need network on boot
RUN git clone --depth 1 https://github.com/shiyu-coder/Kronos.git /app/Kronos

ENV PYTHONUNBUFFERED=1
ENV KRONOS_SIZE=mini
ENV SYMBOL=BTCUSD

CMD ["python", "start.py"]

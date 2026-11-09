FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    bluez \
    libglib2.0-0 \
    libdbus-1-3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/
COPY web/ /app/web/
COPY bridge.py /app/

EXPOSE 8058

CMD ["python", "bridge.py"]

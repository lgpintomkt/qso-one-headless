FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY service.py transport.py bridge.py ptt.py mic_test.py network_radio.py routes.py radio.py android.py discovery.py console.py console.html client.py lifecycle.py check_station.py check_networks.py network_client.py hamnet_dmr.py ./
COPY reader/ ./reader/
COPY fast_reader.py ./
COPY worker/bridge.html worker/bridge.js worker/codec.js ./worker/
RUN chmod 0755 /app /app/worker /app/reader && chmod 0644 /app/reader/* && chmod 0644 /app/*.py /app/console.html /app/worker/*
USER 10001:10001
CMD ["python", "-B", "service.py"]

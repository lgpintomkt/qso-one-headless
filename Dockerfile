FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY service.py transport.py bridge.py radio.py android.py ./
COPY worker/bridge.html worker/bridge.js worker/codec.js ./worker/
USER 10001:10001
CMD ["python", "-B", "service.py"]

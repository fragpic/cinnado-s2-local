FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir paho-mqtt>=2.1.0
WORKDIR /app
COPY bridge/s2_bridge.py /app/s2_bridge.py
COPY local_agent.sh /app/local_agent.sh
COPY s2_keepalive /app/s2_keepalive
COPY s2_tune /app/s2_tune
EXPOSE 8765 12911
CMD ["python3", "-u", "/app/s2_bridge.py"]

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" resemblyzer soundfile numpy
COPY server.py /app/server.py
WORKDIR /app
VOLUME /data
EXPOSE 8099
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8099"]

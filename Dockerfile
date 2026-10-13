FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libcairo2 unar ffmpeg libreoffice-writer libreoffice-calc libreoffice-impress fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml .
COPY app ./app
COPY main.py .
RUN pip install --no-cache-dir . && useradd --create-home converter && mkdir -p /app/data && chown converter:converter /app/data
USER converter
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

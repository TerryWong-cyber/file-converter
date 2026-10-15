FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libcairo2 unar ffmpeg libreoffice-writer libreoffice-calc libreoffice-impress fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml .
# Install runtime/build dependencies before copying source so code-only updates
# reuse this layer. Keep downloads cached if the dependency list changes later.
RUN --mount=type=cache,target=/root/.cache/pip python -c "import subprocess, sys, tomllib; \
    project = tomllib.load(open('pyproject.toml', 'rb')); \
    subprocess.check_call([sys.executable, '-m', 'pip', 'install', \
    *project['build-system']['requires'], 'wheel', *project['project']['dependencies']])"
COPY app ./app
COPY main.py .
RUN pip install --no-deps --no-build-isolation . && useradd --create-home converter && mkdir -p /app/data && chown converter:converter /app/data
USER converter
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

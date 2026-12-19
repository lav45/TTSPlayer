FROM python:3.15-slim AS app
# ffmpeg — скорость речи фильтром atempo
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir sherpa-onnx==2.0.4
COPY tts_service /app/tts_service
# Режим -I не берёт ни cwd, ни PYTHONPATH, но читает .pth из site-packages: так пакет находится по python3 -I -m tts_service
RUN python3 -c "import sysconfig; print(sysconfig.get_path('purelib'))" | xargs -I{} sh -c 'echo /app > {}/app.pth'
CMD ["python3", "-I", "-m", "tts_service", "serve"]

FROM app AS test
COPY tests /app/tests
COPY systemd /app/systemd
CMD ["python3", "-I", "-m", "unittest", "discover", "-s", "/app/tests", "-t", "/app"]

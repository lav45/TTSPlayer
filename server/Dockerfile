FROM python:3.15-slim AS app
COPY tts_server /app/tts_server
# Режим -I не берёт ни cwd, ни PYTHONPATH, но читает .pth из site-packages: так пакет находится по python3 -I -m tts_server
RUN python3 -c "import sysconfig; print(sysconfig.get_path('purelib'))" | xargs -I{} sh -c 'echo /app > {}/app.pth'
CMD ["python3", "-I", "-m", "tts_server", "serve"]

FROM app AS test
COPY tests /app/tests
COPY systemd /app/systemd
CMD ["python3", "-I", "-m", "unittest", "discover", "-s", "/app/tests", "-t", "/app"]

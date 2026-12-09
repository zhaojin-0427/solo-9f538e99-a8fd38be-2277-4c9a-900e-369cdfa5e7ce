# GST thin-archive conversion service.
# The conversion path is pure Python (ar/ELF parsing + streaming writer), so
# the slim Python image is sufficient; GNU binutils is only needed by the
# separate ldtest profile/image.
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    BUILD_VOLUME=/build-volume \
    ARTIFACTS_DIR=/artifacts

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app

EXPOSE 8000

# The build volume is bind-mounted read-only at /build-volume; artifacts is a
# writable bind mount at /artifacts.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

# syntax=docker/dockerfile:1.7

FROM python:3.12-slim-bookworm AS backend

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        cmake \
        curl \
        ffmpeg \
        git \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

ARG DFINE_GIT_COMMIT=956d1709314c2c6a4df6f34de232054578a7449f
RUN git init /opt/dfine \
    && git -C /opt/dfine remote add origin https://github.com/Peterande/D-FINE.git \
    && git -C /opt/dfine fetch --depth 1 origin ${DFINE_GIT_COMMIT} \
    && git -C /opt/dfine checkout --detach FETCH_HEAD \
    && rm -rf /opt/dfine/.git

COPY backend/requirements.txt /app/backend/requirements.txt
ARG TORCH_VERSION=2.15.0
ARG TORCHVISION_VERSION=0.29.2
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install \
        --index-url ${TORCH_INDEX_URL} \
        "torch==${TORCH_VERSION}" \
        "torchvision==${TORCHVISION_VERSION}" \
    && python -m pip install -r /app/backend/requirements.txt \
        "torch==${TORCH_VERSION}" "torchvision==${TORCHVISION_VERSION}"

COPY backend /app/backend

ENV BACKEND_HOST=0.0.0.0 \
    BACKEND_PORT=8000 \
    DATABASE_PATH=/app/backend/database/app.db \
    DATA_DIR=/app/backend/data \
    MODELS_DIR=/app/backend/models \
    DFINE_SOURCE_ROOT=/opt/dfine

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]


FROM ghcr.io/cirruslabs/flutter:stable AS frontend-build

WORKDIR /src/app_flutter

COPY app_flutter/pubspec.yaml app_flutter/pubspec.lock ./
RUN flutter pub get

COPY app_flutter ./

ARG BACKEND_URL=/api
RUN flutter build web --release --dart-define=BACKEND_URL=${BACKEND_URL}


FROM nginx:1.27-alpine AS frontend

COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=frontend-build /src/app_flutter/build/web /usr/share/nginx/html

EXPOSE 80

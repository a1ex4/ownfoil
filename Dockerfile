FROM python:3.14-alpine AS runtime

RUN apk add --no-cache bash sudo

# 32-bit ARM has few prebuilt wheels: compile against temporary -dev packages, keep the libraries Pillow links to.
# pip must see an ARMv6 CPU on arm/v6, or QEMU's default one makes it pick ARMv7 wheels that crash on the real boards.
ARG TARGETPLATFORM
COPY requirements.txt /tmp/
RUN case "$TARGETPLATFORM" in linux/arm/*) \
        apk add --no-cache libjpeg-turbo zlib \
        && apk add --no-cache --virtual .build-deps build-base jpeg-dev zlib-dev libffi-dev \
        || exit 1 ;; \
    esac \
    && if [ "$TARGETPLATFORM" = "linux/arm/v6" ]; then export QEMU_CPU=arm1176; fi \
    && pip install --no-cache-dir --requirement /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && case "$TARGETPLATFORM" in linux/arm/*) apk del .build-deps ;; esac

RUN mkdir /app
COPY ./app /app
COPY ./docker/run.sh /app/run.sh

RUN mkdir -p /app/data

WORKDIR /app

ENTRYPOINT [ "/app/run.sh" ]

# Smoke test, built by the CI before publishing: docker build --target test .
FROM runtime AS test
ARG TARGETPLATFORM
RUN if [ "$TARGETPLATFORM" = "linux/arm/v6" ]; then export QEMU_CPU=arm1176; fi \
    && python -c "import app"

FROM runtime

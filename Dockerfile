FROM python:3.13-alpine

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY onewire2mqtt onewire2mqtt/

RUN     pip install --root-user-action=ignore --no-cache-dir --upgrade pip \
    &&  pip install --root-user-action=ignore --no-cache-dir . \
    &&  mkdir -p /app/conf \
    &&  adduser -D -H -u 1000 ow2mqtt

USER ow2mqtt

ENTRYPOINT [ "python", "-u", "-m", "onewire2mqtt", "--config", "/app/conf/onewire2mqtt.yaml" ]

FROM python:3.12-slim
RUN pip install --no-cache-dir 'litellm[proxy]==1.113.4'
COPY config.yaml /etc/relay.yaml
ENTRYPOINT ["litellm", "--config", "/etc/relay.yaml", "--host", "0.0.0.0", "--port", "4000"]

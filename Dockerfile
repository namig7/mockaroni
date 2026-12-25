# Mockaroni for linux/amd64 and linux/arm64. It needs only the Python standard library.
ARG PYTHON_VERSION=3.14
FROM python:${PYTHON_VERSION}-alpine

LABEL org.opencontainers.image.title="Mockaroni" \
      org.opencontainers.image.description="Fake services you control from a web page" \
      org.opencontainers.image.url="https://github.com/namig7/mockaroni" \
      org.opencontainers.image.source="https://github.com/namig7/mockaroni" \
      org.opencontainers.image.licenses="MIT"

# Nothing is installed with pip, so it does not stay in the image.
RUN pip uninstall -y --root-user-action=ignore pip \
    && adduser -D -H -u 10001 mockaroni \
    && install -d -o mockaroni -g mockaroni /data

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MOCKARONI_DATA=/data

WORKDIR /app
COPY mockaroni.py LICENSE ./
COPY assets assets

# What Mockaroni reports about itself on /version. Without a version it says "dev".
ARG VERSION=
ARG COMMIT=
RUN if [ -n "$VERSION" ]; then printf '{"version": "%s", "commit": "%s"}\n' "$VERSION" "$COMMIT" > build.json; fi

USER mockaroni
VOLUME /data
# 9100 is the control page, the fake deployments use the ports above it.
EXPOSE 9100-9130

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/health', timeout=4)"]

CMD ["python", "mockaroni.py", "serve", "--host", "0.0.0.0", "--control-host", "0.0.0.0"]

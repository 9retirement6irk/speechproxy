FROM python:3.13-alpine AS base

RUN apk add --no-cache ffmpeg

WORKDIR /app
COPY proxy.py .
ENV PYTHONUNBUFFERED=1

# Built first by the workflow: the tests run against the same Python and ffmpeg the image ships.
FROM base AS test
COPY test_proxy.py .
RUN python -m unittest -v

FROM base
EXPOSE 8000
USER nobody

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
  CMD wget -q -O /dev/null http://127.0.0.1:8000/health || exit 1

CMD ["python", "proxy.py"]

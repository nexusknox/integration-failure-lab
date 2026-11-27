# One image for all five services; the service is chosen by the command, e.g.
#   docker run ifl auth --port 8001
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . \
    && useradd --system --uid 10001 --no-create-home ifl

USER ifl

ENTRYPOINT ["python", "-m", "ifl.serve"]

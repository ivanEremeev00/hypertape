FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE *.py ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home --uid 10001 hypertape

USER hypertape
ENTRYPOINT ["hypertape-mcp"]

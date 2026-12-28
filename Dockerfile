FROM python:3.13-slim

WORKDIR /srv/jizhang

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/srv/jizhang/data \
    HOST=0.0.0.0 \
    PORT=8000

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    "starlette>=0.40.0" \
    "uvicorn>=0.30.0" \
    "httpx>=0.27.0" \
    "pydantic>=2.7.0" \
    "python-multipart>=0.0.9" \
    "python-dotenv>=1.0.0" \
    "cryptography>=42.0.0"

COPY app ./app
COPY web ./web
COPY scripts ./scripts

RUN python scripts/generate_icons.py && mkdir -p /srv/jizhang/data

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

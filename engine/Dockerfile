FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY pyproject.toml .
RUN mkdir autotrader && touch autotrader/__init__.py && pip install -e ".[dev]"
COPY . .
CMD ["python", "-m", "autotrader.runner"]

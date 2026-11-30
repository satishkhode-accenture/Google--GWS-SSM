FROM python:3.11-slim

WORKDIR /app

# Install system dependencies (for Document AI client libs)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY pyproject.toml .
RUN pip install --no-cache-dir ".[standard]" || pip install --no-cache-dir .

# Copy source
COPY src/ ./src/
COPY main.py .

# Run as non-root
RUN useradd -m appuser && chown -R appuser /app
USER appuser

ENV PYTHONPATH=/app/src
EXPOSE 8080

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]

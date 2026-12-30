FROM python:3.11-slim

WORKDIR /app

# Upgrade pip and install Python dependencies using prebuilt wheels (no gcc/python3-dev needed)
COPY requirements.txt .
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt

# Create non-root appuser and data directory
RUN adduser --disabled-password --gecos '' appuser && \
    mkdir -p /app/data && \
    chown -R appuser:appuser /app/data

# Copy application code and declarative feed packs
COPY app /app/app
COPY feeds /app/feeds

# Copy and set permissions on entrypoint script before switching user
COPY entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh

USER appuser

# Set environment variable for service type (default to webapp)
ENV SERVICE_TYPE=webapp
ENV PORT=8000

EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]

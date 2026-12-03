# =============================================================================
# Dockerfile — OCR Web App (PaddleOCR + Docling + DeepSeek-OCR)
# Base: Python 3.11-slim (CPU-only PyTorch by default; override TORCH_INDEX_URL
#       via docker-compose.gpu.yml for CUDA builds)
# =============================================================================

ARG BASE_IMAGE=python:3.11-slim

# ── Stage 1: dependency builder ──────────────────────────────────────────────
FROM ${BASE_IMAGE} AS builder

ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu

# System libraries needed to compile/install OCR packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    libgcc-s1 \
    && rm -rf /var/lib/apt/lists/*

# Use an isolated venv so builder -> runtime copy is clean and pip respects
# pre-installed CPU torch/torchvision wheels without re-pulling CUDA packages.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build

# Copy requirements first for layer caching
COPY requirements.txt .

RUN pip install --upgrade pip && \
    if [ -n "$TORCH_INDEX_URL" ]; then \
        pip install --no-cache-dir --index-url "$TORCH_INDEX_URL" \
            "torch>=2.1.0" "torchvision>=0.16.0"; \
    fi && \
    pip install --no-cache-dir \
        ${TORCH_INDEX_URL:+--extra-index-url "$TORCH_INDEX_URL"} \
        -r requirements.txt


# ── Stage 2: runtime ─────────────────────────────────────────────────────────
FROM ${BASE_IMAGE} AS runtime

LABEL maintainer="ocr-webapp" \
      description="Triple-engine OCR: PaddleOCR + Docling + DeepSeek-OCR" \
      version="2.0.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# Runtime-only OS libraries
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    libgcc-s1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python virtual environment from builder
COPY --from=builder /opt/venv /opt/venv

# Create non-root user for security
RUN useradd -m -u 1000 ocruser

WORKDIR /app

# Copy application source (respects .dockerignore)
COPY --chown=ocruser:ocruser . .

# Create data & model cache directories owned by ocruser (needed for named volumes)
RUN mkdir -p uploads results /home/ocruser/.cache/huggingface /home/ocruser/.paddleocr && \
    chown -R ocruser:ocruser uploads results /home/ocruser/.cache /home/ocruser/.paddleocr

USER ocruser

# Health check: hits /api/health every 30 s
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8080/api/health || exit 1

EXPOSE 8080

# Use run.py so sys.path and uvicorn settings are configured consistently
CMD ["python", "run.py"]


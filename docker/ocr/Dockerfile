# PaddleOCR-VL 1.6 document parsing service.
# CPU by default so it does not compete with the 8 GB GPU; the model is loaded
# lazily on the first /parse request and cached in /root/.paddlex.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# For a GPU OCR container, replace paddlepaddle with paddlepaddle-gpu==3.2.1
# (CUDA 12.6 index) and give the service an NVIDIA GPU reservation; it then
# shares the same GPU as Ollama/ComfyUI and should be started while idle.
RUN pip install paddlepaddle==3.2.1 "paddleocr[doc-parser]>=3.6.0" fastapi "uvicorn[standard]"
# FastAPI's File/UploadFile parameters need python-multipart; without it the
# service crashes at import time.
RUN pip install "python-multipart>=0.0.20"

COPY services/ocr /srv

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8100/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8100"]

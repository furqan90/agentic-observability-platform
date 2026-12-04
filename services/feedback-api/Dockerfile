# feedback-api. Build from the repo root (it needs the SDK beside it):
#   docker build -f services/feedback-api/Dockerfile -t feedback-api .
FROM python:3.11-slim
WORKDIR /app
COPY services/feedback-api/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --retries 10 --timeout 60 -r /tmp/requirements.txt
COPY sdk/python/agentic_observability_sdk /app/agentic_observability_sdk
COPY services/feedback-api/feedback_api /app/feedback_api
RUN useradd --system --uid 10001 feedback
USER feedback
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=4     CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
CMD ["uvicorn", "feedback_api.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

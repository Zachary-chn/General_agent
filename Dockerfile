FROM python:3.12-slim
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY harness harness
COPY skills skills
COPY evals evals
CMD ["uvicorn", "harness.api:app", "--host", "0.0.0.0", "--port", "8000"]

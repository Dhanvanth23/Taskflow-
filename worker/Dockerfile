FROM python:3.11-slim

WORKDIR /repo

COPY worker/requirements.txt /repo/worker/requirements.txt
RUN pip install --no-cache-dir -r /repo/worker/requirements.txt

COPY backend/app /repo/backend/app
COPY worker/worker.py /repo/worker/worker.py

ENV PYTHONPATH=/repo/backend
WORKDIR /repo/worker
CMD ["python", "worker.py"]

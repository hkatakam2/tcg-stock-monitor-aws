FROM mcr.microsoft.com/playwright/python:v1.52.0-noble

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY targets.json ./
COPY src/ ./src/

ENV HOME=/tmp
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python3", "-m", "awslambdaric"]
CMD ["src.handler.lambda_handler"]

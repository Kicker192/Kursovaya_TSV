FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main_api.py report_api.py frontend.py units.py schema.sql ./
COPY templates ./templates
COPY static ./static

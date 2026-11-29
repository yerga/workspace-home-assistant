FROM python:3.13-alpine
WORKDIR /app
COPY server.py /app/server.py
COPY web /app/web
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "/app/server.py"]

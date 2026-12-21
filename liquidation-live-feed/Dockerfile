FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV LIQ_DB_PATH=/app/data/liquidations.sqlite3
EXPOSE 8765
CMD ["sh", "-c", "python -m uvicorn web_app:app --host 0.0.0.0 --port ${PORT:-8765} --workers 1"]

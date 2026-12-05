FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps --only-shell chromium \
    && chmod -R a+rX /ms-playwright
COPY . .

EXPOSE 80
ENV PORT=80 MVP_DB_PATH=/data/mvp.sqlite3
CMD ["python", "manage.py", "serve_mvp", "--host", "0.0.0.0"]

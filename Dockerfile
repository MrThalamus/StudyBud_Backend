FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first so this layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Gather static files into STATIC_ROOT for WhiteNoise.
RUN python manage.py collectstatic --noinput

# Run as a non-root user.
RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

# Render sets $PORT. Apply migrations, then start the server.
CMD ["sh", "-c", "python manage.py migrate --noinput && gunicorn Studybud.wsgi:application --bind 0.0.0.0:${PORT:-8000}"]

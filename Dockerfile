FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 KSM_HTTPS=1 KSM_DATABASE=/data/ksm.sqlite3
WORKDIR /app
COPY requirements.lock .
RUN python -m pip install --no-cache-dir --require-hashes -r requirements.lock \
    && useradd --uid 10001 --create-home ksm \
    && mkdir /data && chown ksm:ksm /data
COPY app.py migrations.py ./
COPY templates ./templates
COPY static ./static
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8000
CMD ["waitress-serve", "--listen=0.0.0.0:8000", "--call", "app:create_app"]

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CONTENT_DB=/var/lib/content/ledger.sqlite
WORKDIR /srv/content
COPY requirements.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt \
    && mkdir -p /var/lib/content && chown 10001:10001 /var/lib/content
COPY content/*.py ./content/
COPY content/translation/*.py ./content/translation/
COPY content/usage/*.py ./content/usage/
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "content.runtime:create_service", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--no-proxy-headers", "--log-level", "warning"]

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && groupadd -g 10001 deploy && useradd --no-log-init -u 10001 -g 10001 -d /nonexistent -s /usr/sbin/nologin deploy && mkdir /state && chown 10001:10001 /state
COPY deploy.py /app/deploy.py
USER 10001:10001
ENTRYPOINT ["python", "/app/deploy.py"]
CMD ["serve"]

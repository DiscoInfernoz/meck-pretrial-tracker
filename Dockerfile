FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8080 TZ=America/New_York
RUN pip install --no-cache-dir tzdata && useradd -r -u 10001 app && mkdir /data
WORKDIR /srv
COPY app ./app
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=4)"
# Starts as root only to fix ownership of the mounted data folder, then drops
# to the unprivileged "app" user.
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "app.server"]

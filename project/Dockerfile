FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libatomic1 libstdc++6 libgomp1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin taskdock \
    && install -d -m 700 -o taskdock -g taskdock /data \
    && install -m 600 -o taskdock -g taskdock /dev/null /data/.initialized
WORKDIR /app
COPY requirements.txt ./
RUN python -I -m pip --disable-pip-version-check install --no-cache-dir --only-binary=:all: --upgrade "pip>=26.2,<27" \
    && python -I -m pip --disable-pip-version-check install --no-cache-dir -r requirements.txt
COPY app.py lan_access.py module_runtime.py dock_manager.py plugin_environment.py installation_tasks.py framework_releases.py dependency_sources.py plugin_storage.py task_timeline.py ./
COPY plugin_web.py public_fetch.py monitor_rules.py status_mcp.py ./
COPY bundled-catalog/ ./bundled-catalog/
COPY static/ ./static/
COPY templates/ ./templates/
RUN python -B -c "from plugin_environment import require_supported_pip; require_supported_pip()" \
    && chmod -R a+rX /app
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/health', timeout=3).close()"]
CMD ["python", "app.py"]

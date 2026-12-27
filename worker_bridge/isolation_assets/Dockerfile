FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi && \
    python -c "import urllib.request, hashlib, base64, tarfile, io, pathlib; raw=urllib.request.urlopen('https://registry.npmjs.org/@opencode/cli-linux-x64/-/cli-linux-x64-2.4.5.tgz').read(); assert base64.b64encode(hashlib.sha512(raw).digest()).decode() == 'Y5N2G9CK3OyyNA32y4kI/zuQytLAeOJAWBJB/GGJVtSz7cZ1w2HM+mRd1GKuU51+8tQUrhLEmq96uaCfJF0mMQ=='; archive=tarfile.open(fileobj=io.BytesIO(raw)); target=pathlib.Path('/usr/local/bin/opencode'); target.write_bytes(archive.extractfile('package/bin/opencode').read()); target.chmod(0o755)"
RUN mkdir -p /workspace /profile /home/worker && chown -R 65532:65532 /workspace /profile /home/worker
ENV HOME=/home/worker PYTHONDONTWRITEBYTECODE=1 XDG_CACHE_HOME=/profile/cache XDG_CONFIG_HOME=/profile/config XDG_DATA_HOME=/profile/data XDG_STATE_HOME=/profile/state OPENCODE_DISABLE_PROJECT_CONFIG=1 OPENCODE_DISABLE_CLAUDE_CODE=1
COPY guest.py /opt/worker-bridge/guest.py
COPY python_checks.py /opt/worker-bridge/python_checks.py
RUN chmod 755 /opt/worker-bridge && chmod 644 /opt/worker-bridge/guest.py /opt/worker-bridge/python_checks.py
LABEL worker-bridge-verifier="2"
USER 65532:65532
WORKDIR /workspace
ENTRYPOINT ["python", "-B", "/opt/worker-bridge/guest.py"]

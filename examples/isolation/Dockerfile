ARG BASE_IMAGE=ordo-mentium-isolated:2.4.5-verifier1
FROM ${BASE_IMAGE}
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
USER root
COPY --chmod=0644 requirements.txt /opt/ordo-mentium-example/requirements.txt
COPY --chmod=0644 wheels/six-1.17.0-py2.py3-none-any.whl /opt/ordo-mentium-example/wheels/six-1.17.0-py2.py3-none-any.whl
RUN python -m pip install --no-cache-dir --no-index --find-links=/opt/ordo-mentium-example/wheels --only-binary=:all: --require-hashes -r /opt/ordo-mentium-example/requirements.txt
COPY --chmod=0644 test_dependency.py /opt/ordo-mentium-example/test_dependency.py
RUN chmod 0755 /opt/ordo-mentium-example
USER 65532:65532
WORKDIR /workspace

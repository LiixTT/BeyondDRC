FROM ghcr.io/liixtt/beyonddrc:1.0.0@sha256:91b1b55fbcf30e113710ab051868c6d327c6218f0d079ef0448a30c5b93202c4
ENTRYPOINT []
USER root
WORKDIR /opt/beyonddrc
COPY --chown=0:0 verifier/runtime/ ./
RUN --mount=type=bind,source=.,target=/source python3 -I -B prepare.py freeze
RUN find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > /tmp/verifier.sha256 \
    && mv /tmp/verifier.sha256 runtime.sha256 \
    && chmod -R a+rX,go-w . \
    && sha256sum -c --quiet runtime.sha256
WORKDIR /app
CMD ["bash"]

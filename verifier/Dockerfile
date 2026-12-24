FROM ghcr.io/liixtt/beyonddrc:1.0.0-multiarch@sha256:583f4e62b1f562d0d6533f1458c5b21f9ab0f0124cbaad758cc4c8dccc150019
ENTRYPOINT []
USER root
WORKDIR /opt/beyonddrc
COPY --chown=0:0 verifier/runtime/ ./
COPY --chown=0:0 verifier/entrypoints/ ./entrypoints/
RUN find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > /tmp/verifier.sha256 \
    && mv /tmp/verifier.sha256 runtime.sha256 \
    && chmod -R a+rX,go-w . \
    && sha256sum -c --quiet runtime.sha256
WORKDIR /app
CMD ["bash"]

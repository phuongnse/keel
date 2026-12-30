ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

LABEL org.opencontainers.image.source="https://github.com/phuongnse/keel" \
      org.opencontainers.image.description="Keel's pure decision engine" \
      org.opencontainers.image.licenses="MIT"

COPY LICENSE /opt/keel/
COPY cli/keel-engine /opt/keel/cli/
COPY keel /opt/keel/keel

ENV PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
EXPOSE 8080
# Without a proxy, which the environment may name for everything.
HEALTHCHECK CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8080/health', timeout=5)"]
ENTRYPOINT ["python", "/opt/keel/cli/keel-engine"]
CMD ["serve", "0.0.0.0:8080"]

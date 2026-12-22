# FlexaScale recovery service: Python standard library only, no model, no operator code. Build from the repository root:
#   docker build --platform linux/amd64 -f deploy/recovery/Dockerfile -t flexascale-recovery:0.7.0 .
FROM python:3.12-slim
WORKDIR /app
COPY src/flexascale/__init__.py ./flexascale/__init__.py
COPY src/flexascale/k8s ./flexascale/k8s
COPY src/flexascale/recovery ./flexascale/recovery
ENV PYTHONUNBUFFERED=1 FLEXASCALE_KUBE_CLIENT=rest
USER 65534
ENTRYPOINT ["python", "-m", "flexascale.recovery"]

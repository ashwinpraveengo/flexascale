# FlexaScale operator image (CPU-only PyTorch). Build from the repository root (docs/AWS_EKS_DEPLOYMENT.md, section 4):
#   docker build --platform linux/amd64 -f deploy/flexascale/Dockerfile -t flexascale:0.7.0 .
FROM python:3.12-slim

COPY deploy/flexascale/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt --extra-index-url https://download.pytorch.org/whl/cpu

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .
COPY scripts/run_operator.py scripts/run_api.py ./scripts/
COPY models/flexascale_v5/best_model ./models/flexascale_v5/best_model
COPY models/flexascale_v5/model_card.json ./models/flexascale_v5/model_card.json
COPY models/flexascale_v7/best_model ./models/flexascale_v7/best_model
COPY models/flexascale_v7/model_card.json ./models/flexascale_v7/model_card.json
COPY models/flexascale_v9/best_model ./models/flexascale_v9/best_model
COPY models/flexascale_v9/model_card.json ./models/flexascale_v9/model_card.json

# The Kubernetes API is reached over HTTPS with the pod's service account (flexascale.k8s.rest): no kubectl in the image.
ENV FLEXASCALE_KUBE_CLIENT=rest PYTHONUNBUFFERED=1
USER 65534
ENTRYPOINT ["python", "/app/scripts/run_operator.py"]
CMD ["--help"]

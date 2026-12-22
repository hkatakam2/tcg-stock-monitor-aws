#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INFRA_DIR="${REPO_ROOT}/infra"
AWS_REGION="${AWS_REGION:-us-east-1}"
IMAGE_TAG="${IMAGE_TAG:-$(date -u +%Y%m%d%H%M%S)}"

if git -C "${REPO_ROOT}" rev-parse --short HEAD >/dev/null 2>&1; then
  GIT_SHA="$(git -C "${REPO_ROOT}" rev-parse --short HEAD)"
  IMAGE_TAG="${IMAGE_TAG}-${GIT_SHA}"
fi

echo "==> Initializing Terraform"
terraform -chdir="${INFRA_DIR}" init

echo "==> Bootstrapping ECR repository (safe if it already exists)"
terraform -chdir="${INFRA_DIR}" apply \
  -target=aws_ecr_repository.monitor \
  -target=aws_ecr_lifecycle_policy.monitor \
  -auto-approve

ECR_URL="$(terraform -chdir="${INFRA_DIR}" output -raw ecr_repository_url)"
ECR_REGISTRY="${ECR_URL%%/*}"

echo "==> Logging in to ECR (${ECR_REGISTRY})"
aws ecr get-login-password --region "${AWS_REGION}" \
  | docker login --username AWS --password-stdin "${ECR_REGISTRY}"

echo "==> Building ARM64 Lambda container image (${ECR_URL}:${IMAGE_TAG})"
docker build \
  --platform linux/arm64 \
  --provenance=false \
  -t "${ECR_URL}:${IMAGE_TAG}" \
  "${REPO_ROOT}"

echo "==> Pushing image to ECR"
docker push "${ECR_URL}:${IMAGE_TAG}"

echo "==> Applying full Terraform stack with image_tag=${IMAGE_TAG}"
terraform -chdir="${INFRA_DIR}" apply -var="image_tag=${IMAGE_TAG}"

echo "==> Done! Current outputs:"
terraform -chdir="${INFRA_DIR}" output

#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

echo "==> Checking Python bytecode compilation"
python3 -m compileall -q src tests scripts

echo "==> Validating targets.json"
python3 scripts/validate_config.py

echo "==> Running unit tests"
python3 -m unittest discover -s tests -v

echo "==> Checking shell script syntax and executable bits"
for script in scripts/*.sh; do
  bash -n "${script}"
  if [[ ! -x "${script}" ]]; then
    echo "ERROR: ${script} is not executable (run: chmod +x ${script})" >&2
    exit 1
  fi
done

echo "==> Checking for tracked secret or Terraform state files"
FORBIDDEN_FILES="$(
  git ls-files \
    | grep -E '(^|/)\.env($|\.)|(^|/)terraform\.tfvars$|\.tfstate($|\.)|\.tfplan$' \
    | grep -vE '(^|/)\.env\.example$' \
    || true
)"
if [[ -n "${FORBIDDEN_FILES}" ]]; then
  echo "ERROR: Forbidden secret or state file(s) tracked in git:" >&2
  echo "${FORBIDDEN_FILES}" >&2
  exit 1
fi

if command -v ruff >/dev/null 2>&1; then
  echo "==> Running ruff check"
  ruff check .
else
  echo "[skip] ruff not installed"
fi

if command -v shellcheck >/dev/null 2>&1; then
  echo "==> Running shellcheck"
  shellcheck -S warning scripts/*.sh
else
  echo "[skip] shellcheck not installed"
fi

if command -v terraform >/dev/null 2>&1; then
  echo "==> Running terraform fmt check"
  terraform -chdir=infra fmt -check -recursive -diff
  if [[ -d infra/.terraform ]]; then
    echo "==> Running terraform validate"
    terraform -chdir=infra validate
  else
    echo "[skip] terraform validate (run: terraform -chdir=infra init -backend=false)"
  fi
else
  echo "[skip] terraform not installed"
fi

echo "==> All local checks passed!"

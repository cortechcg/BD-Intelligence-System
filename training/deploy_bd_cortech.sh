#!/usr/bin/env bash
# Deploy or roll back BD.Cortech on the Ollama host (8 GB+ RAM; not the 1 GB Oracle VMs).
#
#   bash training/deploy_bd_cortech.sh <version> <path-to-gguf>   # install as bd.cortech:<version>, point bd.cortech at it
#   bash training/deploy_bd_cortech.sh --rollback <version>        # point bd.cortech back at an installed version
#   bash training/deploy_bd_cortech.sh --list
#
# The app reaches it through BD_CORTECH_BASE_URL (default http://127.0.0.1:11434/v1).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
MODELS_DIR="${BD_CORTECH_MODELS_DIR:-$HOME/bd-cortech-models}"
NAME="bd.cortech"

smoke_test() {
  local tag="$1"
  local out
  out="$(ollama run "$tag" "Write two sentences introducing Cortech Consulting Group's approach to a baseline survey in Somalia." 2>/dev/null | head -c 2000)"
  if [ "$(printf '%s' "$out" | wc -w)" -lt 15 ]; then
    echo "Smoke test failed for $tag" >&2
    return 1
  fi
  echo "Smoke test passed for $tag"
}

case "${1:-}" in
  --list)
    ollama list | grep -E "^${NAME}" || echo "no ${NAME} models installed"
    ;;
  --rollback)
    version="${2:?version required}"
    ollama show "${NAME}:${version}" >/dev/null
    ollama cp "${NAME}:${version}" "${NAME}:latest"
    smoke_test "${NAME}:latest"
    echo "${NAME} now points at ${version}. Record it: python scripts/bd_cortech_learning_loop.py rollback"
    ;;
  "")
    sed -n '2,8p' "$0"; exit 2
    ;;
  *)
    version="$1"; gguf="${2:?path to gguf required}"
    mkdir -p "$MODELS_DIR/$version"
    cp "$gguf" "$MODELS_DIR/$version/bd-cortech.gguf"
    sed "s|__GGUF_PATH__|$MODELS_DIR/$version/bd-cortech.gguf|" "$HERE/Modelfile.template" > "$MODELS_DIR/$version/Modelfile"
    ollama create "${NAME}:${version}" -f "$MODELS_DIR/$version/Modelfile"
    smoke_test "${NAME}:${version}"
    ollama cp "${NAME}:${version}" "${NAME}:latest"
    echo "Deployed ${NAME}:${version} as ${NAME}:latest."
    echo "Older versions stay installed for rollback; remove with: ollama rm ${NAME}:<version>"
    ;;
esac

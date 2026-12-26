#!/usr/bin/env bash
# Synchronize prepared Monitorize package sources to Open Build Service (OBS)
# or promote verified packages from staging to stable.
#
# Usage:
#   ./packaging/obs/sync.sh --dry-run
#   ./packaging/obs/sync.sh --project home:USER:monitorize:testing [--fetch-sources]
#   ./packaging/obs/sync.sh --project home:USER:monitorize:testing --promote home:USER:monitorize

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
readonly OBS_API="${OBS_API:-https://api.opensuse.org}"

OBS_PROJECT=""
PROMOTE_TO=""
DRY_RUN=0
FETCH_SOURCES=0
SELECTED_TARGET="all"
COMMIT_MSG=""

usage() {
    cat <<'USAGE'
Usage: ./packaging/obs/sync.sh [OPTIONS]

Options:
  --project OBS_PROJECT   Target OBS project (e.g. home:alice:monitorize:testing).
  --promote STABLE_PRJ    Promote verified package from --project to STABLE_PRJ via `osc copypac`.
  --target TARGET         Single target or 'all' (default: all).
  --fetch-sources         Download and verify external FFmpeg/Boost tarballs before upload.
  --message MSG           Custom OBS commit message.
  --dry-run               Prepare and validate sources locally without OBS credentials.
  -h, --help              Show this help message.
USAGE
}

while (( $# )); do
    case "$1" in
        --project) OBS_PROJECT="$2"; shift 2 ;;
        --promote) PROMOTE_TO="$2"; shift 2 ;;
        --target) SELECTED_TARGET="$2"; shift 2 ;;
        --fetch-sources) FETCH_SOURCES=1; shift ;;
        --message) COMMIT_MSG="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

version="$(sed -n 's/^version = "\([^"]*\)"/\1/p' "${PROJECT_ROOT}/pyproject.toml" | head -n 1)"
commit="$(git -C "${PROJECT_ROOT}" rev-parse --short HEAD)"
COMMIT_MSG="${COMMIT_MSG:-Sync Monitorize ${version} (${commit})}"

if (( DRY_RUN )); then
    echo "[dry-run] Running OBS source preparation and validation..."
    "${SCRIPT_DIR}/validate.sh"
    echo "[dry-run] Would sync Monitorize ${version} (${commit}) to ${OBS_PROJECT:-<OBS_PROJECT>} (target=${SELECTED_TARGET})"
    if [[ -n "${PROMOTE_TO}" ]]; then
        echo "[dry-run] Would promote ${OBS_PROJECT:-<STAGING>}/monitorize -> ${PROMOTE_TO}/monitorize"
    fi
    exit 0
fi

[[ -n "${OBS_PROJECT}" ]] || { echo "Error: --project is required unless --dry-run is set." >&2; exit 2; }
command -v osc >/dev/null 2>&1 || { echo "Error: 'osc' CLI is required." >&2; exit 1; }

if [[ -n "${PROMOTE_TO}" ]]; then
    echo "Promoting ${OBS_PROJECT}/monitorize -> ${PROMOTE_TO}/monitorize..."
    osc -A "${OBS_API}" copypac "${OBS_PROJECT}" monitorize "${PROMOTE_TO}" monitorize
    echo "Promotion complete. Current stable status:"
    osc -A "${OBS_API}" results "${PROMOTE_TO}" monitorize || true
    exit 0
fi

if [[ "${SELECTED_TARGET}" != "all" ]]; then
    echo "Error: OBS uploads require --target all because the unified OBS package holds Arch, RPM, and DEB recipes together (partial uploads would delete other distros' recipes). Use --dry-run or prepare.sh --target for single-target local checks." >&2
    exit 2
fi

work_dir="$(mktemp -d)"
trap 'rm -rf "${work_dir}"' EXIT

prep_args=(--output-dir "${work_dir}/prepared" --target "${SELECTED_TARGET}")
if (( FETCH_SOURCES )); then
    prep_args+=(--fetch-sources)
fi
"${SCRIPT_DIR}/prepare.sh" "${prep_args[@]}"

echo "Checking out ${OBS_PROJECT}/monitorize..."
osc -A "${OBS_API}" checkout "${OBS_PROJECT}" monitorize -o "${work_dir}/obs-wc"

# Replace tracked files cleanly without leaving stale tarballs behind.
find "${work_dir}/obs-wc" -maxdepth 1 -type f -not -name '.*' -delete
cp -a "${work_dir}/prepared/monitorize/." "${work_dir}/obs-wc/"

cd "${work_dir}/obs-wc"
osc -A "${OBS_API}" addremove
osc -A "${OBS_API}" status
osc -A "${OBS_API}" commit -m "${COMMIT_MSG}"

echo "=== OBS Build Status (${OBS_PROJECT}/monitorize) ==="
osc -A "${OBS_API}" results "${OBS_PROJECT}" monitorize || true

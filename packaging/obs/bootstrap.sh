#!/usr/bin/env bash
# Initial Open Build Service (OBS) project bootstrap script for Monitorize.
#
# Creates/configures the staging (<OBS_PROJECT>:testing) and stable
# (<OBS_PROJECT>) projects on build.opensuse.org, applies project metadata and
# prjconf, creates the monitorize package container, uploads prepared offline
# sources, and reports build/repository status.
#
# Prerequisites:
#   1. Install `osc` (openSUSE Build Service CLI).
#   2. Authenticate once with `osc -A https://api.opensuse.org ls` (or set
#      OSC_CONFIG / ~/.config/osc/oscrc).
#
# Usage:
#   ./packaging/obs/bootstrap.sh --user YOUR_OBS_USER --project home:YOUR_OBS_USER:monitorize [--dry-run]

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
readonly OBS_API="${OBS_API:-https://api.opensuse.org}"

OBS_USER=""
OBS_PROJECT=""
STAGING_PROJECT=""
DRY_RUN=0
SKIP_UPLOAD=0

usage() {
    cat <<'USAGE'
Usage: ./packaging/obs/bootstrap.sh --user OBS_USER --project OBS_PROJECT [OPTIONS]

Required:
  --user OBS_USER            Your build.opensuse.org username.
  --project OBS_PROJECT      Target stable OBS project (for example home:alice:monitorize).

Options:
  --staging-project PROJECT  Staging project (default: <OBS_PROJECT>:testing).
  --dry-run                  Render configs and validate locally without calling OBS APIs.
  --skip-upload              Configure OBS projects only; do not upload source tarballs yet.
  -h, --help                 Show this help message.
USAGE
}

while (( $# )); do
    case "$1" in
        --user) OBS_USER="$2"; shift 2 ;;
        --project) OBS_PROJECT="$2"; shift 2 ;;
        --staging-project) STAGING_PROJECT="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --skip-upload) SKIP_UPLOAD=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

[[ -n "${OBS_USER}" ]] || { echo "Error: --user is required." >&2; usage >&2; exit 2; }
[[ -n "${OBS_PROJECT}" ]] || { echo "Error: --project is required." >&2; usage >&2; exit 2; }
STAGING_PROJECT="${STAGING_PROJECT:-${OBS_PROJECT}:testing}"

tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT

render_meta() {
    local project="$1" title="$2" desc="$3" publish_flag="$4" out="$5"
    python3 - "${SCRIPT_DIR}/project-meta.xml.tmpl" "${out}" \
        "${project}" "${OBS_USER}" "${title}" "${desc}" "${publish_flag}" <<'PYTHON'
import sys
from pathlib import Path
src, dst, project, user, title, desc, pub = sys.argv[1:8]
text = Path(src).read_text(encoding="utf-8")
text = (
    text.replace("__OBS_PROJECT__", project)
        .replace("__OBS_USER__", user)
        .replace("__OBS_TITLE__", title)
        .replace("__OBS_DESCRIPTION__", desc)
        .replace("__OBS_PUBLISH_FLAG__", pub)
)
Path(dst).write_text(text, encoding="utf-8")
PYTHON
}

render_meta "${STAGING_PROJECT}" \
    "Monitorize (Testing)" \
    "Staging/testing builds of Monitorize before promotion to ${OBS_PROJECT}." \
    "enable" \
    "${tmp_dir}/staging-meta.xml"

render_meta "${OBS_PROJECT}" \
    "Monitorize" \
    "Stable native packages for Monitorize (Sunshine-backed virtual displays for Moonlight)." \
    "enable" \
    "${tmp_dir}/stable-meta.xml"

if (( DRY_RUN )); then
    echo "[dry-run] Validating OBS templates and rendered project metadata..."
    "${SCRIPT_DIR}/validate.sh"
    echo "[dry-run] Would configure staging project: ${STAGING_PROJECT}"
    echo "[dry-run] Would configure stable project:  ${OBS_PROJECT}"
    echo "[dry-run] Would upload prepared sources to ${STAGING_PROJECT}/monitorize"
    exit 0
fi

command -v osc >/dev/null 2>&1 || {
    echo "Error: 'osc' CLI is not installed. Install osc (e.g. dnf install osc / pacman -S osc / apt install osc)." >&2
    exit 1
}

echo "Verifying OBS authentication against ${OBS_API}..."
osc -A "${OBS_API}" whois >/dev/null

echo "Configuring staging project: ${STAGING_PROJECT}"
osc -A "${OBS_API}" meta prj "${STAGING_PROJECT}" -F "${tmp_dir}/staging-meta.xml"
osc -A "${OBS_API}" meta prjconf "${STAGING_PROJECT}" -F "${SCRIPT_DIR}/project.conf"

echo "Configuring stable project: ${OBS_PROJECT}"
osc -A "${OBS_API}" meta prj "${OBS_PROJECT}" -F "${tmp_dir}/stable-meta.xml"
osc -A "${OBS_API}" meta prjconf "${OBS_PROJECT}" -F "${SCRIPT_DIR}/project.conf"

create_pkg_meta() {
    local project="$1"
    cat > "${tmp_dir}/pkg-meta.xml" <<XML
<package name="monitorize" project="${project}">
  <title>Monitorize</title>
  <description>Sunshine-backed virtual displays for Moonlight clients.</description>
</package>
XML
    osc -A "${OBS_API}" meta pkg "${project}" monitorize -F "${tmp_dir}/pkg-meta.xml"
}

create_pkg_meta "${STAGING_PROJECT}"
create_pkg_meta "${OBS_PROJECT}"

if (( ! SKIP_UPLOAD )); then
    echo "Preparing and uploading initial sources to ${STAGING_PROJECT}/monitorize..."
    "${SCRIPT_DIR}/sync.sh" --project "${STAGING_PROJECT}" --fetch-sources
fi

echo ""
echo "=== OBS Bootstrap Summary ==="
echo "Staging project: https://build.opensuse.org/project/show/${STAGING_PROJECT}"
echo "Stable project:  https://build.opensuse.org/project/show/${OBS_PROJECT}"
osc -A "${OBS_API}" repos "${STAGING_PROJECT}" || true
osc -A "${OBS_API}" results "${STAGING_PROJECT}" monitorize || true
echo ""
echo "Once staging builds succeed and pass verification, promote to stable with:"
echo "  ./packaging/obs/sync.sh --project ${STAGING_PROJECT} --promote ${OBS_PROJECT}"

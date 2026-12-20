#!/usr/bin/env bash
# Build a local / self-hosted Flatpak bundle for com.vinnavan.monitorize.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
MANIFEST="${SCRIPT_DIR}/com.vinnavan.monitorize.yml"
APP_ID="com.vinnavan.monitorize"

CUDA_POLICY="on"
LOCAL_SUNSHINE=0
SKIP_SMOKE=0
BUILD_DIR="${ROOT_DIR}/build/flatpak/build-dir"
REPO_DIR="${ROOT_DIR}/build/flatpak/repo"
STATE_DIR="${ROOT_DIR}/.flatpak-builder"
OUTPUT_BUNDLE=""
BUILD_JOBS="${MONITORIZE_BUILD_JOBS:-4}"

usage() {
    cat <<'EOF'
Usage: packaging/flatpak/build.sh [OPTIONS]

Build a local/self-hosted .flatpak bundle for com.vinnavan.monitorize.

Options:
  --cuda=on|off       Enable or disable CUDA/NVENC build (default: on)
  --local-sunshine    Build directly from local external/sunshine checkout
                      instead of fetching the pinned git commit from GitHub
  --skip-smoke        Skip post-build runtime, QML, and Sunshine checks
  --build-dir PATH    Flatpak builder output directory
  --repo-dir PATH     Local OSTree repository directory
  --output PATH       Destination .flatpak bundle path
  -h, --help          Show this help message

Environment:
  MONITORIZE_BUILD_JOBS  Parallel build jobs (default: 4)
EOF
}

while (( $# > 0 )); do
    case "$1" in
        --cuda=on) CUDA_POLICY="on"; shift ;;
        --cuda=off) CUDA_POLICY="off"; shift ;;
        --cuda)
            [[ $# -ge 2 ]] || { echo "error: --cuda requires on or off" >&2; exit 2; }
            [[ "$2" == "on" || "$2" == "off" ]] || { echo "error: --cuda expected on or off, got $2" >&2; exit 2; }
            CUDA_POLICY="$2"
            shift 2
            ;;
        --local-sunshine) LOCAL_SUNSHINE=1; shift ;;
        --skip-smoke) SKIP_SMOKE=1; shift ;;
        --build-dir)
            [[ $# -ge 2 ]] || { echo "error: --build-dir requires a path" >&2; exit 2; }
            BUILD_DIR="$2"; shift 2
            ;;
        --repo-dir)
            [[ $# -ge 2 ]] || { echo "error: --repo-dir requires a path" >&2; exit 2; }
            REPO_DIR="$2"; shift 2
            ;;
        --output)
            [[ $# -ge 2 ]] || { echo "error: --output requires a path" >&2; exit 2; }
            OUTPUT_BUNDLE="$2"; shift 2
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ ! "$BUILD_JOBS" =~ ^[1-9][0-9]*$ ]]; then
    echo "error: MONITORIZE_BUILD_JOBS must be a positive integer" >&2
    exit 2
fi

for cmd in flatpak flatpak-builder flock python3; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        echo "error: required command not found: ${cmd}" >&2
        exit 1
    fi
done

ARCH="$(flatpak --default-arch)"
case "${ARCH}" in
    x86_64|aarch64) ;;
    *) echo "error: unsupported Flatpak architecture: ${ARCH}" >&2; exit 1 ;;
esac

if [[ ! -f "${ROOT_DIR}/external/sunshine/CMakeLists.txt" ]]; then
    echo "error: external/sunshine submodule is missing. Run: git submodule update --init --recursive" >&2
    exit 1
fi

MANIFEST_JSON="$(flatpak-builder --show-manifest "${MANIFEST}")"
RUNTIME_REFS="$(python3 -c '
import json, sys
manifest = json.load(sys.stdin)
version = manifest["runtime-version"]
for component in [manifest["runtime"], manifest["sdk"], *manifest["sdk-extensions"]]:
    print(f"{component}//{version}")
' <<< "${MANIFEST_JSON}")"
mapfile -t runtime_refs <<< "${RUNTIME_REFS}"
for ref in "${runtime_refs[@]}"; do
    if ! flatpak info "${ref}" >/dev/null 2>&1; then
        echo "error: missing required Flatpak runtime/SDK: ${ref}" >&2
        echo "Install it with: flatpak install -y flathub ${ref}" >&2
        exit 1
    fi
done

VERSION="$(python3 -c 'import sys, tomllib, pathlib; print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["project"]["version"])' "${ROOT_DIR}/pyproject.toml")"
if [[ -z "${OUTPUT_BUNDLE}" ]]; then
    OUTPUT_BUNDLE="${ROOT_DIR}/dist/flatpak/monitorize-${VERSION}-${ARCH}.flatpak"
fi

mkdir -p "$(dirname -- "${BUILD_DIR}")" "$(dirname -- "${REPO_DIR}")" "${STATE_DIR}" "$(dirname -- "${OUTPUT_BUNDLE}")"
exec 9>"${STATE_DIR}/monitorize-build.lock"
flock 9

EFFECTIVE_MANIFEST="${MANIFEST}"
TMP_MANIFEST=""
TMP_BUNDLE=""
cleanup() {
    [[ -z "${TMP_MANIFEST}" ]] || rm -f -- "${TMP_MANIFEST}"
    [[ -z "${TMP_BUNDLE}" ]] || rm -f -- "${TMP_BUNDLE}"
}
trap cleanup EXIT

if [[ "${CUDA_POLICY}" == "off" || "${LOCAL_SUNSHINE}" -eq 1 ]]; then
    # Flatpak Builder includes the manifest filename in its cache key.
    TMP_MANIFEST="${SCRIPT_DIR}/.com.vinnavan.monitorize.cuda-${CUDA_POLICY}.local-${LOCAL_SUNSHINE}.yml"
    python3 - "${MANIFEST}" "${TMP_MANIFEST}" "${CUDA_POLICY}" "${LOCAL_SUNSHINE}" <<'PY'
import pathlib, re, sys

src, dst, cuda_policy, local_sunshine = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
text = pathlib.Path(src).read_text(encoding="utf-8")

if cuda_policy == "off":
    cuda_mod = "  - modules/cuda.json\n"
    cuda_compiler = "      - -DCMAKE_CUDA_COMPILER=/app/cuda/bin/nvcc\n"
    cuda_flag = "      - -DSUNSHINE_ENABLE_CUDA=ON\n"
    for needle in (cuda_mod, cuda_compiler, cuda_flag):
        if needle not in text:
            raise SystemExit(f"error: expected CUDA manifest entry not found: {needle.strip()}")
    text = text.replace(cuda_mod, "", 1)
    text = text.replace(cuda_compiler, "", 1)
    text = text.replace(cuda_flag, "      - -DSUNSHINE_ENABLE_CUDA=OFF\n", 1)

if local_sunshine:
    local_dir_source = (
        "      - type: dir\n"
        "        path: ../../external/sunshine\n"
        "        skip:\n"
        "          - .git\n"
        "          - build\n"
        "          - cmake-build-tests\n"
        "          - node_modules\n"
        "          - junit.xml\n"
        "          - .flatpak-builder\n"
    )
    text, count = re.subn(
        r"      - type: git\n        url: https://github\.com/vinnavannewton/monitorize-sunshine\.git\n"
        r"(?:        branch: [^\n]+\n)?        commit: [0-9a-f]{40}\n",
        local_dir_source,
        text,
        count=1,
    )
    if count != 1:
        raise SystemExit("error: could not locate Sunshine git source block in manifest")

pathlib.Path(dst).write_text(text, encoding="utf-8")
PY
    EFFECTIVE_MANIFEST="${TMP_MANIFEST}"
fi

echo "==> Building ${APP_ID} ${VERSION} (${ARCH}, cuda=${CUDA_POLICY}, local-sunshine=${LOCAL_SUNSHINE}, jobs=${BUILD_JOBS})"
flatpak-builder \
    --force-clean \
    --default-branch=master \
    --disable-rofiles-fuse \
    --disable-updates \
    --jobs="${BUILD_JOBS}" \
    --state-dir="${STATE_DIR}" \
    --repo="${REPO_DIR}" \
    "${BUILD_DIR}" \
    "${EFFECTIVE_MANIFEST}"

if [[ "${SKIP_SMOKE}" -eq 0 ]]; then
    echo "==> Running headless smoke checks against the Flatpak Platform runtime"
    runtime=(flatpak build --runtime --readonly "${BUILD_DIR}")
    "${runtime[@]}" python3 -c 'import dbus; from gi.repository import GLib, Gio'
    "${runtime[@]}" /app/bin/sunshine --version
    "${runtime[@]}" /app/share/monitorize/flatpak-host-setup/monitorize-kms-bridge --version
    timeout 60s flatpak build --runtime --readonly \
        --bind-mount="/run/monitorize-qml-smoke.py=${ROOT_DIR}/scripts/ci-qml-smoke.py" \
        "${BUILD_DIR}" python3 /run/monitorize-qml-smoke.py
fi

echo "==> Exporting bundle to ${OUTPUT_BUNDLE}"
TMP_BUNDLE="$(mktemp "${OUTPUT_BUNDLE}.XXXXXX")"
flatpak build-bundle --runtime-repo=https://flathub.org/repo/flathub.flatpakrepo \
    "${REPO_DIR}" "${TMP_BUNDLE}" "${APP_ID}" master
chmod 0644 "${TMP_BUNDLE}"
mv -f -- "${TMP_BUNDLE}" "${OUTPUT_BUNDLE}"
TMP_BUNDLE=""

echo ""
echo "Flatpak bundle ready: ${OUTPUT_BUNDLE}"
echo "Install with:"
echo "  flatpak install --user -y ${OUTPUT_BUNDLE}"
echo "Run with:"
echo "  flatpak run ${APP_ID}"

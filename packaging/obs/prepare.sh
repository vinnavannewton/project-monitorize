#!/usr/bin/env bash
# Prepare self-contained, offline-ready Open Build Service (OBS) package
# sources by adapting Monitorize's existing Arch, Fedora, Tumbleweed, and
# Debian/Ubuntu recipes.
#
# Usage:
#   ./packaging/obs/prepare.sh [--output-dir DIR] [--metadata-only] [--fetch-sources] [--target TARGET]

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

OUTPUT_DIR="${PROJECT_ROOT}/dist/obs/sources"
METADATA_ONLY=0
FETCH_SOURCES=0
SELECTED_TARGET="all"

usage() {
    cat <<'USAGE'
Usage: ./packaging/obs/prepare.sh [OPTIONS]

Options:
  --output-dir DIR   Destination directory for prepared OBS sources (default: dist/obs/sources)
  --metadata-only    Generate adapted recipes (.spec, PKGBUILD, .dsc, _constraints) without
                     archiving large source tarballs or downloading FFmpeg/Boost (for CI validation).
  --fetch-sources    Download and SHA256-verify FFmpeg and Boost archives into the output dir.
  --target TARGET    Prepare a single target (arch, fedora, tumbleweed, ubuntu-24.04, ubuntu-26.04, debian-trixie, or all).
  -h, --help         Show this help message.
USAGE
}

while (( $# )); do
    case "$1" in
        --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        --metadata-only) METADATA_ONLY=1; shift ;;
        --fetch-sources) FETCH_SOURCES=1; shift ;;
        --target) SELECTED_TARGET="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

cd "${PROJECT_ROOT}"

# Read canonical version and dependency pins from pyproject.toml & packaging/dependencies.toml.
eval "$(python3 - <<'PYTHON'
import shlex, tomllib
from pathlib import Path

proj = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
deps = tomllib.loads(Path("packaging/dependencies.toml").read_text(encoding="utf-8"))
pairs = {
    "VERSION": proj["project"]["version"],
    "SUNSHINE_COMMIT": deps["sunshine"]["commit"],
    "FFMPEG_TAG": deps["ffmpeg"]["tag"],
    "FFMPEG_SHA256": deps["ffmpeg"]["x86_64_sha256"],
    "BOOST_VERSION": deps["boost"]["version"],
    "BOOST_SHA256": deps["boost"]["sha256"],
    "NODE_VERSION": deps["node"]["version"],
    "NODE_SHA256": deps["node"]["sha256"],
}
for k, v in pairs.items():
    print(f"{k}={shlex.quote(str(v))}")
PYTHON
)"

mkdir -p "${OUTPUT_DIR}"
pkg_dir="${OUTPUT_DIR}/monitorize"
rm -rf "${pkg_dir}"
mkdir -p "${pkg_dir}"

cp "${SCRIPT_DIR}/_constraints" "${pkg_dir}/_constraints"
sed "s/__MONITORIZE_VERSION__/${VERSION}/g" "${SCRIPT_DIR}/_service.tmpl" > "${pkg_dir}/_service"

source_tarball="${pkg_dir}/monitorize-${VERSION}.tar.gz"
source_sha="0000000000000000000000000000000000000000000000000000000000000000"

if (( ! METADATA_ONLY )); then
    echo "Archiving Monitorize ${VERSION} with recursive submodules..."
    tmp_stage="$(mktemp -d)"
    trap 'rm -rf "${tmp_stage}"' EXIT
    stage_root="${tmp_stage}/monitorize-${VERSION}"
    mkdir -p "${stage_root}"
    git archive --format=tar HEAD | tar -xf - -C "${stage_root}"
    mapfile -t submodule_status < <(git submodule status --recursive)
    for line in "${submodule_status[@]}"; do
        read -r _sha path _rest <<< "${line:1}"
        [[ -n "${path}" ]] || continue
        mkdir -p "${stage_root}/${path}"
        git -C "${path}" archive --format=tar HEAD | tar -xf - -C "${stage_root}/${path}"
    done
    source_date_epoch="$(git show -s --format=%ct HEAD)"
    tar --sort=name --mtime="@${source_date_epoch}" --owner=0 --group=0 --numeric-owner \
        -C "${tmp_stage}" -cf - "monitorize-${VERSION}" | gzip -n > "${source_tarball}"
    source_sha="$(sha256sum "${source_tarball}" | awk '{print $1}')"

    if (( FETCH_SOURCES )); then
        ffmpeg_url="https://github.com/LizardByte/build-deps/releases/download/${FFMPEG_TAG}/Linux-x86_64-ffmpeg.tar.gz"
        boost_url="https://github.com/boostorg/boost/releases/download/boost-${BOOST_VERSION}/boost-${BOOST_VERSION}-cmake.tar.xz"
        echo "Downloading and verifying FFmpeg (${FFMPEG_TAG})..."
        curl --fail --location --retry 3 --output "${pkg_dir}/Linux-x86_64-ffmpeg.tar.gz" "${ffmpeg_url}"
        printf '%s  %s\n' "${FFMPEG_SHA256}" "${pkg_dir}/Linux-x86_64-ffmpeg.tar.gz" | sha256sum --check --strict
        echo "Downloading and verifying Boost (${BOOST_VERSION})..."
        curl --fail --location --retry 3 --output "${pkg_dir}/boost-${BOOST_VERSION}-cmake.tar.xz" "${boost_url}"
        printf '%s  %s\n' "${BOOST_SHA256}" "${pkg_dir}/boost-${BOOST_VERSION}-cmake.tar.xz" | sha256sum --check --strict
    fi
fi

# 1. Arch Linux (OBS Arch_Extra) — standalone PKGBUILD with no Podman wrapper dependency.
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "arch" ]]; then
    for f in dependencies.sh monitorize.install monitorize-wrapper \
             monitorize-remote-login-guard.hook monitorize-remote-login-remove.hook; do
        cp "${PROJECT_ROOT}/packaging/arch/${f}" "${pkg_dir}/${f}"
    done
    # Generate OBS-adapted PKGBUILD: offline mode + CUDA disabled for public OBS compliance
    # (FFmpeg NVENC hardware encoding remains enabled via runtime libnvidia-encode.so.1).
    {
        echo "# Generated by packaging/obs/prepare.sh for Open Build Service (Arch_Extra)."
        echo "export MONITORIZE_ENABLE_CUDA=0"
        echo "export MONITORIZE_OFFLINE=1"
        echo "export MONITORIZE_SUNSHINE_COMMIT=${SUNSHINE_COMMIT}"
        sed \
            -e "s/__MONITORIZE_SOURCE_SHA256__/${source_sha}/" \
            -e "s/__SUNSHINE_FFMPEG_SHA256__/${FFMPEG_SHA256}/" \
            -e "s/__BOOST_SHA256__/${BOOST_SHA256}/" \
            "${PROJECT_ROOT}/packaging/arch/PKGBUILD"
    } > "${pkg_dir}/PKGBUILD"
fi

# 2. Fedora RPM (OBS Fedora_44, Fedora_45)
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "fedora" || "${SELECTED_TARGET}" == "fedora-44" || "${SELECTED_TARGET}" == "fedora-45" ]]; then
    cp "${PROJECT_ROOT}/packaging/fedora/monitorize.sysusers" "${pkg_dir}/monitorize.sysusers"
    # OBS uses project.conf (%define _without_cuda 1); keep spec unified.
    cp "${PROJECT_ROOT}/packaging/rpm/monitorize.spec" "${pkg_dir}/monitorize-fedora.spec"
fi

# 3. openSUSE Tumbleweed RPM (OBS openSUSE_Tumbleweed)
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "tumbleweed" ]]; then
    cp "${PROJECT_ROOT}/packaging/fedora/monitorize.sysusers" "${pkg_dir}/monitorize.sysusers"
    cp "${PROJECT_ROOT}/packaging/tumbleweed/monitorize-rpmlintrc" "${pkg_dir}/monitorize-rpmlintrc"
    cp "${PROJECT_ROOT}/packaging/tumbleweed/monitorize.changes" "${pkg_dir}/monitorize.changes"
    cp "${PROJECT_ROOT}/packaging/tumbleweed/monitorize.spec" "${pkg_dir}/monitorize.spec"
fi

# 4. Debian / Ubuntu source packages (.dsc + debian.tar.xz)
prepare_deb_target() {
    local target="$1" obs_suffix="$2"
    local deb_dir="${PROJECT_ROOT}/packaging/deb/${target}"
    local deb_stage="${pkg_dir}/deb-${target}"
    mkdir -p "${deb_stage}/debian"
    cp -a "${deb_dir}/debian/." "${deb_stage}/debian/"

    # Inject OBS-safe defaults into debian/rules (no CUDA toolkit on public OBS;
    # FFmpeg NVENC hardware encoding remains preserved).
    cat > "${deb_stage}/debian/rules" <<RULES
#!/usr/bin/make -f
export MONITORIZE_DEB_TARGET = ${target}
export MONITORIZE_ENABLE_CUDA = 0
export MONITORIZE_OFFLINE = 1
include packaging/deb/common/rules.mk
RULES
    chmod 0755 "${deb_stage}/debian/rules"

    local deb_version
    deb_version="$(sed -n 's/^monitorize (\([^)]*\)).*/\1/p' "${deb_stage}/debian/changelog" | head -n 1)"
    local debian_tar="${pkg_dir}/monitorize_${deb_version}-${obs_suffix}.debian.tar.xz"
    tar --sort=name --owner=0 --group=0 --numeric-owner -C "${deb_stage}" -cJf "${debian_tar}" debian
    local debian_sha debian_size
    debian_sha="$(sha256sum "${debian_tar}" | awk '{print $1}')"
    debian_size="$(stat -c %s "${debian_tar}")"
    local orig_size=0
    if [[ -f "${source_tarball}" ]]; then
        orig_size="$(stat -c %s "${source_tarball}")"
    fi

    # Extract Build-Depends from canonical control file (single source of truth).
    local build_deps
    build_deps="$(python3 - "${deb_stage}/debian/control" <<'PYTHON'
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r"^Build-Depends:(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
deps = [d.strip() for d in m.group(1).replace("\n", " ").split(",") if d.strip()]
# On public OBS without CUDA, gcc-14/g++-14 are not required when system gcc is used.
print(", ".join(deps))
PYTHON
)"

    local dsc_file="${pkg_dir}/monitorize-${obs_suffix}.dsc"
    cat > "${dsc_file}" <<DSC
Format: 3.0 (quilt)
Source: monitorize
Binary: monitorize
Architecture: amd64
Version: ${deb_version}
Maintainer: Monitorize contributors <noreply@example.com>
Homepage: https://github.com/vinnavannewton/project-monitorize
Standards-Version: 4.7.2
Build-Depends: ${build_deps}
Package-List:
 monitorize deb utils optional arch=amd64
Checksums-Sha256:
 ${source_sha} ${orig_size} monitorize-${VERSION}.tar.gz
 ${debian_sha} ${debian_size} $(basename "${debian_tar}")
Files:
 00000000000000000000000000000000 ${orig_size} monitorize-${VERSION}.tar.gz
 $(md5sum "${debian_tar}" | awk '{print $1}') ${debian_size} $(basename "${debian_tar}")
DSC
    rm -rf "${deb_stage}"
}

if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "ubuntu-24.04" ]]; then
    prepare_deb_target "ubuntu-24.04" "xUbuntu_24.04"
fi
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "ubuntu-26.04" ]]; then
    prepare_deb_target "ubuntu-26.04" "xUbuntu_26.04"
fi
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "debian-trixie" ]]; then
    prepare_deb_target "debian-trixie" "Debian_13"
fi

# Record provenance manifest for reproducibility.
python3 - "${pkg_dir}/obs-manifest.json" "${VERSION}" "${SUNSHINE_COMMIT}" "${FFMPEG_TAG}" "${BOOST_VERSION}" "${METADATA_ONLY}" <<'PYTHON'
import json, subprocess, sys
from pathlib import Path
out, ver, sun, ff, boost, meta = sys.argv[1:7]
commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
Path(out).write_text(json.dumps({
    "monitorize_version": ver,
    "source_commit": commit,
    "sunshine_commit": sun,
    "ffmpeg_tag": ff,
    "boost_version": boost,
    "metadata_only": meta == "1",
    "obs_cuda_enabled": False,
    "obs_nvenc_preserved": True,
}, indent=2) + "\n", encoding="utf-8")
PYTHON

echo "Prepared OBS package sources in: ${pkg_dir}"

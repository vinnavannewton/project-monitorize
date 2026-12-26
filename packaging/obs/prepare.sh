#!/usr/bin/env bash
# Prepare self-contained, offline-ready Open Build Service (OBS) package
# sources by adapting Monitorize's canonical Arch, Fedora, Tumbleweed, and
# Debian/Ubuntu recipes into unified multi-distro OBS sources.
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
                     archiving large source tarballs, building Web UI assets, or fetching
                     FFmpeg/Boost (for credential-free CI validation).
  --fetch-sources    Stage SHA256-verified FFmpeg and Boost archives (reusing local cached
                     copies when checksums match, otherwise downloading from upstream).
  --target TARGET    Prepare a single target (arch, fedora, tumbleweed, ubuntu-24.04,
                     ubuntu-26.04, debian-trixie, or all).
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
import re, shlex, tomllib
from pathlib import Path

proj = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
deps = tomllib.loads(Path("packaging/dependencies.toml").read_text(encoding="utf-8"))
pkgbuild = Path("packaging/arch/PKGBUILD").read_text(encoding="utf-8")
m_pkgrel = re.search(r"^pkgrel=(\d+)", pkgbuild, re.MULTILINE)
arch_pkgrel = m_pkgrel.group(1) if m_pkgrel else "1"

pairs = {
    "VERSION": proj["project"]["version"],
    "ARCH_PKGREL": arch_pkgrel,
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
cp "${SCRIPT_DIR}/sunshine-prebuilt-webui.patch" "${pkg_dir}/sunshine-prebuilt-webui.patch"
sed "s/__MONITORIZE_VERSION__/${VERSION}/g" "${SCRIPT_DIR}/_service.tmpl" > "${pkg_dir}/_service"

orig_tarball="${pkg_dir}/monitorize_${VERSION}.orig.tar.gz"
ffmpeg_tarball="${pkg_dir}/monitorize_${VERSION}.orig-ffmpeg.tar.gz"
boost_tarball="${pkg_dir}/monitorize_${VERSION}.orig-boost.tar.xz"
webui_tarball="${pkg_dir}/monitorize_${VERSION}.orig-webui.tar.gz"

dummy_sha256="0000000000000000000000000000000000000000000000000000000000000000"
dummy_sha1="0000000000000000000000000000000000000000"
dummy_md5="00000000000000000000000000000000"

orig_sha256="${dummy_sha256}"; orig_sha1="${dummy_sha1}"; orig_md5="${dummy_md5}"; orig_size=0
ffmpeg_sha256="${FFMPEG_SHA256}"; ffmpeg_sha1="${dummy_sha1}"; ffmpeg_md5="${dummy_md5}"; ffmpeg_size=0
boost_sha256="${BOOST_SHA256}"; boost_sha1="${dummy_sha1}"; boost_md5="${dummy_md5}"; boost_size=0
webui_sha256="${dummy_sha256}"; webui_sha1="${dummy_sha1}"; webui_md5="${dummy_md5}"; webui_size=0

stage_verified_source() {
    local dst="$1" expected_sha="$2" url="$3"
    shift 3
    local candidate
    for candidate in "$@"; do
        if [[ -f "${candidate}" ]] && printf '%s  %s\n' "${expected_sha}" "${candidate}" | sha256sum --check --strict --status 2>/dev/null; then
            echo "Reusing verified cached archive: ${candidate}"
            cp -p "${candidate}" "${dst}"
            return 0
        fi
    done
    echo "Downloading and verifying $(basename "${url}")..."
    curl --fail --location --retry 3 --output "${dst}.part" "${url}"
    printf '%s  %s\n' "${expected_sha}" "${dst}.part" | sha256sum --check --strict
    mv "${dst}.part" "${dst}"
}

if (( ! METADATA_ONLY )); then
    tmp_stage="$(mktemp -d)"
    trap 'rm -rf "${tmp_stage}"' EXIT

    echo "Archiving Monitorize ${VERSION} with recursive submodules..."
    stage_root="${tmp_stage}/monitorize-${VERSION}"
    mkdir -p "${stage_root}"
    git archive --format=tar HEAD | tar -xf - -C "${stage_root}"
    mapfile -t submodule_status < <(git submodule status --recursive)
    for line in "${submodule_status[@]}"; do
        read -r _sha path _rest <<< "${line:1}"
        [[ -n "${path}" ]] || continue
        # Linux OBS builds supply prebuilt FFmpeg binaries via orig-ffmpeg.tar.gz.
        # Only build-deps/package-lock.cmake and build-deps/.../Vulkan-Headers are
        # referenced by Sunshine's Linux CMake build; skip the ~2.1 GiB Windows AMF
        # and FFmpeg codec source trees so orig.tar.gz stays lean (~20 MiB vs 727 MiB).
        case "${path}" in
            external/sunshine/third-party/build-deps/third-party/FFmpeg/Vulkan-Headers) ;;
            external/sunshine/third-party/build-deps/third-party/FFmpeg/*) continue ;;
        esac
        mkdir -p "${stage_root}/${path}"
        git -C "${path}" archive --format=tar HEAD | tar -xf - -C "${stage_root}/${path}"
    done
    source_date_epoch="$(git show -s --format=%ct HEAD)"
    tar --sort=name --mtime="@${source_date_epoch}" --owner=0 --group=0 --numeric-owner \
        -C "${tmp_stage}" -cf - "monitorize-${VERSION}" | gzip -n > "${orig_tarball}"
    orig_sha256="$(sha256sum "${orig_tarball}" | awk '{print $1}')"
    orig_sha1="$(sha1sum "${orig_tarball}" | awk '{print $1}')"
    orig_md5="$(md5sum "${orig_tarball}" | awk '{print $1}')"
    orig_size="$(stat -c %s "${orig_tarball}")"

    echo "Building static Sunshine Web UI assets (offline-safe for OBS workers)..."
    command -v node >/dev/null 2>&1 || { echo "Error: node (>= 20.19) is required to build prebuilt Sunshine Web UI assets." >&2; exit 1; }
    command -v npm >/dev/null 2>&1 || { echo "Error: npm is required to build prebuilt Sunshine Web UI assets." >&2; exit 1; }
    node -e 'const [maj,min]=process.versions.node.split(".").map(Number); if (!(maj>20 || (maj===20 && min>=19))) { console.error("Node >= 20.19 required, found", process.versions.node); process.exit(1); }'

    webui_build_src="${tmp_stage}/sunshine-webui-src"
    webui_out="${tmp_stage}/sunshine-webui-out"
    mkdir -p "${webui_build_src}" "${webui_out}"
    cp -a "${stage_root}/external/sunshine/." "${webui_build_src}/"

    npm_env=()
    for cache_dir in \
        "${PROJECT_ROOT}/dist/rpm/fedora-44/cache/npm" \
        "${PROJECT_ROOT}/dist/rpm/fedora-45/cache/npm" \
        "${PROJECT_ROOT}/dist/deb/ubuntu-26.04/cache/npm" \
        "${PROJECT_ROOT}/dist/arch/cache/npm"; do
        if [[ -d "${cache_dir}" ]]; then
            npm_env=(env "npm_config_cache=${cache_dir}")
            break
        fi
    done

    (
        cd "${webui_build_src}"
        "${npm_env[@]}" npm ci --ignore-scripts
        SUNSHINE_BUILD_HOMEBREW="" \
        SUNSHINE_SOURCE_ASSETS_DIR="${webui_build_src}/src_assets" \
        SUNSHINE_ASSETS_DIR="${webui_out}" \
            "${npm_env[@]}" npm run build
    )
    test -f "${webui_out}/assets/web/index.html"
    mkdir -p "${tmp_stage}/webui-pack/webui"
    cp -a "${webui_out}/assets/web/." "${tmp_stage}/webui-pack/webui/"
    tar --sort=name --mtime="@${source_date_epoch}" --owner=0 --group=0 --numeric-owner \
        -C "${tmp_stage}/webui-pack" -cf - "webui" | gzip -n > "${webui_tarball}"
    webui_sha256="$(sha256sum "${webui_tarball}" | awk '{print $1}')"
    webui_sha1="$(sha1sum "${webui_tarball}" | awk '{print $1}')"
    webui_md5="$(md5sum "${webui_tarball}" | awk '{print $1}')"
    webui_size="$(stat -c %s "${webui_tarball}")"

    if (( FETCH_SOURCES )); then
        ffmpeg_url="https://github.com/LizardByte/build-deps/releases/download/${FFMPEG_TAG}/Linux-x86_64-ffmpeg.tar.gz"
        boost_url="https://github.com/boostorg/boost/releases/download/boost-${BOOST_VERSION}/boost-${BOOST_VERSION}-cmake.tar.xz"

        stage_verified_source "${ffmpeg_tarball}" "${FFMPEG_SHA256}" "${ffmpeg_url}" \
            "${PROJECT_ROOT}/dist/rpm/fedora-45/cache/sources/Linux-x86_64-ffmpeg.tar.gz" \
            "${PROJECT_ROOT}/dist/rpm/fedora-44/cache/sources/Linux-x86_64-ffmpeg.tar.gz" \
            "${PROJECT_ROOT}/dist/rpm/tumbleweed/cache/sources/Linux-x86_64-ffmpeg.tar.gz" \
            "${PROJECT_ROOT}/dist/deb/ubuntu-26.04/cache/sources/Linux-x86_64-ffmpeg.tar.gz" \
            "${PROJECT_ROOT}/dist/deb/ubuntu-24.04/cache/sources/Linux-x86_64-ffmpeg.tar.gz"

        stage_verified_source "${boost_tarball}" "${BOOST_SHA256}" "${boost_url}" \
            "${PROJECT_ROOT}/dist/deb/ubuntu-26.04/cache/sources/boost-${BOOST_VERSION}-cmake.tar.xz" \
            "${PROJECT_ROOT}/dist/deb/ubuntu-24.04/cache/sources/boost-${BOOST_VERSION}-cmake.tar.xz" \
            "${PROJECT_ROOT}/dist/arch/cache/sources/boost-${BOOST_VERSION}-${BOOST_SHA256:0:12}-cmake.tar.xz" \
            "${PROJECT_ROOT}/dist/arch/no-cuda/cache/sources/boost-${BOOST_VERSION}-${BOOST_SHA256:0:12}-cmake.tar.xz"

        ffmpeg_sha1="$(sha1sum "${ffmpeg_tarball}" | awk '{print $1}')"
        ffmpeg_md5="$(md5sum "${ffmpeg_tarball}" | awk '{print $1}')"
        ffmpeg_size="$(stat -c %s "${ffmpeg_tarball}")"

        boost_sha1="$(sha1sum "${boost_tarball}" | awk '{print $1}')"
        boost_md5="$(md5sum "${boost_tarball}" | awk '{print $1}')"
        boost_size="$(stat -c %s "${boost_tarball}")"
    fi
fi

# 1. Arch Linux (OBS Arch_Extra) — self-contained PKGBUILD with static depends/makedepends
#    (OBS's Perl PKGBUILD parser does not execute `source` or command substitutions).
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "arch" ]]; then
    for f in monitorize.install monitorize-wrapper \
             monitorize-remote-login-guard.hook monitorize-remote-login-remove.hook; do
        cp "${PROJECT_ROOT}/packaging/arch/${f}" "${pkg_dir}/${f}"
    done

    eval "$(MONITORIZE_ENABLE_CUDA=0 bash -c '
        source "'"${PROJECT_ROOT}/packaging/arch/dependencies.sh"'"
        printf "ARCH_RUNTIME_DEPS=("
        for d in "${monitorize_runtime_deps[@]}"; do printf "%q " "$d"; done
        printf ")\n"
        printf "ARCH_BUILD_DEPS=("
        for d in "${monitorize_build_deps[@]}"; do
            case "$d" in
                nodejs|npm|namcap) continue ;;
            esac
            printf "%q " "$d"
        done
        printf ")\n"
    ')"

    wrapper_sha256="$(sha256sum "${pkg_dir}/monitorize-wrapper" | awk '{print $1}')"
    guard_sha256="$(sha256sum "${pkg_dir}/monitorize-remote-login-guard.hook" | awk '{print $1}')"
    remove_sha256="$(sha256sum "${pkg_dir}/monitorize-remote-login-remove.hook" | awk '{print $1}')"
    patch_sha256="$(sha256sum "${pkg_dir}/sunshine-prebuilt-webui.patch" | awk '{print $1}')"

    arch_depends_lines=""
    for d in "${ARCH_RUNTIME_DEPS[@]}"; do
        arch_depends_lines+="    '${d}'"$'\n'
    done
    arch_makedepends_lines=""
    for d in "${ARCH_BUILD_DEPS[@]}"; do
        arch_makedepends_lines+="    '${d}'"$'\n'
    done

    cat > "${pkg_dir}/PKGBUILD" <<PKGBUILD_EOF
# Generated by packaging/obs/prepare.sh for Open Build Service (Arch_Extra).
# Public OBS builds disable proprietary CUDA (SUNSHINE_ENABLE_CUDA=OFF) while
# preserving NVIDIA NVENC hardware encoding, VA-API, Vulkan, Wayland, KWin,
# Portal, X11, KMS, and static Boost linking.
pkgname=monitorize
pkgver=${VERSION}
pkgrel=${ARCH_PKGREL}
pkgdesc='Sunshine-backed virtual displays for Moonlight clients'
arch=('x86_64')
url='https://github.com/vinnavannewton/project-monitorize'
license=('GPL-3.0-only')
install=monitorize.install
options=('!debug')
depends=(
${arch_depends_lines})
makedepends=(
${arch_makedepends_lines})
optdepends=(
    'firewalld: optional firewall integration'
    'ufw: optional firewall integration'
    'monitorize-vkms>=0.3.0: VKMS virtual displays, including virtual login-screen displays'
    'nvidia-utils: NVIDIA GPU NVENC hardware encoding'
)

source=(
    "monitorize_\${pkgver}.orig.tar.gz"
    "monitorize_\${pkgver}.orig-ffmpeg.tar.gz"
    "monitorize_\${pkgver}.orig-boost.tar.xz"
    "monitorize_\${pkgver}.orig-webui.tar.gz"
    'monitorize-wrapper'
    'monitorize-remote-login-guard.hook'
    'monitorize-remote-login-remove.hook'
    'sunshine-prebuilt-webui.patch'
)
noextract=(
    "monitorize_\${pkgver}.orig-ffmpeg.tar.gz"
    "monitorize_\${pkgver}.orig-boost.tar.xz"
    "monitorize_\${pkgver}.orig-webui.tar.gz"
)
sha256sums=(
    '${orig_sha256}'
    '${ffmpeg_sha256}'
    '${boost_sha256}'
    '${webui_sha256}'
    '${wrapper_sha256}'
    '${guard_sha256}'
    '${remove_sha256}'
    '${patch_sha256}'
)

prepare() {
    cd "\${srcdir}/monitorize-\${pkgver}"
    python packaging/common/check-client-display-protocol.py external/sunshine
    patch --batch --forward -d external/sunshine -p1 \\
        < packaging/sunshine-strict-selection.patch
    patch --batch --forward -d external/sunshine -p1 \\
        < "\${srcdir}/sunshine-prebuilt-webui.patch"

    mkdir -p .ffmpeg-prepared .boost-prepared .webui-prepared
    tar -xzf "\${srcdir}/monitorize_\${pkgver}.orig-ffmpeg.tar.gz" \\
        -C .ffmpeg-prepared --strip-components=1 --no-same-owner
    tar -xJf "\${srcdir}/monitorize_\${pkgver}.orig-boost.tar.xz" \\
        -C .boost-prepared --strip-components=1 --no-same-owner
    tar -xzf "\${srcdir}/monitorize_\${pkgver}.orig-webui.tar.gz" \\
        -C .webui-prepared --strip-components=1 --no-same-owner
    test -f .ffmpeg-prepared/lib/libavcodec.a
    test -f .boost-prepared/CMakeLists.txt
    test -f .webui-prepared/index.html
    python packaging/common/patch-boost-cmake.py .boost-prepared external/sunshine
}

build() {
    cd "\${srcdir}/monitorize-\${pkgver}"
    python -m build --wheel --no-isolation

    CC=/usr/bin/gcc \\
    CFLAGS_EXTRA="\${CFLAGS}" LDFLAGS="\${LDFLAGS}" \\
        linux/native/kde_virtual_output/build.sh monitorize-kde-virtual-output

    export CC=/usr/bin/gcc
    export CXX=/usr/bin/g++
    export BRANCH=monitorize BUILD_VERSION=0.0.0
    export COMMIT=${SUNSHINE_COMMIT}

    cmake -B sunshine-build -S external/sunshine \\
        -DCMAKE_BUILD_TYPE=Release \\
        -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \\
        -DCMAKE_INSTALL_PREFIX=/usr \\
        -DBUILD_DOCS=OFF -DBUILD_TESTS=OFF \\
        -DBOOST_USE_STATIC=ON -DBUILD_SHARED_LIBS=OFF \\
        -DCUDA_FAIL_ON_MISSING=OFF \\
        -DFETCHCONTENT_SOURCE_DIR_BOOST="\${PWD}/.boost-prepared" \\
        -DFETCHCONTENT_FULLY_DISCONNECTED=ON \\
        -DFFMPEG_PREPARED_BINARIES="\${PWD}/.ffmpeg-prepared" \\
        -DGLAD_SKIP_PIP_INSTALL=ON \\
        -DPython_EXECUTABLE=/usr/bin/python \\
        -DSUNSHINE_ASSETS_DIR=/usr/share/monitorize/sunshine/assets \\
        -DSUNSHINE_ENABLE_CUDA=OFF \\
        -DSUNSHINE_ENABLE_DRM=ON \\
        -DSUNSHINE_ENABLE_KWIN=ON \\
        -DSUNSHINE_ENABLE_PORTAL=ON \\
        -DSUNSHINE_ENABLE_TRAY=OFF \\
        -DSUNSHINE_ENABLE_VAAPI=ON \\
        -DSUNSHINE_ENABLE_VULKAN=ON \\
        -DSUNSHINE_ENABLE_WAYLAND=ON \\
        -DSUNSHINE_ENABLE_X11=ON \\
        -DSUNSHINE_EXECUTABLE_PATH=/usr/libexec/monitorize/sunshine \\
        -DSUNSHINE_PREBUILT_WEB_UI="\${PWD}/.webui-prepared"

    cmake --build sunshine-build --parallel "\${MONITORIZE_BUILD_JOBS:-\$(nproc)}"
    ! grep -q 'src/platform/linux/cuda.cu' sunshine-build/compile_commands.json
}

check() {
    cd "\${srcdir}/monitorize-\${pkgver}"
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=linux python -m unittest \\
        linux.tests.test_remote_login_host linux.tests.test_remote_login_delivery \\
        linux.tests.test_remote_login_deployment
    desktop-file-validate packaging/fedora/monitorize.desktop
    desktop-file-validate packaging/fedora/monitorize-kde-virtual-output.desktop
    test -x monitorize-kde-virtual-output
    test -x sunshine-build/sunshine
    test -d sunshine-build/assets/web
    python packaging/common/check-elf-deps.py \\
        sunshine-build/sunshine monitorize-kde-virtual-output
    sunshine-build/sunshine --version

    MONITORIZE_SUNSHINE_BIN="\${PWD}/sunshine-build/sunshine" \\
    MONITORIZE_SUNSHINE_ASSETS_DIR="\${PWD}/sunshine-build/assets" \\
    PYTHONPATH=linux QT_QPA_PLATFORM=offscreen python - <<'PYTHON'
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuickWidgets import QQuickWidget
from monitorize.desktop import main_window
from monitorize.platform.sunshine_service import get_sunshine_assets_dir, get_sunshine_candidates
from monitorize.platform.utils import QML_DIR

command = get_sunshine_candidates()[0]
assert command[0].endswith('/sunshine-build/sunshine')
assert get_sunshine_assets_dir(command[0]).endswith('/sunshine-build/assets')
assert QQuickWidget is not None and main_window is not None
app = QGuiApplication([])
engine = QQmlEngine()
component = QQmlComponent(engine, QUrl.fromLocalFile(f'{QML_DIR}/main.qml'))
assert not component.isError(), '\\n'.join(error.toString() for error in component.errors())
PYTHON
}

package() {
    local _py_minor _py_next_minor
    _py_minor="\$(python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    _py_next_minor="\$(python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor + 1}")')"
    depends+=("python>=\${_py_minor}" "python<\${_py_next_minor}")

    cd "\${srcdir}/monitorize-\${pkgver}"
    python -m installer --destdir="\${pkgdir}" dist/*.whl
    python packaging/remote-login/install-assets.py --destdir "\${pkgdir}"
    install -Dpm 0644 "\${srcdir}/monitorize-remote-login-guard.hook" \\
        "\${pkgdir}/usr/share/libalpm/hooks/monitorize-remote-login-guard.hook"
    install -Dpm 0644 "\${srcdir}/monitorize-remote-login-remove.hook" \\
        "\${pkgdir}/usr/share/libalpm/hooks/monitorize-remote-login-remove.hook"

    install -Dpm 0755 "\${srcdir}/monitorize-wrapper" \\
        "\${pkgdir}/usr/bin/monitorize"
    install -Dpm 0755 monitorize-kde-virtual-output \\
        "\${pkgdir}/usr/bin/monitorize-kde-virtual-output"
    install -Dpm 0755 sunshine-build/sunshine \\
        "\${pkgdir}/usr/libexec/monitorize/sunshine"
    install -Dpm 0755 packaging/common/monitorize-system-setup \\
        "\${pkgdir}/usr/libexec/monitorize/monitorize-system-setup"
    install -dpm 0755 "\${pkgdir}/usr/share/monitorize/sunshine/assets"
    cp -aL sunshine-build/assets/. \\
        "\${pkgdir}/usr/share/monitorize/sunshine/assets/"

    install -Dpm 0644 packaging/fedora/monitorize.desktop \\
        "\${pkgdir}/usr/share/applications/monitorize.desktop"
    install -Dpm 0644 packaging/fedora/monitorize-kde-virtual-output.desktop \\
        "\${pkgdir}/usr/share/applications/monitorize-kde-virtual-output.desktop"
    install -Dpm 0644 linux/monitorize/assets/monitorize_desktop_logo.png \\
        "\${pkgdir}/usr/share/icons/hicolor/512x512/apps/monitorize.png"
    install -Dpm 0644 packaging/fedora/monitorize.xml \\
        "\${pkgdir}/usr/lib/firewalld/services/monitorize.xml"
    install -Dpm 0644 packaging/deb/common/monitorize.ufw.profile \\
        "\${pkgdir}/etc/ufw/applications.d/monitorize"
    install -Dpm 0644 packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy \\
        "\${pkgdir}/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy"
    install -Dpm 0644 packaging/fedora/70-monitorize-uinput.rules \\
        "\${pkgdir}/usr/lib/udev/rules.d/70-monitorize-uinput.rules"
    install -Dpm 0644 packaging/fedora/monitorize.sysusers \\
        "\${pkgdir}/usr/lib/sysusers.d/monitorize.conf"
    install -dpm 0755 "\${pkgdir}/usr/lib/modules-load.d"
    printf 'uinput\\n' > "\${pkgdir}/usr/lib/modules-load.d/monitorize.conf"
    install -Dpm 0644 LICENSE \\
        "\${pkgdir}/usr/share/licenses/monitorize/Monitorize-LICENSE"
    install -Dpm 0644 external/sunshine/LICENSE \\
        "\${pkgdir}/usr/share/licenses/monitorize/Sunshine-LICENSE"
    install -Dpm 0644 README.md \\
        "\${pkgdir}/usr/share/doc/monitorize/README.md"
}
PKGBUILD_EOF
fi

# 2. Unified RPM spec (OBS Fedora_44, Fedora_45, and openSUSE_Tumbleweed)
#    OBS uses a single <pkgname>.spec across all RPM repositories via %if 0%{?suse_version}.
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "fedora" || "${SELECTED_TARGET}" == "fedora-44" || "${SELECTED_TARGET}" == "fedora-45" || "${SELECTED_TARGET}" == "tumbleweed" ]]; then
    cp "${PROJECT_ROOT}/packaging/fedora/monitorize.sysusers" "${pkg_dir}/monitorize.sysusers"
    cp "${PROJECT_ROOT}/packaging/tumbleweed/monitorize-rpmlintrc" "${pkg_dir}/monitorize-rpmlintrc"
    cp "${PROJECT_ROOT}/packaging/tumbleweed/monitorize.changes" "${pkg_dir}/monitorize.changes"

    cat > "${pkg_dir}/monitorize.spec" <<SPEC_EOF
# Generated by packaging/obs/prepare.sh for Open Build Service
# (Fedora_44, Fedora_45, and openSUSE_Tumbleweed).
%global sunshine_commit ${SUNSHINE_COMMIT}
%if 0%{?suse_version}
%global _firewalld_dir %{_prefix}/lib/firewalld
%endif

Name:           monitorize
Version:        ${VERSION}
%if 0%{?suse_version}
Release:        0
%else
Release:        1%{?dist}
%endif
Summary:        Sunshine-backed virtual displays for Moonlight clients
License:        GPL-3.0-only
URL:            https://github.com/vinnavannewton/project-monitorize
Source0:        monitorize_%{version}.orig.tar.gz
Source1:        monitorize_%{version}.orig-ffmpeg.tar.gz
Source2:        monitorize.sysusers
Source3:        monitorize_%{version}.orig-webui.tar.gz
%if 0%{?suse_version}
Source4:        monitorize-rpmlintrc
Source5:        monitorize_%{version}.orig-boost.tar.xz
%endif
Source6:        sunshine-prebuilt-webui.patch
ExclusiveArch:  x86_64

BuildRequires:  binutils
BuildRequires:  cmake >= 3.26
BuildRequires:  curl
BuildRequires:  desktop-file-utils
BuildRequires:  gcc
BuildRequires:  gcc-c++
BuildRequires:  glib2-devel
BuildRequires:  libX11-devel
BuildRequires:  libXcursor-devel
BuildRequires:  libXfixes-devel
BuildRequires:  libXi-devel
BuildRequires:  libXinerama-devel
BuildRequires:  libXrandr-devel
BuildRequires:  libXtst-devel
BuildRequires:  libcap-devel
BuildRequires:  libcurl-devel
BuildRequires:  libdrm-devel
BuildRequires:  libevdev-devel
BuildRequires:  libva-devel
BuildRequires:  libxcb-devel
BuildRequires:  patch
BuildRequires:  pipewire-devel
BuildRequires:  python3-devel
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
BuildRequires:  systemd-rpm-macros
BuildRequires:  wayland-devel
BuildRequires:  wayland-protocols-devel

%if 0%{?suse_version}
BuildRequires:  Mesa-libGL-devel
BuildRequires:  firewall-macros
BuildRequires:  firewalld
BuildRequires:  git-core
BuildRequires:  hicolor-icon-theme
BuildRequires:  libgbm-devel
BuildRequires:  libgudev-1_0-devel
BuildRequires:  libminiupnpc-devel
BuildRequires:  libnuma-devel
BuildRequires:  libopenssl-devel
BuildRequires:  libopus-devel
BuildRequires:  nlohmann_json-devel
BuildRequires:  pkgconfig
BuildRequires:  pulseaudio-devel
BuildRequires:  python-rpm-macros
BuildRequires:  python3-Jinja2
BuildRequires:  python3-PyQt6
BuildRequires:  python3-cairo
BuildRequires:  python3-dbus-python
BuildRequires:  python3-gobject
BuildRequires:  shaderc
BuildRequires:  vulkan-devel

Requires:       /usr/sbin/usermod
Requires:       /usr/sbin/groupadd
Requires:       /usr/bin/getfacl
Requires:       nftables
Requires:       wlr-randr
Requires:       xrandr
Requires:       avahi
Requires:       firewalld
Requires:       hicolor-icon-theme
Requires:       iproute2
Requires:       /usr/sbin/getcap
Requires:       /usr/sbin/setcap
Requires:       /usr/bin/vainfo
Requires:       pkexec
Requires:       polkit
Requires:       openssl
Requires:       python3-Jinja2
Requires:       python3-PyQt6
Requires:       python3-cairo
Requires:       python3-dbus-python
Requires:       python3-gobject
Requires:       udev
Requires:       which
Requires:       xdg-desktop-portal
Suggests:       monitorize-vkms >= 0.3.0
Requires(pre):  sysuser-tools
Requires(post): kmod
Requires(post): udev
Requires(postun): udev
%else
BuildRequires:  bash
BuildRequires:  boost-devel >= 1.89.0
BuildRequires:  boost-static >= 1.89.0
BuildRequires:  firewalld-filesystem
BuildRequires:  git
BuildRequires:  glibc-langpack-en
BuildRequires:  glslc
BuildRequires:  json-devel
BuildRequires:  libgudev
BuildRequires:  make
BuildRequires:  mesa-libGL-devel
BuildRequires:  mesa-libgbm-devel
BuildRequires:  miniupnpc-devel
BuildRequires:  numactl-devel
BuildRequires:  openssl-devel
BuildRequires:  opus-devel
BuildRequires:  pkgconf-pkg-config
BuildRequires:  pulseaudio-libs-devel
BuildRequires:  pyproject-rpm-macros
BuildRequires:  python3-cairo
BuildRequires:  python3-dbus
BuildRequires:  python3-gobject
BuildRequires:  python3-jinja2
BuildRequires:  python3-pip
BuildRequires:  python3-pyqt6
BuildRequires:  redhat-rpm-config
BuildRequires:  systemd-udev
BuildRequires:  vulkan-loader-devel

Requires:       /usr/sbin/usermod
Requires:       /usr/sbin/groupadd
Requires:       /usr/bin/getfacl
Requires:       nftables
Requires:       wlr-randr
Requires:       xrandr
Requires:       avahi
Requires:       firewalld-filesystem
Requires:       iproute
Requires:       libva-utils
Requires:       polkit
Requires:       openssl
Requires:       python3-cairo
Requires:       python3-dbus
Requires:       python3-gobject
Requires:       python3-jinja2
Requires:       python3-pyqt6
Requires:       systemd-udev
Requires:       which
Requires:       xdg-desktop-portal
Suggests:       monitorize-vkms >= 0.3.0
Requires(post): kmod
%{?sysusers_requires_compat}
%endif

%description
Monitorize creates compositor-native virtual displays on KDE Plasma, GNOME,
and Hyprland and streams them to Moonlight clients through isolated, bundled
Sunshine instances. Optional kernel-backed virtual displays for preset and
custom resolutions use the separately packaged helper suggested by this RPM.

%prep
%autosetup -n %{name}-%{version}
python3 packaging/common/check-client-display-protocol.py external/sunshine
patch --batch --forward -d external/sunshine -p1 < packaging/sunshine-strict-selection.patch
patch --batch --forward -d external/sunshine -p1 < %{SOURCE6}
mkdir -p .ffmpeg-prepared .webui-prepared
tar -xzf %{SOURCE1} -C .ffmpeg-prepared --strip-components=1 --no-same-owner
tar -xzf %{SOURCE3} -C .webui-prepared --strip-components=1 --no-same-owner
test -f .ffmpeg-prepared/lib/libavcodec.a
test -f .webui-prepared/index.html
%if 0%{?suse_version}
mkdir -p .boost-prepared
tar -xJf %{SOURCE5} -C .boost-prepared --strip-components=1 --no-same-owner
test -f .boost-prepared/CMakeLists.txt
python3 packaging/common/patch-boost-cmake.py .boost-prepared external/sunshine
%endif

%build
%if !0%{?suse_version}
%pyproject_wheel
%endif

export CC=/usr/bin/gcc
export CXX=/usr/bin/g++
%if 0%{?suse_version}
RPM_OPT_FLAGS="%{optflags}" \
    linux/native/kde_virtual_output/build.sh monitorize-kde-virtual-output
export CFLAGS="%{optflags}"
export CXXFLAGS="%{optflags}"
unset LDFLAGS
boost_args="-DFETCHCONTENT_SOURCE_DIR_BOOST=\$PWD/.boost-prepared -DFETCHCONTENT_FULLY_DISCONNECTED=ON"
%else
RPM_OPT_FLAGS="%{build_cflags}" \
RPM_LD_FLAGS="%{build_ldflags}" \
    linux/native/kde_virtual_output/build.sh monitorize-kde-virtual-output
export CFLAGS="%{build_cflags}"
export CXXFLAGS="%{build_cxxflags}"
export LDFLAGS="%{build_ldflags}"
boost_args=""
%endif

export BRANCH=monitorize
export BUILD_VERSION=0.0.0
export COMMIT=%{sunshine_commit}

cmake -B sunshine-build -S external/sunshine \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_INSTALL_PREFIX=%{_prefix} \
    -DBUILD_DOCS=OFF \
    -DBUILD_TESTS=OFF \
    -DBOOST_USE_STATIC=ON \
    -DBUILD_SHARED_LIBS=OFF \
    -DCUDA_FAIL_ON_MISSING=OFF \
    -DSUNSHINE_ENABLE_CUDA=OFF \
    \$boost_args \
    -DFFMPEG_PREPARED_BINARIES="\$PWD/.ffmpeg-prepared" \
    -DGLAD_SKIP_PIP_INSTALL=ON \
    -DPython_EXECUTABLE=/usr/bin/python3 \
    -DSUNSHINE_ASSETS_DIR=%{_datadir}/monitorize/sunshine/assets \
    -DSUNSHINE_ENABLE_DRM=ON \
    -DSUNSHINE_ENABLE_KWIN=ON \
    -DSUNSHINE_ENABLE_PORTAL=ON \
    -DSUNSHINE_ENABLE_TRAY=OFF \
    -DSUNSHINE_ENABLE_VAAPI=ON \
    -DSUNSHINE_ENABLE_VULKAN=ON \
    -DSUNSHINE_ENABLE_WAYLAND=ON \
    -DSUNSHINE_ENABLE_X11=ON \
    -DSUNSHINE_EXECUTABLE_PATH=%{_libexecdir}/monitorize/sunshine \
    -DSUNSHINE_PREBUILT_WEB_UI="\$PWD/.webui-prepared"
cmake --build sunshine-build --parallel %{_smp_build_ncpus}
! grep -q 'src/platform/linux/cuda.cu' sunshine-build/compile_commands.json

%install
%if 0%{?suse_version}
python3 packaging/remote-login/install-assets.py --destdir %{buildroot}
install -d %{buildroot}%{python3_sitelib}
cp -a linux/monitorize %{buildroot}%{python3_sitelib}/
%else
%pyproject_install
%pyproject_save_files monitorize
python3 packaging/remote-login/install-assets.py --destdir %{buildroot}
chmod 0755 \
    %{buildroot}%{python3_sitelib}/monitorize/platform/login_capture_probe.py \
    %{buildroot}%{_prefix}/lib/monitorize-remote-login/monitorize/platform/login_capture_probe.py \
    %{buildroot}%{_libexecdir}/monitorize/remote-login/entry.py \
    %{buildroot}%{_libexecdir}/monitorize/remote-login/package-guard.py \
    %{buildroot}%{_libexecdir}/monitorize/remote-login/deploy.py
%endif

install -Dpm 0755 monitorize-kde-virtual-output \
    %{buildroot}%{_bindir}/monitorize-kde-virtual-output
install -Dpm 0755 sunshine-build/sunshine \
    %{buildroot}%{_libexecdir}/monitorize/sunshine
install -Dpm 0755 packaging/common/monitorize-system-setup \
    %{buildroot}%{_libexecdir}/monitorize/monitorize-system-setup
mkdir -p %{buildroot}%{_datadir}/monitorize/sunshine/assets
cp -aL sunshine-build/assets/. \
    %{buildroot}%{_datadir}/monitorize/sunshine/assets/

cat > %{buildroot}%{_bindir}/monitorize <<'WRAPPER'
#!/usr/bin/bash
export MONITORIZE_SUNSHINE_BIN=/usr/libexec/monitorize/sunshine
export MONITORIZE_SUNSHINE_ASSETS_DIR=/usr/share/monitorize/sunshine/assets
exec /usr/bin/python3 -m monitorize "\$@"
WRAPPER
chmod 0755 %{buildroot}%{_bindir}/monitorize

install -Dpm 0644 packaging/fedora/monitorize.desktop \
    %{buildroot}%{_datadir}/applications/monitorize.desktop
install -Dpm 0644 packaging/fedora/monitorize-kde-virtual-output.desktop \
    %{buildroot}%{_datadir}/applications/monitorize-kde-virtual-output.desktop
install -Dpm 0644 linux/monitorize/assets/monitorize_desktop_logo.png \
    %{buildroot}%{_datadir}/icons/hicolor/512x512/apps/monitorize.png
%if 0%{?suse_version}
install -Dpm 0644 packaging/fedora/monitorize.xml \
    %{buildroot}%{_firewalld_dir}/services/monitorize.xml
%else
install -Dpm 0644 packaging/fedora/monitorize.xml \
    %{buildroot}%{_prefix}/lib/firewalld/services/monitorize.xml
%endif
install -Dpm 0644 packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy \
    %{buildroot}%{_datadir}/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy
install -Dpm 0644 packaging/fedora/70-monitorize-uinput.rules \
    %{buildroot}%{_udevrulesdir}/70-monitorize-uinput.rules
install -Dpm 0644 %{SOURCE2} \
    %{buildroot}%{_sysusersdir}/monitorize.conf
install -dpm 0755 %{buildroot}%{_modulesloaddir}
printf 'uinput\n' > %{buildroot}%{_modulesloaddir}/monitorize.conf
install -Dpm 0644 LICENSE \
    %{buildroot}%{_licensedir}/%{name}/Monitorize-LICENSE
install -Dpm 0644 external/sunshine/LICENSE \
    %{buildroot}%{_licensedir}/%{name}/Sunshine-LICENSE

%check
export PYTHONDONTWRITEBYTECODE=1
desktop-file-validate %{buildroot}%{_datadir}/applications/monitorize.desktop
desktop-file-validate %{buildroot}%{_datadir}/applications/monitorize-kde-virtual-output.desktop
bash -n %{buildroot}%{_bindir}/monitorize
test -x %{buildroot}%{_bindir}/monitorize-kde-virtual-output
test -x %{buildroot}%{_libexecdir}/monitorize/sunshine
test -x %{buildroot}%{_libexecdir}/monitorize/monitorize-system-setup
python3 -c 'from pathlib import Path; compile(Path("%{buildroot}%{_libexecdir}/monitorize/monitorize-system-setup").read_text(), "monitorize-system-setup", "exec")'
test -d %{buildroot}%{_datadir}/monitorize/sunshine/assets/web
test ! -e %{buildroot}%{_bindir}/sunshine
test ! -e %{buildroot}/usr/local
python3 packaging/common/check-elf-deps.py \
    %{buildroot}%{_libexecdir}/monitorize/sunshine \
    %{buildroot}%{_bindir}/monitorize-kde-virtual-output
%{buildroot}%{_libexecdir}/monitorize/sunshine --version
MONITORIZE_SUNSHINE_BIN=%{buildroot}%{_libexecdir}/monitorize/sunshine \
MONITORIZE_SUNSHINE_ASSETS_DIR=%{buildroot}%{_datadir}/monitorize/sunshine/assets \
PYTHONPATH=%{buildroot}%{python3_sitelib} \
python3 - <<'PYTHON'
from PyQt6.QtQuickWidgets import QQuickWidget
from monitorize.desktop import main_window
from monitorize.platform.sunshine_service import get_sunshine_assets_dir, get_sunshine_candidates

command = get_sunshine_candidates()[0]
assert command[0].endswith("/usr/libexec/monitorize/sunshine")
assert get_sunshine_assets_dir(command[0]).endswith("/usr/share/monitorize/sunshine/assets")
assert QQuickWidget is not None
assert main_window is not None
PYTHON

%pretrans -p /bin/sh
if [ -f /usr/libexec/monitorize/remote-login/package-guard.py ]; then
    /usr/bin/python3 -I /usr/libexec/monitorize/remote-login/package-guard.py --prepare upgrade || exit 1
fi

%preun
if [ "\$1" = 0 ] && [ -f /usr/libexec/monitorize/remote-login/package-guard.py ]; then
    /usr/bin/python3 -I /usr/libexec/monitorize/remote-login/package-guard.py --prepare remove || exit 1
fi

%pre
%if 0%{?suse_version}
%sysusers_create_package %{name} %{SOURCE2}
%else
%sysusers_create_compat %{SOURCE2}
%endif

%post
%udev_rules_update
/usr/sbin/modprobe uinput >/dev/null 2>&1 || :
%firewalld_reload

%postun
%udev_rules_update
%firewalld_reload

%posttrans
if [ -f /usr/libexec/monitorize/remote-login/package-guard.py ]; then
    /usr/bin/python3 -I /usr/libexec/monitorize/remote-login/package-guard.py --resume || exit 1
fi

%if 0%{?suse_version}
%files
%{python3_sitelib}/monitorize/
%dir %{_firewalld_dir}
%dir %{_firewalld_dir}/services
%{_firewalld_dir}/services/monitorize.xml
%else
%files -f %{pyproject_files}
%{_prefix}/lib/firewalld/services/monitorize.xml
%endif
%doc README.md
%dir %{_licensedir}/%{name}
%license %{_licensedir}/%{name}/Monitorize-LICENSE
%license %{_licensedir}/%{name}/Sunshine-LICENSE
%{_bindir}/monitorize
%{_bindir}/monitorize-kde-virtual-output
%dir %{_libexecdir}/monitorize
%caps(cap_sys_admin,cap_sys_nice+p) %{_libexecdir}/monitorize/sunshine
%{_libexecdir}/monitorize/monitorize-system-setup
%{_libexecdir}/monitorize/system_recovery.py
%{_libexecdir}/monitorize/setup_state.py
%{_libexecdir}/monitorize/input_access.py
%{_libexecdir}/monitorize/firewall_scope.py
%{_libexecdir}/monitorize/firewall_policy.py
%{_datadir}/monitorize/recovery/
%{_libexecdir}/monitorize/remote-login/
%{_prefix}/lib/monitorize-remote-login/
%{_unitdir}/monitorize-remote-login.service
%{_unitdir}/monitorize-remote-login-boot@.service
%{_unitdir}/monitorize-remote-login-desktop@.service
%{_unitdir}/monitorize-vkms-boot-display.service
%{_datadir}/monitorize/remote-login/
%{_datadir}/dbus-1/system.d/io.github.vinnavannewton.MonitorizeRemoteLogin1.conf
%dir %{_datadir}/monitorize
%dir %{_datadir}/monitorize/sunshine
%{_datadir}/monitorize/sunshine/assets/
%{_datadir}/applications/monitorize.desktop
%{_datadir}/applications/monitorize-kde-virtual-output.desktop
%{_datadir}/icons/hicolor/512x512/apps/monitorize.png
%{_datadir}/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy
%{_udevrulesdir}/70-monitorize-uinput.rules
%{_udevrulesdir}/99-monitorize-input-access.rules
%{_sysusersdir}/monitorize.conf
%{_modulesloaddir}/monitorize.conf

%changelog
SPEC_EOF
    sed -n '/^%changelog$/,$p' "${PROJECT_ROOT}/packaging/rpm/monitorize.spec" | tail -n +2 >> "${pkg_dir}/monitorize.spec"
fi

# 3. Unified Debian / Ubuntu source package (monitorize.dsc + debian.tar.xz)
#    Covers xUbuntu_24.04, xUbuntu_26.04, and Debian_13 with a single 3.0 (quilt)
#    multi-orig source package so OBS resolves one canonical .dsc cleanly.
if [[ "${SELECTED_TARGET}" == "all" || "${SELECTED_TARGET}" == "ubuntu-24.04" || "${SELECTED_TARGET}" == "ubuntu-26.04" || "${SELECTED_TARGET}" == "debian-trixie" ]]; then
    deb_stage="${pkg_dir}/deb-unified"
    mkdir -p "${deb_stage}/debian/source"
    cp -a "${PROJECT_ROOT}/packaging/deb/ubuntu-26.04/debian/." "${deb_stage}/debian/"
    cp "${SCRIPT_DIR}/sunshine-prebuilt-webui.patch" "${deb_stage}/debian/sunshine-prebuilt-webui.patch"
    # OBS uses a 3.0 (quilt) multi-orig source package; keep debian/source/format
    # and the top changelog entry aligned with non-native quilt versioning (<ver>-1)
    # so dpkg-source does not fall back to 3.0 (native) and OBS packages sort above
    # revisionless GitHub Release .debs (0.42-1 > 0.42).
    printf '3.0 (quilt)\n' > "${deb_stage}/debian/source/format"
    raw_deb_version="$(sed -n 's/^monitorize (\([^)]*\)).*/\1/p' "${deb_stage}/debian/changelog" | head -n 1)"
    if [[ "${raw_deb_version}" != *-* ]]; then
        deb_version="${raw_deb_version}-1"
        python3 - "${deb_stage}/debian/changelog" "${raw_deb_version}" "${deb_version}" <<'PYTHON'
import sys
from pathlib import Path
path, old_ver, new_ver = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
text = path.read_text(encoding="utf-8")
old_prefix = f"monitorize ({old_ver}) "
new_prefix = f"monitorize ({new_ver}) "
assert text.startswith(old_prefix), f"Unexpected changelog header: {text.splitlines()[0]}"
path.write_text(new_prefix + text[len(old_prefix):], encoding="utf-8")
PYTHON
    else
        deb_version="${raw_deb_version}"
    fi

    cat > "${deb_stage}/debian/control" <<'CONTROL_EOF'
Source: monitorize
Section: utils
Priority: optional
Maintainer: Monitorize contributors <noreply@example.com>
Build-Depends: debhelper-compat (= 13),
               dh-python,
               dpkg-dev,
               gcc (>= 4:14) | gcc-14,
               g++ (>= 4:14) | g++-14,
               cmake (>= 3.26),
               curl,
               desktop-file-utils,
               git,
               glslang-tools,
               libcap-dev,
               libcurl4-openssl-dev,
               libdrm-dev,
               libevdev-dev,
               libgbm-dev,
               libglib2.0-dev,
               libminiupnpc-dev,
               libnuma-dev,
               libopus-dev,
               libpipewire-0.3-dev,
               libpulse-dev,
               libssl-dev,
               libva-dev,
               libvdpau-dev,
               libvulkan-dev,
               libwayland-dev,
               libx11-dev,
               libxcb1-dev,
               libxcb-shm0-dev,
               libxcb-xfixes0-dev,
               libxcursor-dev,
               libxfixes-dev,
               libxi-dev,
               libxinerama-dev,
               libxrandr-dev,
               libxtst-dev,
               make,
               nlohmann-json3-dev,
               patch,
               pkg-config,
               python3-all,
               python3-cairo,
               python3-dbus,
               python3-dev,
               python3-gi,
               python3-jinja2,
               python3-pyqt6,
               python3-pyqt6.qtquick,
               qml6-module-qtquick,
               qml6-module-qtquick-controls,
               qml6-module-qtquick-layouts,
               qml6-module-qtqml-workerscript,
               qml6-module-qtquick-templates | qml6-module-qtquick (>= 6.8),
               qml6-module-qtquick-window | qml6-module-qtquick (>= 6.8),
               qt6-wayland,
               qt6-svg-plugins | libqt6svg6,
               pybuild-plugin-pyproject,
               python3-setuptools,
               python3-wheel,
               wayland-protocols
Standards-Version: 4.7.2
Rules-Requires-Root: no
Homepage: https://github.com/vinnavannewton/project-monitorize

Package: monitorize
Architecture: amd64
Depends: ${misc:Depends},
         ${python3:Depends},
         ${shlibs:Depends},
         acl,
         nftables,
         adduser,
         avahi-daemon,
         kmod,
         libcap2-bin,
         pkexec,
         python3-cairo,
         python3-dbus,
         python3-gi,
         python3-jinja2,
         python3-pyqt6,
         python3-pyqt6.qtquick,
         qml6-module-qtquick,
         qml6-module-qtquick-controls,
         qml6-module-qtquick-layouts,
         qml6-module-qtqml-workerscript,
         qml6-module-qtquick-templates | qml6-module-qtquick (>= 6.8),
         qml6-module-qtquick-window | qml6-module-qtquick (>= 6.8),
         qt6-wayland,
         qt6-svg-plugins | libqt6svg6,
         udev,
         vainfo,
         wlr-randr,
         x11-xserver-utils,
         openssl,
         xdg-desktop-portal
Recommends: firewalld
Suggests: monitorize-vkms (>= 0.3.0)
Description: Sunshine-backed virtual displays for Moonlight clients
 Monitorize creates compositor-native virtual displays on KDE Plasma, GNOME,
 and Hyprland and streams them to Moonlight clients through isolated, bundled
 Sunshine instances.
CONTROL_EOF

    cat > "${deb_stage}/debian/rules" <<RULES_EOF
#!/usr/bin/make -f
export DH_VERBOSE = 1
export PYBUILD_NAME = monitorize
export DEB_BUILD_MAINT_OPTIONS = hardening=+all
SUNSHINE_COMMIT = ${SUNSHINE_COMMIT}
MONITORIZE_BUILD_JOBS ?= \$(shell nproc)
SUNSHINE_CC := \$(if \$(wildcard /usr/bin/gcc-14),/usr/bin/gcc-14,/usr/bin/gcc)
SUNSHINE_CXX := \$(if \$(wildcard /usr/bin/g++-14),/usr/bin/g++-14,/usr/bin/g++)

%:
	dh \$@ --with python3 --buildsystem=pybuild

override_dh_auto_build:
	python3 packaging/common/check-client-display-protocol.py external/sunshine
	dh_auto_build
	test -f ffmpeg/lib/libavcodec.a
	test -f boost/CMakeLists.txt
	test -f webui/index.html
	patch --batch --forward -d external/sunshine -p1 < packaging/sunshine-strict-selection.patch
	patch --batch --forward -d external/sunshine -p1 < debian/sunshine-prebuilt-webui.patch
	python3 packaging/common/patch-boost-cmake.py boost external/sunshine
	CC=\$(SUNSHINE_CC) \\
	RPM_OPT_FLAGS="\$\$(dpkg-buildflags --get CFLAGS)" \\
	RPM_LD_FLAGS="\$\$(dpkg-buildflags --get LDFLAGS)" \\
		linux/native/kde_virtual_output/build.sh monitorize-kde-virtual-output
	export CC=\$(SUNSHINE_CC); \\
	export CXX=\$(SUNSHINE_CXX); \\
	export CFLAGS="\$\$(dpkg-buildflags --get CFLAGS)"; \\
	export CXXFLAGS="\$\$(dpkg-buildflags --get CXXFLAGS)"; \\
	export LDFLAGS="\$\$(dpkg-buildflags --get LDFLAGS)"; \\
	export BRANCH=monitorize; \\
	export BUILD_VERSION=0.0.0; \\
	export COMMIT=\$(SUNSHINE_COMMIT); \\
	cmake -B sunshine-build -S external/sunshine \\
		-DCMAKE_BUILD_TYPE=Release \\
		-DCMAKE_EXPORT_COMPILE_COMMANDS=ON \\
		-DCMAKE_INSTALL_PREFIX=/usr \\
		-DBUILD_DOCS=OFF \\
		-DBUILD_TESTS=OFF \\
		-DBOOST_USE_STATIC=ON \\
		-DBUILD_SHARED_LIBS=OFF \\
		-DCUDA_FAIL_ON_MISSING=OFF \\
		-DSUNSHINE_ENABLE_CUDA=OFF \\
		-DFETCHCONTENT_SOURCE_DIR_BOOST="\$\$PWD/boost" \\
		-DFETCHCONTENT_FULLY_DISCONNECTED=ON \\
		-DFFMPEG_PREPARED_BINARIES="\$\$PWD/ffmpeg" \\
		-DGLAD_SKIP_PIP_INSTALL=ON \\
		-DPython_EXECUTABLE=/usr/bin/python3 \\
		-DSUNSHINE_ASSETS_DIR=/usr/share/monitorize/sunshine/assets \\
		-DSUNSHINE_ENABLE_DRM=ON \\
		-DSUNSHINE_ENABLE_KWIN=ON \\
		-DSUNSHINE_ENABLE_PORTAL=ON \\
		-DSUNSHINE_ENABLE_TRAY=OFF \\
		-DSUNSHINE_ENABLE_VAAPI=ON \\
		-DSUNSHINE_ENABLE_VULKAN=ON \\
		-DSUNSHINE_ENABLE_WAYLAND=ON \\
		-DSUNSHINE_ENABLE_X11=ON \\
		-DSUNSHINE_EXECUTABLE_PATH=/usr/libexec/monitorize/sunshine \\
		-DSUNSHINE_PREBUILT_WEB_UI="\$\$PWD/webui"; \\
	cmake --build sunshine-build --parallel "\$(MONITORIZE_BUILD_JOBS)"

override_dh_auto_install:
	dh_auto_install
	install -Dpm 0755 monitorize-kde-virtual-output \\
		debian/monitorize/usr/bin/monitorize-kde-virtual-output
	install -Dpm 0755 packaging/deb/common/monitorize-wrapper \\
		debian/monitorize/usr/bin/monitorize
	install -Dpm 0755 sunshine-build/sunshine \\
		debian/monitorize/usr/libexec/monitorize/sunshine
	python3 packaging/remote-login/install-assets.py --destdir debian/monitorize
	install -Dpm 0755 packaging/common/monitorize-system-setup \\
		debian/monitorize/usr/libexec/monitorize/monitorize-system-setup
	install -dpm 0755 debian/monitorize/usr/share/monitorize/sunshine/assets
	cp -aL sunshine-build/assets/. \\
		debian/monitorize/usr/share/monitorize/sunshine/assets/
	install -Dpm 0644 packaging/fedora/monitorize.desktop \\
		debian/monitorize/usr/share/applications/monitorize.desktop
	install -Dpm 0644 packaging/fedora/monitorize-kde-virtual-output.desktop \\
		debian/monitorize/usr/share/applications/monitorize-kde-virtual-output.desktop
	install -Dpm 0644 linux/monitorize/assets/monitorize_desktop_logo.png \\
		debian/monitorize/usr/share/icons/hicolor/512x512/apps/monitorize.png
	install -Dpm 0644 packaging/fedora/monitorize.xml \\
		debian/monitorize/usr/lib/firewalld/services/monitorize.xml
	install -Dpm 0644 packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy \\
		debian/monitorize/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy
	install -Dpm 0644 packaging/deb/common/monitorize.ufw.profile \\
		debian/monitorize/etc/ufw/applications.d/monitorize
	install -Dpm 0644 packaging/fedora/70-monitorize-uinput.rules \\
		debian/monitorize/usr/lib/udev/rules.d/70-monitorize-uinput.rules
	install -dpm 0755 debian/monitorize/usr/lib/modules-load.d
	printf 'uinput\\n' > debian/monitorize/usr/lib/modules-load.d/monitorize.conf
	install -Dpm 0644 LICENSE \\
		debian/monitorize/usr/share/doc/monitorize/Monitorize-LICENSE
	install -Dpm 0644 external/sunshine/LICENSE \\
		debian/monitorize/usr/share/doc/monitorize/Sunshine-LICENSE

override_dh_python3:
	dh_python3
	for hook in debian/monitorize.postinst.debhelper \\
		debian/monitorize/usr/share/python3/runtime.d/monitorize.rtupdate; do \\
		if [ -f "\$\$hook" ]; then \\
			sed -i -E '/^[[:space:]]+(py3clean|py3compile|pypy3compile) /s@ /usr/lib/monitorize([[:space:]]|\$\$)@ /usr/lib/monitorize-remote-login\\1@' "\$\$hook"; \\
		fi; \\
	done

override_dh_auto_test:
	dh_auto_test
	desktop-file-validate packaging/fedora/monitorize.desktop
	desktop-file-validate packaging/fedora/monitorize-kde-virtual-output.desktop
	test -x monitorize-kde-virtual-output
	test -x sunshine-build/sunshine
	! grep -q 'src/platform/linux/cuda.cu' sunshine-build/compile_commands.json
	test -f packaging/common/monitorize-system-setup
	python3 -c 'from pathlib import Path; compile(Path("packaging/common/monitorize-system-setup").read_text(), "monitorize-system-setup", "exec")'
	test -d sunshine-build/assets/web
	test ! -e sunshine-build/usr/local
	python3 packaging/common/check-elf-deps.py sunshine-build/sunshine monitorize-kde-virtual-output
	./sunshine-build/sunshine --version
	MONITORIZE_SUNSHINE_BIN="\$\$PWD/sunshine-build/sunshine" \\
	MONITORIZE_SUNSHINE_ASSETS_DIR="\$\$PWD/sunshine-build/assets" \\
	PYTHONPATH=linux python3 -c 'from PyQt6.QtQuickWidgets import QQuickWidget; from monitorize.desktop import main_window; from monitorize.platform.sunshine_service import get_sunshine_assets_dir, get_sunshine_candidates; command = get_sunshine_candidates()[0]; assert command[0].endswith("/sunshine-build/sunshine"); assert get_sunshine_assets_dir(command[0]).endswith("/sunshine-build/assets"); assert QQuickWidget is not None; assert main_window is not None'
RULES_EOF
    chmod 0755 "${deb_stage}/debian/rules"

    debian_tar="${pkg_dir}/monitorize_${deb_version}.debian.tar.xz"
    tar --sort=name --owner=0 --group=0 --numeric-owner -C "${deb_stage}" -cJf "${debian_tar}" debian
    debian_sha256="$(sha256sum "${debian_tar}" | awk '{print $1}')"
    debian_sha1="$(sha1sum "${debian_tar}" | awk '{print $1}')"
    debian_md5="$(md5sum "${debian_tar}" | awk '{print $1}')"
    debian_size="$(stat -c %s "${debian_tar}")"

    build_deps="$(python3 - "${deb_stage}/debian/control" <<'PYTHON'
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r"^Build-Depends:(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
deps = [d.strip() for d in m.group(1).replace("\n", " ").split(",") if d.strip()]
print(", ".join(deps))
PYTHON
)"

    cat > "${pkg_dir}/monitorize.dsc" <<DSC_EOF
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
Checksums-Sha1:
 ${orig_sha1} ${orig_size} monitorize_${VERSION}.orig.tar.gz
 ${ffmpeg_sha1} ${ffmpeg_size} monitorize_${VERSION}.orig-ffmpeg.tar.gz
 ${boost_sha1} ${boost_size} monitorize_${VERSION}.orig-boost.tar.xz
 ${webui_sha1} ${webui_size} monitorize_${VERSION}.orig-webui.tar.gz
 ${debian_sha1} ${debian_size} $(basename "${debian_tar}")
Checksums-Sha256:
 ${orig_sha256} ${orig_size} monitorize_${VERSION}.orig.tar.gz
 ${ffmpeg_sha256} ${ffmpeg_size} monitorize_${VERSION}.orig-ffmpeg.tar.gz
 ${boost_sha256} ${boost_size} monitorize_${VERSION}.orig-boost.tar.xz
 ${webui_sha256} ${webui_size} monitorize_${VERSION}.orig-webui.tar.gz
 ${debian_sha256} ${debian_size} $(basename "${debian_tar}")
Files:
 ${orig_md5} ${orig_size} monitorize_${VERSION}.orig.tar.gz
 ${ffmpeg_md5} ${ffmpeg_size} monitorize_${VERSION}.orig-ffmpeg.tar.gz
 ${boost_md5} ${boost_size} monitorize_${VERSION}.orig-boost.tar.xz
 ${webui_md5} ${webui_size} monitorize_${VERSION}.orig-webui.tar.gz
 ${debian_md5} ${debian_size} $(basename "${debian_tar}")
DSC_EOF
    rm -rf "${deb_stage}"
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
    "obs_prebuilt_web_ui": True,
}, indent=2) + "\n", encoding="utf-8")
PYTHON

echo "Prepared OBS package sources in: ${pkg_dir}"

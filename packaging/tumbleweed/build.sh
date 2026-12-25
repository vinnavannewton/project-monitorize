#!/usr/bin/env bash

set -euo pipefail

readonly IMAGE="registry.opensuse.org/opensuse/tumbleweed:latest"
readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
readonly SPEC_FILE="${SCRIPT_DIR}/monitorize.spec"
readonly SYSUSERS_FILE="${PROJECT_ROOT}/packaging/fedora/monitorize.sysusers"
output_root="${PROJECT_ROOT}/dist/rpm/tumbleweed"

rebuild=false
enable_cuda=1
while (( $# )); do
    case "$1" in
        --rebuild-offline) rebuild=true ;;
        --no-cuda) enable_cuda=0 ;;
        --help) echo "Usage: $0 [--no-cuda] [--rebuild-offline]"; exit 0 ;;
        *) echo "Usage: $0 [--no-cuda] [--rebuild-offline]" >&2; exit 2 ;;
    esac
    shift
done
if (( ! enable_cuda )); then output_root="${output_root}/no-cuda"; fi
source_commit="$(git -C "${PROJECT_ROOT}" rev-parse HEAD)"
source_revision="${source_commit}"
development_source=false
test_source_cache_root=""
if [[ -n "${MONITORIZE_TEST_SOURCE_TREE:-}" ]]; then
    source_revision="$(python3 "${PROJECT_ROOT}/scripts/native-test-source.py" --repository "${PROJECT_ROOT}" validate "${MONITORIZE_TEST_SOURCE_TREE}")"
    development_source=true
    test_source_cache_root="${output_root}"
    output_root="${output_root}/test-tree-${source_revision:0:12}"
fi
readonly OUTPUT_ROOT="${output_root}"
normal_command="./packaging/tumbleweed/build.sh"
if (( ! enable_cuda )); then normal_command+=' --no-cuda'; fi

die() {
    echo "Error: $*" >&2
    exit 1
}

require_command() {
    command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"
}

spec_global() {
    local name="$1"
    awk -v name="${name}" '$1 == "%global" && $2 == name { print $3; exit }' "${SPEC_FILE}"
}

for command in git podman tar gzip awk sed sha256sum tee; do
    require_command "${command}"
done

[[ "$(uname -m)" == "x86_64" ]] || die "The Tumbleweed RPM builder currently supports x86_64 hosts only."

cd "${PROJECT_ROOT}"

mapfile -t submodule_status < <(git submodule status --recursive)
(( ${#submodule_status[@]} > 0 )) || die "No initialized submodules were found. Run: git submodule update --init --recursive"

submodule_paths=()
for line in "${submodule_status[@]}"; do
    marker="${line:0:1}"
    [[ "${marker}" == " " ]] || die "Submodule is uninitialized, conflicted, or not at its pinned commit: ${line}"
    read -r _sha path _description <<< "${line:1}"
    [[ -n "${path}" ]] || die "Could not parse submodule status: ${line}"
    [[ -z "$(git -C "${path}" status --porcelain)" ]] || die "Submodule has uncommitted or untracked content: ${path}"
    submodule_paths+=("${path}")
done

if [[ "${development_source}" == false ]]; then
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || die "Tracked changes must be committed or stashed before building."
fi

version="$(sed -n 's/^version = "\([^"]*\)"/\1/p' pyproject.toml | head -n 1)"
spec_version="$(awk '$1 == "Version:" { print $2; exit }' "${SPEC_FILE}")"
[[ -n "${version}" && "${version}" == "${spec_version}" ]] || \
    die "pyproject.toml version (${version:-missing}) does not match the RPM spec (${spec_version:-missing})."

sunshine_commit="$(spec_global sunshine_commit)"
actual_sunshine_commit="$(git -C external/sunshine rev-parse HEAD)"
[[ "${sunshine_commit}" == "${actual_sunshine_commit}" ]] || \
    die "The RPM spec Sunshine commit does not match the pinned submodule commit."

ffmpeg_tag="$(spec_global sunshine_ffmpeg_tag)"
actual_ffmpeg_tag="$(git -C external/sunshine/third-party/build-deps describe --tags --exact-match 2>/dev/null || true)"
[[ "${ffmpeg_tag}" == "${actual_ffmpeg_tag}" ]] || \
    die "The RPM spec FFmpeg tag (${ffmpeg_tag}) does not match build-deps (${actual_ffmpeg_tag:-untagged})."

cuda_version="$(spec_global cuda_version)"
cuda_build="$(spec_global cuda_build)"
[[ -n "${cuda_version}" && -n "${cuda_build}" ]] || die "Missing CUDA version or build in the RPM spec."
cuda_archive_name="cuda_${cuda_version}_${cuda_build}_linux.run"
buildreq_hash="$( { printf 'cuda=%s\n' "${enable_cuda}"; sed -n '/^BuildRequires:/p' "${SPEC_FILE}"; } | sha256sum | awk '{print substr($1, 1, 16)}')"
deps_image="localhost/monitorize-builddeps:tumbleweed-${buildreq_hash}"
if [[ "${rebuild}" == true ]]; then
    podman image exists "${deps_image}" || die "No prepared build image (${deps_image}). Run ${normal_command} once first."
fi

cpu_count="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)"
[[ "${cpu_count}" =~ ^[1-9][0-9]*$ ]] || cpu_count=1
default_jobs="${cpu_count}"
build_jobs="${MONITORIZE_BUILD_JOBS:-${default_jobs}}"
[[ "${build_jobs}" =~ ^[1-9][0-9]*$ ]] || die "MONITORIZE_BUILD_JOBS must be a positive integer."

if [[ -n "${test_source_cache_root}" && -d "${test_source_cache_root}/cache" ]]; then
    mkdir -p "${OUTPUT_ROOT}"
    if [[ ! -e "${OUTPUT_ROOT}/cache" && ! -L "${OUTPUT_ROOT}/cache" ]]; then
        ln -s "${test_source_cache_root}/cache" "${OUTPUT_ROOT}/cache"
    fi
fi

mkdir -p "${OUTPUT_ROOT}"
tmp_root="$(mktemp -d "${OUTPUT_ROOT}/.build.XXXXXX")"
cleanup() {
    local status=$?
    if [[ -n "${deps_container:-}" ]]; then
        podman rm -f "${deps_container}" >/dev/null 2>&1 || true
    fi
    if (( status != 0 )) && [[ -f "${build_log:-}" ]]; then
        cp "${build_log}" "${OUTPUT_ROOT}/failed-build.log" || true
    fi
    chmod -R u+rwX "${tmp_root}" 2>/dev/null || true
    rm -rf "${tmp_root}"
}
trap cleanup EXIT

source_name="monitorize-${version}"
stage_root="${tmp_root}/stage/${source_name}"
topdir="${tmp_root}/rpmbuild"
mkdir -p "${stage_root}" "${topdir}"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}

git archive --format=tar "${source_revision}" | tar -xf - -C "${stage_root}"
for path in "${submodule_paths[@]}"; do
    mkdir -p "${stage_root}/${path}"
    git -C "${path}" archive --format=tar HEAD | tar -xf - -C "${stage_root}/${path}"
done

source_date_epoch="$(git show -s --format=%ct "${source_commit}")"
source_archive="${topdir}/SOURCES/${source_name}.tar.gz"
tar --sort=name --mtime="@${source_date_epoch}" --owner=0 --group=0 --numeric-owner \
    -C "${tmp_root}/stage" -cf - "${source_name}" | gzip -n -1 > "${source_archive}"

cp "${stage_root}/packaging/tumbleweed/monitorize.spec" "${topdir}/SPECS/monitorize.spec"
cp "${stage_root}/packaging/tumbleweed/monitorize-rpmlintrc" "${topdir}/SOURCES/"
cp "${stage_root}/packaging/fedora/monitorize.sysusers" "${topdir}/SOURCES/monitorize.sysusers"

artifact_stage="${tmp_root}/artifacts"
mkdir -p "${artifact_stage}/x86_64" "${artifact_stage}/source" \
    "${OUTPUT_ROOT}/cache/zypp-packages" "${OUTPUT_ROOT}/cache/sources" \
    "${OUTPUT_ROOT}/cache/npm"
build_log="${artifact_stage}/build.log"
if [[ "${rebuild}" == false ]]; then
    deps_container="monitorize-tumbleweed-builddeps-$$"
    podman run --name "${deps_container}" \
        --arch amd64 \
        --security-opt label=disable \
        --env "MONITORIZE_ENABLE_CUDA=${enable_cuda}" \
        --volume "${OUTPUT_ROOT}/cache/zypp-packages:/var/cache/zypp/packages" \
        --volume "${topdir}:/work" \
        "${IMAGE}" \
        bash -euxo pipefail -c '
            zypper --non-interactive --gpg-auto-import-keys refresh
            zypper --non-interactive modifyrepo --keep-packages --all
            zypper --non-interactive install --no-recommends curl rpm-build rpmlint python-rpm-macros systemd-rpm-macros
            variant_args=()
            if [[ "${MONITORIZE_ENABLE_CUDA}" == 0 ]]; then variant_args=(--without cuda); fi
            mapfile -t requirements < <(rpmspec "${variant_args[@]}" --define "_topdir /work" -q --buildrequires /work/SPECS/monitorize.spec | sort -u)
            zypper --non-interactive install --no-recommends "${requirements[@]}"
        ' 2>&1 | tee "${build_log}"
    podman commit "${deps_container}" "${deps_image}" >/dev/null
    podman rm "${deps_container}" >/dev/null
    deps_container=""
fi
echo "Building Monitorize ${version} for openSUSE Tumbleweed x86_64 with ${build_jobs} job(s)…"
run_options=(--rm --pull=never --arch amd64 --security-opt label=disable)
if [[ "${rebuild}" == true ]]; then
    run_options+=(--network=none --env MONITORIZE_OFFLINE=1 --env npm_config_offline=true)
fi
podman run "${run_options[@]}" \
    --env "MONITORIZE_RELEASE_COMPRESSION=${MONITORIZE_RELEASE_COMPRESSION:-0}" \
    --env "MONITORIZE_RPM_JOBS=${build_jobs}" \
    --env "MONITORIZE_ENABLE_CUDA=${enable_cuda}" \
    --env "MONITORIZE_CUDA_ARCHIVE=/cuda-cache/${cuda_archive_name}" \
    --env npm_config_cache=/npm-cache \
    --volume "${artifact_stage}:/artifacts" \
    --volume "${OUTPUT_ROOT}/cache:/cuda-cache" \
    --volume "${OUTPUT_ROOT}/cache/zypp-packages:/var/cache/zypp/packages" \
    --volume "${OUTPUT_ROOT}/cache/sources:/source-cache" \
    --volume "${OUTPUT_ROOT}/cache/npm:/npm-cache" \
    --volume "${topdir}:/work" \
    "${deps_image}" \
    bash -euxo pipefail -c '
        cache_source() {
            local url="$1" sha="$2" archive
            archive="/source-cache/$(basename "${url}")"
            if ! echo "${sha}  ${archive}" | sha256sum --check --strict --status; then
                [[ "${MONITORIZE_OFFLINE:-0}" != 1 ]] || { echo "Missing cached source: ${archive}. Run a normal build first." >&2; exit 1; }
                curl --fail --location --retry 3 --output "${archive}.part" "${url}"
                echo "${sha}  ${archive}.part" | sha256sum --check --strict
                mv "${archive}.part" "${archive}"
            fi
            cp "${archive}" /work/SOURCES/
        }
        variant_args=()
        if [[ "${MONITORIZE_ENABLE_CUDA}" == 0 ]]; then variant_args=(--without cuda); fi
        ffmpeg_url="$(rpmspec "${variant_args[@]}" --define "_topdir /work" -P /work/SPECS/monitorize.spec | awk '\''$1 == "Source1:" && !found { print $2; found = 1 } END { if (!found) exit 1 }'\'')"
        ffmpeg_sha="$(awk '\''$1 == "%global" && $2 == "sunshine_ffmpeg_sha256" { print $3; exit }'\'' /work/SPECS/monitorize.spec)"
        cache_source "${ffmpeg_url}" "${ffmpeg_sha}"
        boost_url="$(rpmspec "${variant_args[@]}" --define "_topdir /work" -P /work/SPECS/monitorize.spec | awk '\''$1 == "Source5:" && !found { print $2; found = 1 } END { if (!found) exit 1 }'\'')"
        boost_sha="$(awk '\''$1 == "%global" && $2 == "boost_sha256" { print $3; exit }'\'' /work/SPECS/monitorize.spec)"
        cache_source "${boost_url}" "${boost_sha}"
        if [[ "${MONITORIZE_ENABLE_CUDA}" == 1 ]]; then
            libxml_url="$(rpmspec --define "_topdir /work" -P /work/SPECS/monitorize.spec | awk '\''$1 == "Source3:" && !found { print $2; found = 1 } END { if (!found) exit 1 }'\'')"
            libxml_sha="$(awk '\''$1 == "%global" && $2 == "cuda_libxml2_sha256" { print $3; exit }'\'' /work/SPECS/monitorize.spec)"
            cache_source "${libxml_url}" "${libxml_sha}"
        fi

        export HOME=/tmp/monitorize-rpmbuild-home
        mkdir -p "${HOME}"
        compression_args=()
        if [[ "${MONITORIZE_RELEASE_COMPRESSION:-0}" == 1 ]]; then
            compression_args=(--define "_binary_payload w22T1.zstdio")
        fi
        rpmbuild -ba \
            "${compression_args[@]}" \
            "${variant_args[@]}" \
            --define "_topdir /work" \
            --define "_smp_build_ncpus ${MONITORIZE_RPM_JOBS}" \
            /work/SPECS/monitorize.spec
        rpmlint --permissive --rpmlintrc /work/SOURCES/monitorize-rpmlintrc \
            /work/SRPMS/*.src.rpm /work/RPMS/x86_64/*.rpm
        cp /work/RPMS/x86_64/*.rpm /artifacts/x86_64/
        cp /work/SRPMS/*.src.rpm /artifacts/source/
    ' 2>&1 | tee -a "${build_log}"

mapfile -t main_rpms < <(find "${artifact_stage}/x86_64" -maxdepth 1 -type f \
    -name "monitorize-${version}-*.x86_64.rpm" ! -name '*-debuginfo-*' ! -name '*-debugsource-*' | sort)
(( ${#main_rpms[@]} == 1 )) || die "Expected exactly one primary Monitorize RPM, found ${#main_rpms[@]}."
main_rpm="${main_rpms[0]}"

if [[ "${rebuild}" == false ]]; then
echo "Smoke-testing $(basename "${main_rpm}") in a fresh openSUSE Tumbleweed container…"
podman run --rm \
    --arch amd64 \
    --security-opt label=disable \
    --volume "${main_rpm}:/tmp/monitorize.rpm:ro" \
    --volume "${OUTPUT_ROOT}/cache/zypp-packages:/var/cache/zypp/packages" \
    "${IMAGE}" \
    bash -euxo pipefail -c '
        zypper --non-interactive --gpg-auto-import-keys refresh
        zypper --non-interactive modifyrepo --keep-packages --all
        zypper --non-interactive install --allow-unsigned-rpm --no-recommends /tmp/monitorize.rpm binutils desktop-file-utils
        test ! -e /root/.config/monitorize
        rpm -V monitorize
        rpm -q --filecaps monitorize | grep -q "cap_sys_admin"
        ! rpm -qR monitorize | grep -qi "libboost_"
        ! readelf -d /usr/libexec/monitorize/sunshine | grep -q "libboost_"
        ! ldd /usr/libexec/monitorize/sunshine | grep -qE "not found|libboost_"
        getent group monitorize-input
        test -x /usr/bin/monitorize
        test -x /usr/bin/monitorize-kde-virtual-output
        test -x /usr/libexec/monitorize/sunshine
        test -x /usr/libexec/monitorize/monitorize-system-setup
        test -d /usr/share/monitorize/sunshine/assets/web
        test -f /usr/lib/firewalld/services/monitorize.xml
        test -f /usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy
        test -f /usr/lib/udev/rules.d/70-monitorize-uinput.rules
        test -f /usr/lib/sysusers.d/monitorize.conf
        test -f /usr/lib/modules-load.d/monitorize.conf
        test ! -e /usr/bin/sunshine
        test ! -e /usr/local/bin/sunshine
        desktop-file-validate /usr/share/applications/monitorize.desktop
        desktop-file-validate /usr/share/applications/monitorize-kde-virtual-output.desktop
        /usr/libexec/monitorize/sunshine --version
        MONITORIZE_SUNSHINE_BIN=/usr/libexec/monitorize/sunshine \
        MONITORIZE_SUNSHINE_ASSETS_DIR=/usr/share/monitorize/sunshine/assets \
        python3 - <<'\''PYTHON'\''
from PyQt6.QtQuickWidgets import QQuickWidget
from monitorize.desktop import main_window
from monitorize.platform.sunshine_service import get_sunshine_assets_dir, get_sunshine_candidates

command = get_sunshine_candidates()[0]
assert command[0] == "/usr/libexec/monitorize/sunshine"
assert get_sunshine_assets_dir(command[0]) == "/usr/share/monitorize/sunshine/assets"
assert QQuickWidget is not None
assert main_window is not None
PYTHON
        QT_QPA_PLATFORM=offscreen python3 - <<'\''PYTHON'\''
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from monitorize.platform.utils import QML_DIR

app = QGuiApplication([])
engine = QQmlEngine()
component = QQmlComponent(engine, QUrl.fromLocalFile(f"{QML_DIR}/main.qml"))
assert not component.isError(), "\n".join(error.toString() for error in component.errors())
PYTHON
        zypper --non-interactive remove monitorize
        test ! -e /usr/bin/monitorize
        test ! -e /usr/bin/monitorize-kde-virtual-output
        test ! -e /usr/libexec/monitorize/sunshine
        test ! -e /usr/libexec/monitorize/monitorize-system-setup
        test ! -e /usr/share/monitorize
        test ! -e /usr/share/applications/monitorize.desktop
    ' 2>&1 | tee -a "${build_log}"
fi

mkdir -p "${OUTPUT_ROOT}/x86_64" "${OUTPUT_ROOT}/source"
asset_name="$(python3 "${PROJECT_ROOT}/scripts/package-assets.py" name "tumbleweed" "${version}")"
for package in "${artifact_stage}/x86_64/"*.rpm; do
    destination="$(basename "${package}")"
    if [[ "${package}" == "${main_rpm}" ]]; then destination="${asset_name}"; fi
    cp "${package}" "${OUTPUT_ROOT}/x86_64/${destination}"
done
cp "${artifact_stage}/source/"*.rpm "${OUTPUT_ROOT}/source/"
cp "${build_log}" "${OUTPUT_ROOT}/"
printf 'source_commit=%s\nsource_tree=%s\ndevelopment_source=%s\ncuda_enabled=%s\n' "${source_commit}" "$(git rev-parse "${source_revision}^{tree}")" "${development_source}" "${enable_cuda}" \
    > "${OUTPUT_ROOT}/build-manifest.txt"
echo "openSUSE Tumbleweed RPM build and smoke test completed."
echo "Primary RPM: ${OUTPUT_ROOT}/x86_64/${asset_name}"
echo "Source RPM: ${OUTPUT_ROOT}/source/"

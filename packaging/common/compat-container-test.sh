#!/usr/bin/env bash
# Runs inside a clean distribution container to validate a previously published
# Monitorize native package against a fully updated distribution.
#
# Expected mounts:
#   /tmp/monitorize-pkg          — downloaded published package file
#   /compat/check-elf-deps.py    — generic ELF/ABI inspection script
#   /compat-out                  — writable directory for JSON report & logs
#
# Expected env:
#   COMPAT_TARGET                — target name (arch, cachyos, fedora-45, ...)
#   COMPAT_PM                    — package manager (pacman, dnf, zypper, apt)
#   COMPAT_ASSET                 — downloaded asset filename
#   COMPAT_RELEASE_TAG           — GitHub release tag tested

set -uo pipefail

TARGET="${COMPAT_TARGET:?}"
PM="${COMPAT_PM:?}"
ASSET="${COMPAT_ASSET:?}"
PKG_PATH="${COMPAT_PKG_PATH:-/tmp/monitorize-pkg}"
RELEASE_TAG="${COMPAT_RELEASE_TAG:?}"
OUT_DIR="/compat-out"
mkdir -p "${OUT_DIR}"

STATUS="passed"
FAILURE_KIND="none"
FAILED_STEP=""
DIAGNOSTIC=""

record_failure() {
    local kind="$1" step="$2" msg="$3"
    if [[ "${STATUS}" == "passed" ]]; then
        STATUS="failed"
        FAILURE_KIND="${kind}"
        FAILED_STEP="${step}"
        DIAGNOSTIC="${msg}"
    fi
    echo "::error::[${TARGET}] (${kind}) ${step}: ${msg}" >&2
}

write_report() {
    if command -v python3 >/dev/null 2>&1; then
        python3 - "${OUT_DIR}/result.json" \
            "${TARGET}" "${PM}" "${ASSET}" "${RELEASE_TAG}" \
            "${STATUS}" "${FAILURE_KIND}" "${FAILED_STEP}" "${DIAGNOSTIC}" \
            "${OUT_DIR}/elf-report.json" <<'PYTHON'
import json
import sys
from pathlib import Path

out_path, target, pm, asset, tag, status, kind, step, diag, elf_path = sys.argv[1:11]
elf_data = None
if Path(elf_path).is_file():
    try:
        elf_data = json.loads(Path(elf_path).read_text(encoding="utf-8"))
    except Exception:
        elf_data = None

payload = {
    "target": target,
    "package_manager": pm,
    "asset": asset,
    "release_tag": tag,
    "status": status,
    "failure_kind": kind,
    "failed_step": step,
    "diagnostic": diag,
    "elf_report": elf_data,
}
Path(out_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYTHON
    else
        cat > "${OUT_DIR}/result.json" <<JSON
{
  "target": "${TARGET}",
  "package_manager": "${PM}",
  "asset": "${ASSET}",
  "release_tag": "${RELEASE_TAG}",
  "status": "${STATUS}",
  "failure_kind": "${FAILURE_KIND}",
  "failed_step": "${FAILED_STEP}",
  "diagnostic": "${DIAGNOSTIC//\"/\\\"}"
}
JSON
    fi
}

trap write_report EXIT

echo "=== [${TARGET}] Step 1/2: Full distribution update (${PM}) ==="
case "${PM}" in
    pacman)
        sed -i '/^[[:space:]]*NoExtract[[:space:]]*=.*usr\/share\/doc\/\*/d' /etc/pacman.conf || true
        # Unprivileged containers cannot create nested network namespaces for
        # pacman 7.1's Landlock/network sandbox (needed on CachyOS images).
        if ! grep -Eq '^[[:space:]]*DisableSandbox([[:space:]]|$)' /etc/pacman.conf; then
            sed -i '/^\[options\]/a DisableSandbox' /etc/pacman.conf || true
        fi
        if ! pacman -Syu --noconfirm --needed binutils desktop-file-utils libcap python; then
            record_failure "infrastructure_failure" "system-update" "pacman -Syu failed (mirror or keyring issue)"
            exit 1
        fi
        ;;
    dnf)
        if ! dnf -y upgrade && ! dnf -y --setopt=install_weak_deps=False install binutils desktop-file-utils python3; then
            record_failure "infrastructure_failure" "system-update" "dnf upgrade failed"
            exit 1
        fi
        dnf -y --setopt=install_weak_deps=False install binutils desktop-file-utils python3 || {
            record_failure "infrastructure_failure" "system-update" "dnf install base tools failed"
            exit 1
        }
        ;;
    zypper)
        zypper_ok=0
        for attempt in 1 2 3; do
            if zypper --non-interactive --gpg-auto-import-keys refresh --force && \
               zypper --non-interactive dup --no-recommends; then
                zypper_ok=1
                break
            fi
            echo "zypper refresh/dup attempt ${attempt} failed; retrying..." >&2
            sleep 5
        done
        if [[ "${zypper_ok}" != 1 ]]; then
            record_failure "infrastructure_failure" "system-update" "zypper refresh/dup failed after retries"
            exit 1
        fi
        zypper --non-interactive install --no-recommends binutils desktop-file-utils python3 || {
            record_failure "infrastructure_failure" "system-update" "zypper install base tools failed"
            exit 1
        }
        ;;
    apt)
        export DEBIAN_FRONTEND=noninteractive
        if ! apt-get update || ! apt-get dist-upgrade -y; then
            record_failure "infrastructure_failure" "system-update" "apt-get update/dist-upgrade failed"
            exit 1
        fi
        apt-get install -y --no-install-recommends binutils desktop-file-utils libcap2-bin python3 || {
            record_failure "infrastructure_failure" "system-update" "apt-get install base tools failed"
            exit 1
        }
        ;;
    *)
        record_failure "infrastructure_failure" "system-update" "Unsupported package manager: ${PM}"
        exit 1
        ;;
esac

echo "=== [${TARGET}] Step 3/4: Install published package (${ASSET}) ==="
case "${PM}" in
    pacman)
        if ! pacman -U --noconfirm "${PKG_PATH}" 2>&1 | tee "${OUT_DIR}/install.log"; then
            record_failure "dependency_abi_failure" "package-install" "pacman -U failed (likely dependency or version constraint mismatch)"
            exit 1
        fi
        ;;
    dnf)
        if ! dnf -y --setopt=install_weak_deps=False install "${PKG_PATH}" 2>&1 | tee "${OUT_DIR}/install.log"; then
            record_failure "dependency_abi_failure" "package-install" "dnf install failed (likely SONAME or dependency mismatch)"
            exit 1
        fi
        ;;
    zypper)
        if ! zypper --non-interactive install --allow-unsigned-rpm --no-recommends "${PKG_PATH}" 2>&1 | tee "${OUT_DIR}/install.log"; then
            record_failure "dependency_abi_failure" "package-install" "zypper install failed (likely SONAME or dependency mismatch)"
            exit 1
        fi
        ;;
    apt)
        if ! apt-get install -y --no-install-recommends "${PKG_PATH}" 2>&1 | tee "${OUT_DIR}/install.log"; then
            record_failure "dependency_abi_failure" "package-install" "apt-get install failed (likely shared library or Python dependency mismatch)"
            exit 1
        fi
        ;;
esac

echo "=== [${TARGET}] Step 5/11: Shared library & ABI compatibility check ==="
PM_META="${PM}"
[[ "${PM}" == "dnf" || "${PM}" == "zypper" ]] && PM_META="rpm"
[[ "${PM}" == "apt" ]] && PM_META="dpkg"

# Allow shared Boost only as a warning/diagnostic if testing a pre-static-Boost
# published release, while ALWAYS failing on any missing shared library (not found)
# or unsafe RPATH.
if ! python3 /compat/check-elf-deps.py \
    --allow-boost-shared \
    --package-manager "${PM_META}" \
    --json \
    /usr/libexec/monitorize/sunshine \
    /usr/bin/monitorize-kde-virtual-output > "${OUT_DIR}/elf-report.json"; then
    diag="$(python3 -c 'import json; d=json.load(open("/compat-out/elf-report.json")); print("; ".join(d.get("errors", [])))' 2>/dev/null || echo 'ELF/ABI check failed')"
    record_failure "dependency_abi_failure" "elf-abi-check" "${diag}"
    exit 1
fi

echo "=== [${TARGET}] Step 10: Package verification & file capabilities ==="
case "${PM}" in
    pacman)
        pacman -Qkk monitorize || record_failure "dependency_abi_failure" "pkg-verify" "pacman -Qkk reported altered/missing files"
        getcap /usr/libexec/monitorize/sunshine | grep -q 'cap_sys_admin' || \
            record_failure "dependency_abi_failure" "file-capabilities" "Missing cap_sys_admin on Sunshine binary"
        ;;
    dnf|zypper)
        rpm -V monitorize || record_failure "dependency_abi_failure" "pkg-verify" "rpm -V reported verification errors"
        rpm -q --filecaps monitorize | grep -q 'cap_sys_admin' || \
            record_failure "dependency_abi_failure" "file-capabilities" "Missing cap_sys_admin filecap in RPM metadata"
        ;;
    apt)
        dpkg -V monitorize || record_failure "dependency_abi_failure" "pkg-verify" "dpkg -V reported verification errors"
        getcap /usr/libexec/monitorize/sunshine | grep -q 'cap_sys_admin' || \
            record_failure "dependency_abi_failure" "file-capabilities" "Missing cap_sys_admin on Sunshine binary"
        ;;
esac
getent group monitorize-input >/dev/null || record_failure "dependency_abi_failure" "sysusers" "monitorize-input group was not created"

echo "=== [${TARGET}] Step 6: Embedded Sunshine startup check ==="
# Rootless containers may not include CAP_SYS_ADMIN in bounding set; clear only
# in this disposable container after verifying capabilities above.
setcap -r /usr/libexec/monitorize/sunshine 2>/dev/null || true
if ! /usr/libexec/monitorize/sunshine --version 2>&1 | tee "${OUT_DIR}/sunshine-version.log"; then
    rc=$?
    msg="$(tail -n 5 "${OUT_DIR}/sunshine-version.log" | tr '\n' ' ')"
    record_failure "dependency_abi_failure" "sunshine-startup" "sunshine --version exited ${rc}: ${msg}"
    exit 1
fi

echo "=== [${TARGET}] Step 7/8: Python imports & offscreen Qt/QML loading ==="
if ! MONITORIZE_SUNSHINE_BIN=/usr/libexec/monitorize/sunshine \
     MONITORIZE_SUNSHINE_ASSETS_DIR=/usr/share/monitorize/sunshine/assets \
     QT_QPA_PLATFORM=offscreen \
     QT_QUICK_BACKEND=software \
     python3 - <<'PYTHON' 2>&1 | tee "${OUT_DIR}/python-qml.log"; then
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuickWidgets import QQuickWidget
import dbus
import gi
import jinja2
from monitorize.desktop import main_window
from monitorize.platform.sunshine_service import get_sunshine_assets_dir, get_sunshine_candidates
from monitorize.platform.utils import QML_DIR

command = get_sunshine_candidates()[0]
assert command[0] == "/usr/libexec/monitorize/sunshine", command
assert get_sunshine_assets_dir(command[0]) == "/usr/share/monitorize/sunshine/assets"
assert QQuickWidget is not None and main_window is not None
app = QGuiApplication([])
engine = QQmlEngine()
component = QQmlComponent(engine, QUrl.fromLocalFile(f"{QML_DIR}/main.qml"))
assert not component.isError(), "\n".join(error.toString() for error in component.errors())
print("Python + PyQt6 + QML startup OK")
PYTHON
    msg="$(tail -n 5 "${OUT_DIR}/python-qml.log" | tr '\n' ' ')"
    record_failure "dependency_abi_failure" "python-qml-smoke" "Python/Qt/QML check failed: ${msg}"
    exit 1
fi

echo "=== [${TARGET}] Step 9: Native helper & asset smoke checks ==="
for required_exec in \
    /usr/bin/monitorize \
    /usr/bin/monitorize-kde-virtual-output \
    /usr/libexec/monitorize/sunshine \
    /usr/libexec/monitorize/monitorize-system-setup; do
    test -x "${required_exec}" || record_failure "dependency_abi_failure" "native-helpers" "Missing executable: ${required_exec}"
done
desktop-file-validate /usr/share/applications/monitorize.desktop || \
    record_failure "dependency_abi_failure" "desktop-files" "Invalid monitorize.desktop"
desktop-file-validate /usr/share/applications/monitorize-kde-virtual-output.desktop || \
    record_failure "dependency_abi_failure" "desktop-files" "Invalid monitorize-kde-virtual-output.desktop"
python3 -c 'from pathlib import Path; compile(Path("/usr/libexec/monitorize/monitorize-system-setup").read_text(), "monitorize-system-setup", "exec")' || \
    record_failure "dependency_abi_failure" "native-helpers" "monitorize-system-setup syntax check failed"

if [[ "${STATUS}" != "passed" ]]; then
    exit 1
fi

echo "=== [${TARGET}] Compatibility check PASSED ==="

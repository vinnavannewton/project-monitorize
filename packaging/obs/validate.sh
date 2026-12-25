#!/usr/bin/env bash
# Validate all Open Build Service (OBS) templates, metadata, scripts, and
# generated package recipes without requiring OBS credentials or network access.

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

cd "${PROJECT_ROOT}"

echo "1. Validating OBS shell scripts syntax..."
bash -n \
    "${SCRIPT_DIR}/prepare.sh" \
    "${SCRIPT_DIR}/validate.sh" \
    "${SCRIPT_DIR}/bootstrap.sh" \
    "${SCRIPT_DIR}/sync.sh"

echo "2. Validating OBS targets.json and XML templates..."
python3 - "${SCRIPT_DIR}" <<'PYTHON'
import json
import xml.etree.ElementTree as ET
from pathlib import Path
import sys

obs_dir = Path(sys.argv[1])
targets = json.loads((obs_dir / "targets.json").read_text(encoding="utf-8"))
assert targets["api_url"] == "https://api.opensuse.org"
assert targets["cuda_policy"]["public_obs_cuda_enabled"] is False
assert targets["cuda_policy"]["nvenc_preserved"] is True

repos = {r["obs_repository"] for r in targets["repositories"]}
expected = {
    "Arch_Extra",
    "Fedora_44",
    "Fedora_45",
    "openSUSE_Tumbleweed",
    "xUbuntu_24.04",
    "xUbuntu_26.04",
    "Debian_13",
}
assert repos == expected, f"Unexpected OBS repo set: {repos}"

# Render project-meta.xml.tmpl and parse XML
meta_text = (obs_dir / "project-meta.xml.tmpl").read_text(encoding="utf-8")
rendered = (
    meta_text
    .replace("__OBS_PROJECT__", "home:example:monitorize")
    .replace("__OBS_USER__", "example")
    .replace("__OBS_TITLE__", "Monitorize")
    .replace("__OBS_DESCRIPTION__", "Monitorize test")
    .replace("__OBS_PUBLISH_FLAG__", "disable")
)
root = ET.fromstring(rendered)
xml_repos = {el.attrib["name"] for el in root.findall("repository")}
assert xml_repos == expected, f"project-meta.xml repos {xml_repos} != targets.json {expected}"

# Validate _constraints and _service.tmpl XML
ET.fromstring((obs_dir / "_constraints").read_text(encoding="utf-8"))
svc = (obs_dir / "_service.tmpl").read_text(encoding="utf-8").replace("__MONITORIZE_VERSION__", "0.42")
ET.fromstring(svc)

# Validate project.conf contains required OBS no-CUDA macro
prjconf = (obs_dir / "project.conf").read_text(encoding="utf-8")
assert "%_without_cuda 1" in prjconf

print("OBS metadata, XML templates, and project.conf validated successfully.")
PYTHON

echo "3. Running packaging/obs/prepare.sh --metadata-only in temporary directory..."
tmp_out="$(mktemp -d)"
trap 'rm -rf "${tmp_out}"' EXIT
"${SCRIPT_DIR}/prepare.sh" --output-dir "${tmp_out}" --metadata-only

pkg_dir="${tmp_out}/monitorize"
echo "4. Validating generated Arch PKGBUILD..."
bash -n "${pkg_dir}/PKGBUILD"
grep -q 'MONITORIZE_ENABLE_CUDA=0' "${pkg_dir}/PKGBUILD"
grep -q 'BOOST_USE_STATIC=ON' "${pkg_dir}/PKGBUILD"

echo "5. Validating generated RPM specs (without CUDA)..."
if command -v rpmspec >/dev/null 2>&1; then
    rpmspec --define "_sourcedir ${pkg_dir}" --without cuda -P "${pkg_dir}/monitorize-fedora.spec" >/dev/null
    rpmspec --define "_sourcedir ${pkg_dir}" --without cuda -P "${pkg_dir}/monitorize.spec" >/dev/null
    echo "  rpmspec parsed both Fedora and Tumbleweed specs cleanly."
else
    echo "  rpmspec not installed locally; verifying required directives."
    grep -q '%bcond_without cuda' "${pkg_dir}/monitorize-fedora.spec"
    grep -q '%bcond_without cuda' "${pkg_dir}/monitorize.spec"
fi

echo "6. Validating generated Debian .dsc files..."
for dsc in "${pkg_dir}/monitorize-xUbuntu_24.04.dsc" \
           "${pkg_dir}/monitorize-xUbuntu_26.04.dsc" \
           "${pkg_dir}/monitorize-Debian_13.dsc"; do
    test -s "${dsc}"
    grep -q '^Format: 3.0 (quilt)$' "${dsc}"
    grep -q '^Source: monitorize$' "${dsc}"
    grep -q '^Build-Depends:' "${dsc}"
done

test -s "${pkg_dir}/obs-manifest.json"
echo "All OBS preparation and validation checks passed."

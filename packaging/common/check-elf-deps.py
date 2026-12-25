#!/usr/bin/env python3
"""Inspect ELF shared-library dependencies, RPATH safety, and ABI health.

Used during native package builds (%check / check() / override_dh_auto_test),
post-install smoke tests, and scheduled distribution compatibility checks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


SUBSYSTEM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("boost", re.compile(r"^libboost_.*\.so")),
    ("python", re.compile(r"^libpython3\.\d+.*\.so")),
    ("gcc_libstdcxx", re.compile(r"^(libstdc\+\+|libgcc_s|libatomic|libgomp)\.so")),
    ("qt", re.compile(r"^libQt6.*\.so")),
    ("openssl", re.compile(r"^(libssl|libcrypto)\.so")),
    ("pipewire", re.compile(r"^libpipewire-.*\.so")),
    ("miniupnpc", re.compile(r"^libminiupnpc\.so")),
    ("cuda_nvidia", re.compile(r"^(libcudart|libcuda|libnvidia-.*|libnvcuvid)\.so")),
    ("graphics_display", re.compile(r"^(libdrm|libva|libva-drm|libva-x11|libva-wayland|libvdpau|libvulkan|libgbm|libEGL|libGL|libGLX|libwayland-.*|libX11|libxcb|libXcursor|libXfixes|libXi|libXinerama|libXrandr|libXtst)\.so")),
    ("audio_media", re.compile(r"^(libpulse.*|libopus|libasound)\.so")),
    ("system_core", re.compile(r"^(libc|libm|libdl|libpthread|librt|ld-linux.*|libcap|libcurl|libevdev|libglib-.*|libgio-.*|libgobject-.*|libgudev-.*|libnuma|libudev|libz|libzstd|liblzma|libbz2)\.so")),
]

UNSAFE_RPATH_PREFIXES = (
    "/tmp",
    "/var/tmp",
    "/home",
    "/root",
    "/dev/shm",
)

NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
RPATH_RE = re.compile(r"\((?:RPATH|RUNPATH)\)\s+Library (?:rpath|runpath):\s+\[([^\]]+)\]")
LDD_MISSING_RE = re.compile(r"^\s*(\S+)\s+=>\s+not found\b")
LDD_RESOLVED_RE = re.compile(r"^\s*(\S+)\s+=>\s+(\S+)\s+\(0x[0-9a-fA-F]+\)")
LDD_STATIC_RE = re.compile(r"not a dynamic executable|statically linked")


def run_tool(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, text=True, capture_output=True, check=False)


def classify_soname(soname: str) -> str:
    for category, pattern in SUBSYSTEM_PATTERNS:
        if pattern.search(soname):
            return category
    return "other"


def is_unsafe_rpath_entry(entry: str) -> bool:
    if not entry:
        return False
    if entry.startswith(("$ORIGIN", "${ORIGIN}")):
        return False
    if not entry.startswith("/"):
        return True
    normalized = os.path.normpath(entry)
    return any(
        normalized == prefix or normalized.startswith(prefix + "/")
        for prefix in UNSAFE_RPATH_PREFIXES
    )


def inspect_elf(
    binary: Path,
    *,
    forbid_patterns: list[re.Pattern[str]],
    require_caps: list[str],
    skip_ldd: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(binary),
        "exists": binary.is_file(),
        "needed": [],
        "subsystems": {},
        "rpaths": [],
        "missing": [],
        "resolved": {},
        "forbidden_matches": [],
        "unsafe_rpaths": [],
        "capabilities": None,
        "missing_capabilities": [],
        "errors": [],
    }
    if not binary.is_file():
        result["errors"].append(f"Binary does not exist: {binary}")
        return result

    readelf = shutil.which("readelf")
    if not readelf:
        result["errors"].append("readelf is not installed")
    else:
        proc = run_tool([readelf, "-d", str(binary)])
        if proc.returncode != 0:
            result["errors"].append(f"readelf -d failed: {proc.stderr.strip()}")
        else:
            needed = NEEDED_RE.findall(proc.stdout)
            result["needed"] = needed
            subsystems: dict[str, list[str]] = {}
            for soname in needed:
                cat = classify_soname(soname)
                subsystems.setdefault(cat, []).append(soname)
                for pat in forbid_patterns:
                    if pat.search(soname):
                        result["forbidden_matches"].append(soname)
            result["subsystems"] = subsystems

            rpaths: list[str] = []
            for raw in RPATH_RE.findall(proc.stdout):
                for entry in raw.split(":"):
                    if entry:
                        rpaths.append(entry)
                        if is_unsafe_rpath_entry(entry):
                            result["unsafe_rpaths"].append(entry)
            result["rpaths"] = rpaths

    if not skip_ldd:
        ldd = shutil.which("ldd")
        if not ldd:
            result["errors"].append("ldd is not installed")
        else:
            proc = run_tool([ldd, str(binary)])
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            if proc.returncode != 0 and not LDD_STATIC_RE.search(combined):
                result["errors"].append(f"ldd failed ({proc.returncode}): {combined.strip()}")
            else:
                for line in proc.stdout.splitlines():
                    missing_match = LDD_MISSING_RE.match(line)
                    if missing_match:
                        lib = missing_match.group(1)
                        result["missing"].append(lib)
                        continue
                    resolved_match = LDD_RESOLVED_RE.match(line)
                    if resolved_match:
                        lib, target = resolved_match.group(1), resolved_match.group(2)
                        result["resolved"][lib] = target
                        for pat in forbid_patterns:
                            if pat.search(lib) and lib not in result["forbidden_matches"]:
                                result["forbidden_matches"].append(lib)

    if require_caps:
        getcap = shutil.which("getcap")
        if not getcap:
            result["errors"].append("getcap is not installed; cannot verify file capabilities")
        else:
            proc = run_tool([getcap, str(binary)])
            caps_out = proc.stdout.strip()
            result["capabilities"] = caps_out
            for cap in require_caps:
                if cap not in caps_out:
                    result["missing_capabilities"].append(cap)

    if result["missing"]:
        result["errors"].append(
            f"Unresolved shared libraries: {', '.join(result['missing'])}"
        )
    if result["forbidden_matches"]:
        result["errors"].append(
            f"Forbidden dynamic library dependencies detected: {', '.join(sorted(set(result['forbidden_matches'])))}"
        )
    if result["unsafe_rpaths"]:
        result["errors"].append(
            f"Unsafe RPATH/RUNPATH entries detected: {', '.join(result['unsafe_rpaths'])}"
        )
    if result["missing_capabilities"]:
        result["errors"].append(
            f"Missing required file capabilities: {', '.join(result['missing_capabilities'])}"
        )
    return result


def inspect_package_metadata(
    package_manager: str,
    package_name: str,
    forbid_dep_patterns: list[re.Pattern[str]],
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "package_manager": package_manager,
        "package": package_name,
        "dependencies": [],
        "forbidden_dependencies": [],
        "errors": [],
    }
    if package_manager == "pacman":
        proc = run_tool(["pacman", "-Qi", package_name])
        if proc.returncode != 0:
            report["errors"].append(f"pacman -Qi failed: {proc.stderr.strip()}")
            return report
        for line in proc.stdout.splitlines():
            if line.startswith("Depends On"):
                deps = line.split(":", 1)[1].strip().split()
                report["dependencies"] = [d for d in deps if d != "None"]
                break
    elif package_manager == "rpm":
        proc = run_tool(["rpm", "-qR", package_name])
        if proc.returncode != 0:
            report["errors"].append(f"rpm -qR failed: {proc.stderr.strip()}")
            return report
        report["dependencies"] = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    elif package_manager == "dpkg":
        proc = run_tool(["dpkg-query", "-W", "-f=${Depends}\n", package_name])
        if proc.returncode != 0:
            report["errors"].append(f"dpkg-query failed: {proc.stderr.strip()}")
            return report
        raw = proc.stdout.strip()
        report["dependencies"] = [d.strip() for d in raw.split(",") if d.strip()]
    else:
        report["errors"].append(f"Unsupported package manager: {package_manager}")
        return report

    for dep in report["dependencies"]:
        for pat in forbid_dep_patterns:
            if pat.search(dep):
                report["forbidden_dependencies"].append(dep)
    if report["forbidden_dependencies"]:
        report["errors"].append(
            f"Forbidden runtime package dependencies: {', '.join(report['forbidden_dependencies'])}"
        )
    return report


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "binaries",
        nargs="+",
        type=Path,
        help="ELF binaries to inspect (for example /usr/libexec/monitorize/sunshine).",
    )
    parser.add_argument(
        "--forbid-soname",
        action="append",
        default=[],
        help="Regex pattern for forbidden DT_NEEDED / ldd library names. "
             "Defaults to '^libboost_.*\\.so' unless --allow-boost-shared is passed.",
    )
    parser.add_argument(
        "--allow-boost-shared",
        action="store_true",
        help="Do not forbid dynamic libboost_*.so dependencies.",
    )
    parser.add_argument(
        "--require-cap",
        action="append",
        default=[],
        help="Require file capability (via getcap) on the first binary (repeatable).",
    )
    parser.add_argument(
        "--skip-ldd",
        action="store_true",
        help="Skip ldd checks (only run readelf -d).",
    )
    parser.add_argument(
        "--package-manager",
        choices=("pacman", "rpm", "dpkg"),
        help="Also verify installed package dependency metadata.",
    )
    parser.add_argument(
        "--package-name",
        default="monitorize",
        help="Installed package name for --package-manager checks (default: monitorize).",
    )
    parser.add_argument(
        "--forbid-pkg-dep",
        action="append",
        default=[],
        help="Regex pattern for forbidden runtime package dependencies. "
             "Defaults to '(^|\\b)(lib)?boost' when --package-manager is set unless --allow-boost-shared.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print structured JSON report to stdout.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)

    forbid_soname_strings = list(args.forbid_soname)
    if not args.allow_boost_shared and not forbid_soname_strings:
        forbid_soname_strings.append(r"^libboost_.*\.so")
    forbid_soname_patterns = [re.compile(p) for p in forbid_soname_strings]

    binaries_report: list[dict[str, Any]] = []
    all_errors: list[str] = []

    for index, binary in enumerate(args.binaries):
        caps = args.require_cap if index == 0 else []
        info = inspect_elf(
            binary,
            forbid_patterns=forbid_soname_patterns,
            require_caps=caps,
            skip_ldd=args.skip_ldd,
        )
        binaries_report.append(info)
        for err in info["errors"]:
            all_errors.append(f"{binary}: {err}")

    pkg_report = None
    if args.package_manager:
        forbid_dep_strings = list(args.forbid_pkg_dep)
        if not args.allow_boost_shared and not forbid_dep_strings:
            forbid_dep_strings.append(r"(^|\b)(lib)?boost")
        pkg_report = inspect_package_metadata(
            args.package_manager,
            args.package_name,
            [re.compile(p, re.IGNORECASE) for p in forbid_dep_strings],
        )
        for err in pkg_report["errors"]:
            all_errors.append(f"package({args.package_name}): {err}")

    summary = {
        "ok": len(all_errors) == 0,
        "binaries": binaries_report,
        "package_metadata": pkg_report,
        "errors": all_errors,
    }

    if args.json_output:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        for info in binaries_report:
            print(f"ELF check: {info['path']}")
            print(f"  DT_NEEDED count: {len(info['needed'])}")
            for cat, libs in sorted(info["subsystems"].items()):
                print(f"  [{cat}]: {', '.join(libs)}")
            if info["capabilities"] is not None:
                print(f"  capabilities: {info['capabilities'] or '(none)'}")
        if pkg_report is not None:
            print(
                f"Package metadata ({pkg_report['package_manager']} {pkg_report['package']}): "
                f"{len(pkg_report['dependencies'])} dependencies"
            )
        if all_errors:
            for err in all_errors:
                print(f"ERROR: {err}", file=sys.stderr)
        else:
            print("ELF/ABI dependency verification passed.")

    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

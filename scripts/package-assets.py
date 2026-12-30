#!/usr/bin/env python3
"""Canonical downloadable native package names and enabled CD targets."""

import argparse
import json
import re
from pathlib import Path
from typing import NamedTuple


ROOT = Path(__file__).resolve().parents[1]
REVISIONS_FILE = ROOT / "packaging/revisions.json"


class Target(NamedTuple):
    label: str
    distro: str
    arch: str
    extension: str
    directory: str
    cd_enabled: bool = True
    container_image: str = ""
    package_manager: str = ""


TARGETS = {
    "arch": Target(
        "Arch Linux x86_64", "archlinux", "x86_64", "pkg.tar.zst", "dist/arch/x86_64",
        container_image="docker.io/library/archlinux:base", package_manager="pacman",
    ),
    "fedora-45": Target(
        "Fedora 45 x86_64", "fedora-45", "x86_64", "rpm", "dist/rpm/fedora-45/x86_64",
        container_image="registry.fedoraproject.org/fedora:45", package_manager="dnf",
    ),
    "fedora-44": Target(
        "Fedora 44 x86_64", "fedora-44", "x86_64", "rpm", "dist/rpm/fedora-44/x86_64", cd_enabled=False,
        container_image="registry.fedoraproject.org/fedora:44", package_manager="dnf",
    ),
    "tumbleweed": Target(
        "openSUSE Tumbleweed x86_64", "opensuse-tumbleweed", "x86_64", "rpm", "dist/rpm/tumbleweed/x86_64",
        container_image="registry.opensuse.org/opensuse/tumbleweed:latest", package_manager="zypper",
    ),
    # Temporarily disabled in CD only. Local builds and version sync remain available.
    # Change cd_enabled to True to restore this release target.
    "debian-trixie": Target(
        "Debian 13 AMD64", "debian-13", "amd64", "deb", "dist/deb/debian-trixie/amd64", cd_enabled=False,
        container_image="docker.io/library/debian:trixie", package_manager="apt",
    ),
    "ubuntu-24.04": Target(
        "Ubuntu 24.04 AMD64", "ubuntu-24.04", "amd64", "deb", "dist/deb/ubuntu-24.04/amd64",
        container_image="docker.io/library/ubuntu:24.04", package_manager="apt",
    ),
    "ubuntu-26.04": Target(
        "Ubuntu 26.04 AMD64", "ubuntu-26.04", "amd64", "deb", "dist/deb/ubuntu-26.04/amd64",
        container_image="docker.io/library/ubuntu:26.04", package_manager="apt",
    ),
}


def target_revision(target: str) -> int:
    if REVISIONS_FILE.is_file():
        data = json.loads(REVISIONS_FILE.read_text(encoding="utf-8"))
        entry = data.get("targets", {}).get(target)
        if entry and "revision" in entry:
            return int(entry["revision"])
    return 1


def filename(target, version, revision=None, include_revision=False):
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?", version):
        raise ValueError(f"Invalid package version: {version}")
    spec = TARGETS[target]
    if revision is not None:
        rev = int(revision)
        if rev < 1:
            raise ValueError(f"Invalid package revision: {revision}")
        if rev > 1 or include_revision:
            return f"monitorize-{version}-{rev}-{spec.distro}-{spec.arch}.{spec.extension}"
    return f"monitorize-{version}-{spec.distro}-{spec.arch}.{spec.extension}"


ROLLING_COMPAT_TARGETS = ("arch", "cachyos", "tumbleweed")


def compat_matrix(selected: str = "all", *, rolling_only: bool = False) -> dict:
    entries = []
    for target, spec in TARGETS.items():
        entries.append({
            "target": target,
            "label": spec.label,
            "kind": "native",
            "asset_target": target,
            "image": spec.container_image,
            "package_manager": spec.package_manager,
            "cd_enabled": spec.cd_enabled,
        })
    entries.append({
        "target": "cachyos",
        "label": "CachyOS x86_64 (Arch package)",
        "kind": "native",
        "asset_target": "arch",
        "image": "docker.io/cachyos/cachyos:latest",
        "package_manager": "pacman",
        "cd_enabled": True,
    })
    if rolling_only:
        entries = [entry for entry in entries if entry["target"] in ROLLING_COMPAT_TARGETS]
    if selected and selected != "all":
        entries = [entry for entry in entries if entry["target"] == selected]
    return {"include": entries}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("name", "path", "matrix", "manifest", "revision", "compat-matrix"),
    )
    parser.add_argument("arguments", nargs="*")
    parser.add_argument("--revision", type=int, default=None, help="Explicit package revision (>= 1).")
    parser.add_argument("--include-revision", action="store_true", help="Always include -REV in filename even when REV=1.")
    parser.add_argument("--target", default="all", help="Filter compat-matrix to a single target.")
    parser.add_argument("--rolling-only", action="store_true", help="Filter compat-matrix to rolling targets (arch, cachyos, tumbleweed).")
    args = parser.parse_args()
    enabled = [target for target, spec in TARGETS.items() if spec.cd_enabled]
    if args.command == "matrix" and not args.arguments:
        print(json.dumps({"include": [{"target": target, "label": TARGETS[target].label} for target in enabled]}))
    elif args.command == "compat-matrix" and not args.arguments:
        print(json.dumps(compat_matrix(args.target, rolling_only=args.rolling_only)))
    elif args.command == "manifest" and len(args.arguments) == 1:
        print(json.dumps([filename(target, args.arguments[0]) for target in enabled]))
    elif args.command == "revision" and len(args.arguments) == 1:
        target = args.arguments[0]
        if target not in TARGETS:
            parser.error(f"Unknown target: {target}")
        print(target_revision(target))
    elif args.command in ("name", "path") and len(args.arguments) == 2:
        target, version = args.arguments
        if target not in TARGETS:
            parser.error(f"Unknown target: {target}")
        name = filename(target, version, revision=args.revision, include_revision=args.include_revision)
        print(name if args.command == "name" else f"{TARGETS[target].directory}/{name}")
    else:
        parser.error("Use matrix, compat-matrix, manifest VERSION, revision TARGET, or name/path TARGET VERSION")


if __name__ == "__main__":
    main()

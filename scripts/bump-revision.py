#!/usr/bin/env python3
"""Bump an independent distribution package revision without changing the app version."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MAINTAINER = "Monitorize contributors <noreply@example.com>"
DEB_CODENAMES = {
    "debian-trixie": "trixie",
    "ubuntu-24.04": "noble",
    "ubuntu-26.04": "resolute",
}


class RevisionError(Exception):
    pass


def bump_target(
    target: str,
    *,
    reason: str,
    set_revision: int | None = None,
    root: Path = ROOT,
    now: datetime | None = None,
) -> tuple[str, int, int, list[str]]:
    now = now or datetime.now().astimezone()
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    app_version = pyproject["project"]["version"]

    revisions_path = root / "packaging/revisions.json"
    revisions = json.loads(revisions_path.read_text(encoding="utf-8"))
    if revisions.get("version") != app_version:
        raise RevisionError(
            f"packaging/revisions.json version ({revisions.get('version')}) "
            f"does not match pyproject.toml ({app_version})."
        )
    if target not in revisions["targets"]:
        raise RevisionError(f"Unknown target: {target}. Valid: {', '.join(revisions['targets'])}")

    old_rev = int(revisions["targets"][target]["revision"])
    new_rev = set_revision if set_revision is not None else old_rev + 1
    if new_rev <= old_rev:
        raise RevisionError(f"New revision ({new_rev}) must be greater than current revision ({old_rev}).")

    updated_files: list[str] = []

    if target == "arch":
        rel = "packaging/arch/PKGBUILD"
        path = root / rel
        text = path.read_text(encoding="utf-8")
        new_text, count = re.subn(r"(?m)^(pkgrel=)[0-9]+", rf"\g<1>{new_rev}", text, count=1)
        if count != 1:
            raise RevisionError(f"Could not update pkgrel in {rel}")
        path.write_text(new_text, encoding="utf-8")
        updated_files.append(rel)

    elif target in ("fedora-44", "fedora-45"):
        rel = "packaging/rpm/monitorize.spec"
        path = root / rel
        text = path.read_text(encoding="utf-8")
        new_text, count = re.subn(
            r"(?m)^(Release:\s+)[0-9]+(%\{\?dist\})",
            rf"\g<1>{new_rev}\g<2>",
            text,
            count=1,
        )
        if count != 1:
            raise RevisionError(f"Could not update Release in {rel}")
        entry = (
            f"* {now.strftime('%a %b %d %Y')} {MAINTAINER} - {app_version}-{new_rev}\n"
            f"- {reason}\n\n"
        )
        new_text = new_text.replace("%changelog\n", "%changelog\n" + entry, 1)
        path.write_text(new_text, encoding="utf-8")
        updated_files.append(rel)
        # Keep shared Fedora spec revision synchronized between fedora-44 and fedora-45.
        for peer in ("fedora-44", "fedora-45"):
            revisions["targets"][peer]["revision"] = new_rev

    elif target == "tumbleweed":
        spec_rel = "packaging/tumbleweed/monitorize.spec"
        spec_path = root / spec_rel
        spec_text = spec_path.read_text(encoding="utf-8")
        new_spec, count = re.subn(
            r"(?m)^(Release:\s+)[0-9]+",
            rf"\g<1>{new_rev}",
            spec_text,
            count=1,
        )
        if count != 1:
            raise RevisionError(f"Could not update Release in {spec_rel}")
        entry = (
            f"* {now.strftime('%a %b %d %Y')} {MAINTAINER} - {app_version}-{new_rev}\n"
            f"- Package revision {new_rev}: {reason}\n\n"
        )
        spec_path.write_text(new_spec.replace("%changelog\n", "%changelog\n" + entry, 1), encoding="utf-8")
        updated_files.append(spec_rel)

        changes_rel = "packaging/tumbleweed/monitorize.changes"
        changes_path = root / changes_rel
        changes_entry = (
            "-------------------------------------------------------------------\n"
            f"{now.strftime('%a %b %d %Y')} {MAINTAINER}\n\n"
            f"- Monitorize {app_version} package revision {new_rev}: {reason}\n\n"
        )
        changes_path.write_text(changes_entry + changes_path.read_text(encoding="utf-8"), encoding="utf-8")
        updated_files.append(changes_rel)

    elif target in DEB_CODENAMES:
        codename = DEB_CODENAMES[target]
        rel = f"packaging/deb/{target}/debian/changelog"
        path = root / rel
        entry = (
            f"monitorize ({app_version}-{new_rev}) {codename}; urgency=medium\n\n"
            f"  * {reason}\n\n"
            f" -- {MAINTAINER}  {format_datetime(now)}\n\n"
        )
        path.write_text(entry + path.read_text(encoding="utf-8"), encoding="utf-8")
        updated_files.append(rel)

    revisions["targets"][target]["revision"] = new_rev
    revisions_path.write_text(json.dumps(revisions, indent=2) + "\n", encoding="utf-8")
    updated_files.append("packaging/revisions.json")

    return app_version, old_rev, new_rev, updated_files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="Target name (arch, fedora-45, fedora-44, tumbleweed, debian-trixie, ubuntu-24.04, ubuntu-26.04).")
    parser.add_argument("--reason", required=True, help="Changelog entry explaining the package rebuild.")
    parser.add_argument("--set", dest="set_revision", type=int, default=None, help="Explicit positive integer revision > current.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root override (for tests).")
    args = parser.parse_args(argv)

    try:
        app_version, old_rev, new_rev, files = bump_target(
            args.target,
            reason=args.reason,
            set_revision=args.set_revision,
            root=args.root.resolve(),
        )
    except (RevisionError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Monitorize package revision bump ({args.target})")
    print(f"  app version: {app_version}")
    print(f"  revision:    {old_rev} -> {new_rev}")
    print("  updated:")
    for item in files:
        print(f"    {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

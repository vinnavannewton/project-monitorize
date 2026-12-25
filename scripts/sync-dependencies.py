#!/usr/bin/env python3
"""Synchronize and validate pinned build dependencies from packaging/dependencies.toml."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "packaging/dependencies.toml"
DEB_TARGETS = ("debian-trixie", "ubuntu-24.04", "ubuntu-26.04")


def sha256_to_sri(hex_digest: str) -> str:
    raw = bytes.fromhex(hex_digest)
    return "sha256-" + base64.b64encode(raw).decode("ascii")


def fetch_sha256(url: str) -> str:
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as response:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def replace_once(text: str, pattern: str, replacement: str, label: str) -> str:
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"Expected 1 match for {label}, found {len(matches)}")
    m = matches[0]
    return text[:m.start()] + m.expand(replacement) + text[m.end():]


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def compute_expected_files(manifest: dict, root: Path = ROOT) -> dict[Path, str]:
    sunshine_commit = manifest["sunshine"]["commit"]
    boost_version = manifest["boost"]["version"]
    boost_sha256 = manifest["boost"]["sha256"]
    ffmpeg_tag = manifest["ffmpeg"]["tag"]
    ffmpeg_x64_sha = manifest["ffmpeg"]["x86_64_sha256"]
    ffmpeg_a64_sha = manifest["ffmpeg"]["aarch64_sha256"]
    ffmpeg_x64_sri = manifest["ffmpeg"]["x86_64_sri"]
    ffmpeg_a64_sri = manifest["ffmpeg"]["aarch64_sri"]
    cuda_fd = manifest["cuda"]["fedora_deb"]
    cuda_tw = manifest["cuda"]["tumbleweed"]
    node = manifest["node"]
    libxml2 = manifest["libxml2_compat"]

    if sha256_to_sri(ffmpeg_x64_sha) != ffmpeg_x64_sri:
        raise ValueError("ffmpeg.x86_64_sri does not match ffmpeg.x86_64_sha256")
    if sha256_to_sri(ffmpeg_a64_sha) != ffmpeg_a64_sri:
        raise ValueError("ffmpeg.aarch64_sri does not match ffmpeg.aarch64_sha256")

    expected: dict[Path, str] = {}

    # 1. packaging/arch/sources.conf
    arch_sources = root / "packaging/arch/sources.conf"
    expected[arch_sources] = (
        f"SUNSHINE_COMMIT={sunshine_commit}\n"
        f"SUNSHINE_FFMPEG_TAG={ffmpeg_tag}\n"
        f"SUNSHINE_FFMPEG_SHA256={ffmpeg_x64_sha}\n"
        f"BOOST_VERSION={boost_version}\n"
        f"BOOST_SHA256={boost_sha256}\n"
    )

    # 2. packaging/arch/PKGBUILD
    pkgbuild_path = root / "packaging/arch/PKGBUILD"
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    pkgbuild = replace_once(
        pkgbuild,
        r"^(_boost_version=)([^\s#]+)$",
        rf"\g<1>{boost_version}",
        "arch PKGBUILD _boost_version",
    )
    expected[pkgbuild_path] = pkgbuild

    # 3. packaging/rpm/monitorize.spec
    rpm_spec_path = root / "packaging/rpm/monitorize.spec"
    rpm_spec = rpm_spec_path.read_text(encoding="utf-8")
    for key, val in (
        ("sunshine_commit", sunshine_commit),
        ("cuda_version", cuda_fd["version"]),
        ("cuda_build", cuda_fd["build"]),
        ("cuda_sha256", cuda_fd["sha256"]),
        ("sunshine_ffmpeg_tag", ffmpeg_tag),
        ("sunshine_ffmpeg_sha256", ffmpeg_x64_sha),
    ):
        rpm_spec = replace_once(
            rpm_spec,
            rf"^(%global\s+{key}\s+)(\S+)$",
            rf"\g<1>{val}",
            f"rpm spec {key}",
        )
    expected[rpm_spec_path] = rpm_spec

    # 4. packaging/tumbleweed/monitorize.spec
    tw_spec_path = root / "packaging/tumbleweed/monitorize.spec"
    tw_spec = tw_spec_path.read_text(encoding="utf-8")
    for key, val in (
        ("sunshine_commit", sunshine_commit),
        ("cuda_version", cuda_tw["version"]),
        ("cuda_build", cuda_tw["build"]),
        ("cuda_sha256", cuda_tw["sha256"]),
        ("sunshine_ffmpeg_tag", ffmpeg_tag),
        ("sunshine_ffmpeg_sha256", ffmpeg_x64_sha),
        ("boost_version", boost_version),
        ("boost_sha256", boost_sha256),
        ("cuda_libxml2_sha256", libxml2["sha256"]),
    ):
        tw_spec = replace_once(
            tw_spec,
            rf"^(%global\s+{key}\s+)(\S+)$",
            rf"\g<1>{val}",
            f"tumbleweed spec {key}",
        )
    expected[tw_spec_path] = tw_spec

    # 5. packaging/deb/common/sources.conf
    deb_sources = root / "packaging/deb/common/sources.conf"
    expected[deb_sources] = (
        f"CUDA_VERSION={cuda_fd['version']}\n"
        f"CUDA_BUILD={cuda_fd['build']}\n"
        f"CUDA_SHA256={cuda_fd['sha256']}\n"
        f"BOOST_VERSION={boost_version}\n"
        f"BOOST_SHA256={boost_sha256}\n"
        f"NODE_VERSION={node['version']}\n"
        f"NODE_SHA256={node['sha256']}\n"
        f"LIBXML2_COMPAT_URL={libxml2['url']}\n"
        f"LIBXML2_COMPAT_SHA256={libxml2['sha256']}\n"
    )

    # 6. packaging/deb/*/sunshine.mk
    sunshine_mk_body = (
        f"SUNSHINE_COMMIT = {sunshine_commit}\n"
        f"SUNSHINE_FFMPEG_TAG = {ffmpeg_tag}\n"
        f"SUNSHINE_FFMPEG_SHA256 = {ffmpeg_x64_sha}\n"
    )
    for target in DEB_TARGETS:
        expected[root / "packaging/deb" / target / "sunshine.mk"] = sunshine_mk_body

    # 7. packaging/flatpak/com.vinnavan.monitorize.yml
    fp_path = root / "packaging/flatpak/com.vinnavan.monitorize.yml"
    fp = fp_path.read_text(encoding="utf-8")
    fp = replace_once(
        fp,
        r"^(\s+url:\s+https://github\.com/boostorg/boost/releases/download/)boost-[^/]+/boost-[^-]+(-cmake\.tar\.xz)$",
        rf"\g<1>boost-{boost_version}/boost-{boost_version}\g<2>",
        "flatpak boost url",
    )
    fp = replace_once(
        fp,
        r"(url:\s+https://github\.com/boostorg/boost/releases/download/boost-[^\n]+\n\s+sha256:\s+)([0-9a-f]{64})",
        rf"\g<1>{boost_sha256}",
        "flatpak boost sha256",
    )
    fp = replace_once(
        fp,
        r"^(\s+COMMIT:\s+)([0-9a-f]{40})$",
        rf"\g<1>{sunshine_commit}",
        "flatpak sunshine COMMIT env",
    )
    fp = replace_once(
        fp,
        r"(url:\s+https://github\.com/vinnavannewton/monitorize-sunshine\.git\n\s+commit:\s+)([0-9a-f]{40})",
        rf"\g<1>{sunshine_commit}",
        "flatpak sunshine git commit",
    )
    expected[fp_path] = fp

    # 8. packaging/flatpak/modules/ffmpeg.json
    fp_ffmpeg_path = root / "packaging/flatpak/modules/ffmpeg.json"
    fp_ffmpeg = json.loads(fp_ffmpeg_path.read_text(encoding="utf-8"))
    for src in fp_ffmpeg["sources"]:
        arches = src.get("only-arches", [])
        if arches == ["x86_64"]:
            src["url"] = f"https://github.com/LizardByte/build-deps/releases/download/{ffmpeg_tag}/Linux-x86_64-ffmpeg.tar.gz"
            src["sha256"] = ffmpeg_x64_sha
        elif arches == ["aarch64"]:
            src["url"] = f"https://github.com/LizardByte/build-deps/releases/download/{ffmpeg_tag}/Linux-aarch64-ffmpeg.tar.gz"
            src["sha256"] = ffmpeg_a64_sha
    expected[fp_ffmpeg_path] = json.dumps(fp_ffmpeg, indent=2) + "\n"

    # 9. nix/package.nix
    nix_path = root / "nix/package.nix"
    nix = nix_path.read_text(encoding="utf-8")
    nix = replace_once(
        nix,
        r'(url = "https://github\.com/LizardByte/build-deps/releases/download/)[^/]+(/\$\{ffmpegArch\}-ffmpeg\.tar\.gz";)',
        rf"\g<1>{ffmpeg_tag}\g<2>",
        "nix ffmpeg url",
    )
    nix = replace_once(
        nix,
        r'(x86_64-linux = ")sha256-[^"]+(";)',
        rf"\g<1>{ffmpeg_x64_sri}\g<2>",
        "nix ffmpeg x86_64 sri",
    )
    nix = replace_once(
        nix,
        r'(aarch64-linux = ")sha256-[^"]+(";)',
        rf"\g<1>{ffmpeg_a64_sri}\g<2>",
        "nix ffmpeg aarch64 sri",
    )
    nix = replace_once(
        nix,
        r'(COMMIT = ")([0-9a-f]{40})(";)',
        rf"\g<1>{sunshine_commit}\g<3>",
        "nix sunshine COMMIT",
    )
    expected[nix_path] = nix

    return expected


def check_submodule_alignment(manifest: dict, root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    sunshine_dir = root / "external/sunshine"
    if not (sunshine_dir / ".git").exists():
        return errors
    proc = subprocess.run(
        ["git", "-C", str(sunshine_dir), "rev-parse", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        actual = proc.stdout.strip()
        expected = manifest["sunshine"]["commit"]
        if actual != expected:
            errors.append(
                f"external/sunshine HEAD ({actual}) != packaging/dependencies.toml ({expected})"
            )
    return errors


def update_checksums_in_manifest(manifest_path: Path) -> None:
    text = manifest_path.read_text(encoding="utf-8")
    manifest = tomllib.loads(text)

    boost_version = manifest["boost"]["version"]
    boost_url = manifest["boost"]["url_template"].format(version=boost_version)
    print(f"Fetching Boost {boost_version} checksum from {boost_url}...")
    boost_sha = fetch_sha256(boost_url)
    text = replace_once(text, r'(?<=^\[boost\][\s\S]{0,400}?^sha256 = ")[^"]+(")', rf'{boost_sha}\g<1>', "boost sha256") if False else text
    # Update section-scoped values safely
    lines = text.splitlines(keepends=True)
    section = ""
    ffmpeg_tag = manifest["ffmpeg"]["tag"]
    x64_url = f"https://github.com/LizardByte/build-deps/releases/download/{ffmpeg_tag}/Linux-x86_64-ffmpeg.tar.gz"
    a64_url = f"https://github.com/LizardByte/build-deps/releases/download/{ffmpeg_tag}/Linux-aarch64-ffmpeg.tar.gz"
    print(f"Fetching FFmpeg {ffmpeg_tag} checksums...")
    x64_sha = fetch_sha256(x64_url)
    a64_sha = fetch_sha256(a64_url)
    x64_sri = sha256_to_sri(x64_sha)
    a64_sri = sha256_to_sri(a64_sha)

    node_ver = manifest["node"]["version"]
    node_url = f"https://nodejs.org/download/release/v{node_ver}/node-v{node_ver}-linux-x64.tar.xz"
    print(f"Fetching Node {node_ver} checksum...")
    node_sha = fetch_sha256(node_url)

    updated: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
        if section == "boost" and stripped.startswith("sha256 ="):
            line = f'sha256 = "{boost_sha}"\n'
        elif section == "boost" and stripped.startswith("tag ="):
            line = f'tag = "boost-{boost_version}"\n'
        elif section == "ffmpeg" and stripped.startswith("x86_64_sha256 ="):
            line = f'x86_64_sha256 = "{x64_sha}"\n'
        elif section == "ffmpeg" and stripped.startswith("aarch64_sha256 ="):
            line = f'aarch64_sha256 = "{a64_sha}"\n'
        elif section == "ffmpeg" and stripped.startswith("x86_64_sri ="):
            line = f'x86_64_sri = "{x64_sri}"\n'
        elif section == "ffmpeg" and stripped.startswith("aarch64_sri ="):
            line = f'aarch64_sri = "{a64_sri}"\n'
        elif section == "node" and stripped.startswith("sha256 ="):
            line = f'sha256 = "{node_sha}"\n'
        updated.append(line)

    manifest_path.write_text("".join(updated), encoding="utf-8")
    print("Updated checksums in packaging/dependencies.toml.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Verify all packaging files match packaging/dependencies.toml.")
    mode.add_argument("--write", action="store_true", help="Write synchronized versions and checksums to all packaging files.")
    mode.add_argument("--update-checksums", action="store_true", help="Fetch and verify upstream SHA256/SRI hashes, update manifest, and sync.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root override (for tests).")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    manifest_path = root / "packaging/dependencies.toml"

    if args.update_checksums:
        update_checksums_in_manifest(manifest_path)

    manifest = load_manifest(manifest_path)
    expected = compute_expected_files(manifest, root=root)

    if args.write or args.update_checksums:
        changed = []
        for path, content in expected.items():
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                path.write_text(content, encoding="utf-8")
                changed.append(str(path.relative_to(root)))
        if changed:
            print("Synchronized dependency pins in:")
            for item in changed:
                print(f"  {item}")
        else:
            print("All dependency pins are already synchronized.")
        return 0

    drifted: list[str] = []
    for path, content in expected.items():
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            drifted.append(str(path.relative_to(root)))
    sub_errors = check_submodule_alignment(manifest, root=root)
    if drifted or sub_errors:
        for item in drifted:
            print(f"DRIFT: {item} does not match packaging/dependencies.toml", file=sys.stderr)
        for err in sub_errors:
            print(f"DRIFT: {err}", file=sys.stderr)
        print("Run ./scripts/sync-dependencies.py --write to synchronize.", file=sys.stderr)
        return 1

    print(f"Dependency pins verified across {len(expected)} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

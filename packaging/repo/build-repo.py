#!/usr/bin/env python3
"""Build a unified, GPG-signed multi-distro package & Flatpak repository tree.

Produces a static HTTPS repository tree suitable for Cloudflare R2 (repo.vinnavan.com)
or any static web server:
  - Arch Linux / CachyOS (pacman): repo-add --sign + detached package .sig files
  - Fedora 44/45 & openSUSE Tumbleweed (dnf/zypper): rpmsign + createrepo_c + repomd.xml.asc + .repo
  - Ubuntu 24.04/26.04 & Debian 13 (apt): apt-ftparchive + InRelease/Release.gpg + .sources
  - Flatpak (OSTree): signed OSTree archive repo + static deltas + .flatpakrepo + .flatpakref

Containerized helpers (via Podman) are used automatically when native distro repo tools
(repo-add, rpmsign, createrepo_c, apt-ftparchive) are not installed on the host.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "config.json"


class RepoBuildError(RuntimeError):
    """Raised when repository generation fails."""


def load_config(path: Path = DEFAULT_CONFIG) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        text=True,
        capture_output=capture,
        check=False,
    )
    if proc.returncode != 0:
        details = ""
        if capture:
            details = f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        raise RepoBuildError(f"Command failed ({proc.returncode}): {' '.join(cmd)}{details}")
    return proc


def package_family_key(filename: str) -> str:
    """Group package files by logical package name for version retention."""
    lower = filename.lower()
    if lower.startswith("monitorize-vkms"):
        return "monitorize-vkms"
    if lower.startswith("monitorize"):
        return "monitorize"
    # Fallback: take prefix before first version token
    m = re.match(r"^([a-z0-9.+_-]+?)[-_][0-9]", lower)
    return m.group(1) if m else lower


PKG_VERSION_RE = re.compile(
    r"^(?:monitorize-vkms|monitorize)[-_]([0-9]+(?:\.[0-9]+)*)(?:-([0-9]+)(?=[-_.]|$))?"
)


def natural_version_key(filename: str) -> tuple:
    """Sort package filenames ascending by semantic version and package revision.

    Explicitly treats unrevisioned Monitorize base packages (e.g.
    `monitorize-0.42-archlinux-x86_64.pkg.tar.zst`) as revision 1 so that
    revisioned rebuilds (`monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst`)
    always sort newer than the base release.
    """
    m = PKG_VERSION_RE.match(filename)
    if m:
        ver_tuple = tuple(int(p) for p in m.group(1).split("."))
        rev = int(m.group(2)) if m.group(2) is not None else 1
        return (0, ver_tuple, rev, filename)
    parts = re.split(r"([0-9]+)", filename)
    key = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return (1, tuple(key), 0, filename)


def prune_package_files(files: Iterable[Path], keep_versions: int) -> list[Path]:
    """Return the subset of package files to keep (latest N per package family)."""
    if keep_versions < 1:
        raise ValueError("keep_versions must be >= 1")
    grouped: dict[str, list[Path]] = {}
    for path in files:
        grouped.setdefault(package_family_key(path.name), []).append(path)
    kept: list[Path] = []
    for family, items in sorted(grouped.items()):
        # Deduplicate by filename (first source wins so already-signed existing pool
        # packages are preserved instead of overwritten by unsigned release copies).
        by_name: dict[str, Path] = {}
        for item in items:
            by_name.setdefault(item.name, item)
        ordered = sorted(by_name.values(), key=lambda p: natural_version_key(p.name))
        kept.extend(ordered[-keep_versions:])
    return kept


def dereference_symlinks(root: Path) -> None:
    """Replace any symlinks under root with regular file copies (required for S3/R2)."""
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            target = path.resolve(strict=True)
            if not target.is_file():
                raise RepoBuildError(f"Symlink {path} does not point to a regular file: {target}")
            tmp = path.with_name(f".{path.name}.deref")
            shutil.copy2(target, tmp)
            path.unlink()
            tmp.rename(path)


def gpg_env(gnupghome: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GNUPGHOME"] = str(gnupghome)
    return env


def get_gpg_fingerprint(gnupghome: Path, key_id: str | None) -> str:
    cmd = ["gpg", "--batch", "--with-colons", "--list-secret-keys"]
    if key_id:
        cmd.append(key_id)
    proc = run(cmd, env=gpg_env(gnupghome), capture=True)
    for line in proc.stdout.splitlines():
        if line.startswith("fpr:"):
            fpr = line.split(":")[9]
            if fpr:
                return fpr
    raise RepoBuildError("No secret GPG signing key found in GNUPGHOME.")


def export_public_keys(
    gnupghome: Path,
    fingerprint: str,
    ascii_dest: Path,
    binary_dest: Path,
) -> bytes:
    env = gpg_env(gnupghome)
    ascii_dest.parent.mkdir(parents=True, exist_ok=True)
    binary_dest.parent.mkdir(parents=True, exist_ok=True)
    run(["gpg", "--batch", "--yes", "--armor", "--output", str(ascii_dest), "--export", fingerprint], env=env)
    run(["gpg", "--batch", "--yes", "--output", str(binary_dest), "--export", fingerprint], env=env)
    return binary_dest.read_bytes()


def export_secret_key_for_container(
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
    dest: Path,
) -> None:
    cmd = ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback"]
    if passphrase:
        cmd.extend(["--passphrase", passphrase])
    cmd.extend(["--output", str(dest), "--export-secret-keys", fingerprint])
    run(cmd, env=gpg_env(gnupghome))
    dest.chmod(0o600)


def gpg_sign_file(
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
    src: Path,
    dest: Path,
    *,
    armor: bool = False,
    clearsign: bool = False,
) -> None:
    cmd = ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--local-user", fingerprint]
    if passphrase:
        cmd.extend(["--passphrase", passphrase])
    cmd.extend(["--output", str(dest)])
    if clearsign:
        cmd.append("--clearsign")
    else:
        cmd.append("--detach-sign")
        if armor:
            cmd.append("--armor")
    cmd.append(str(src))
    run(cmd, env=gpg_env(gnupghome))


def paths_overlap(a: Path, b: Path) -> bool:
    """Return True if a and b are identical or one is an ancestor of the other."""
    ra = a.resolve()
    rb = b.resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


def gpg_verify_detached(gnupghome: Path, fingerprint: str, sig: Path, target: Path) -> bool:
    """Return True if detached signature `sig` validly verifies `target` using `fingerprint`."""
    if not sig.is_file():
        return False
    proc = subprocess.run(
        ["gpg", "--batch", "--status-fd", "1", "--verify", str(sig), str(target)],
        env=gpg_env(gnupghome),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return False
    return f"VALIDSIG {fingerprint}" in proc.stdout or f"GOODSIG " in proc.stdout


def build_pacman_repo(
    target_cfg: dict,
    pkg_files: list[Path],
    output_root: Path,
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
) -> None:
    repo_dir = output_root / target_cfg["repo_path"]
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)

    db_name = target_cfg["db_name"]
    print(f"==> [arch] Building signed pacman repo ({len(pkg_files)} package(s)) -> {repo_dir}")

    staged_pkgs: list[Path] = []
    for pkg in pkg_files:
        dest = repo_dir / pkg.name
        shutil.copy2(pkg, dest)
        sig = repo_dir / f"{pkg.name}.sig"
        existing_sig = pkg.with_name(f"{pkg.name}.sig")
        if gpg_verify_detached(gnupghome, fingerprint, existing_sig, dest):
            shutil.copy2(existing_sig, sig)
        else:
            gpg_sign_file(gnupghome, fingerprint, passphrase, dest, sig, armor=False)
        staged_pkgs.append(dest)

    used_host_repo_add = False
    if shutil.which("repo-add") and not passphrase:
        cmd = [
            "repo-add",
            "--sign",
            "--verify",
            "--key",
            fingerprint,
            str(repo_dir / f"{db_name}.db.tar.gz"),
            *[str(p) for p in staged_pkgs],
        ]
        run(cmd, env=gpg_env(gnupghome))
        used_host_repo_add = True

    if not used_host_repo_add:
        # Use Arch Linux container so repo-add works identically on Fedora, Ubuntu, and CI runners.
        with tempfile.TemporaryDirectory(prefix="monitorize-pacman-repo-") as tmp:
            tmp_path = Path(tmp)
            sec_key = tmp_path / "signing.key"
            export_secret_key_for_container(gnupghome, fingerprint, passphrase, sec_key)
            pass_file = tmp_path / "passphrase"
            pass_file.write_text(passphrase, encoding="utf-8")
            pass_file.chmod(0o600)

            pkg_args = " ".join(shlex.quote(f"/repo/{p.name}") for p in staged_pkgs)
            script = f"""
set -euo pipefail
export GNUPGHOME=/tmp/gnupg
mkdir -p "$GNUPGHOME" && chmod 700 "$GNUPGHOME"
cat > "$GNUPGHOME/gpg.conf" <<'EOF'
batch
yes
pinentry-mode loopback
EOF
if [[ -s /keys/passphrase ]]; then
    gpg --batch --pinentry-mode loopback --passphrase-file /keys/passphrase --import /keys/signing.key
    # Create a tiny wrapper for gpg so repo-add passes passphrase non-interactively
    mkdir -p /tmp/bin
    cat > /tmp/bin/gpg <<'WRAP'
#!/usr/bin/env bash
exec /usr/bin/gpg --batch --yes --pinentry-mode loopback --passphrase-file /keys/passphrase "$@"
WRAP
    chmod +x /tmp/bin/gpg
    export PATH="/tmp/bin:$PATH"
else
    gpg --batch --import /keys/signing.key
fi
echo "{fingerprint}:6:" | gpg --import-ownertrust
repo-add --sign --verify --key "{fingerprint}" "/repo/{db_name}.db.tar.gz" {pkg_args}
"""
            run([
                "podman", "run", "--rm", "--arch", "amd64", "--security-opt", "label=disable",
                "--volume", f"{repo_dir}:/repo:Z",
                "--volume", f"{tmp_path}:/keys:ro,Z",
                target_cfg["container_image"],
                "bash", "-c", script,
            ])

    dereference_symlinks(repo_dir)
    for required in (
        f"{db_name}.db",
        f"{db_name}.db.sig",
        f"{db_name}.db.tar.gz",
        f"{db_name}.db.tar.gz.sig",
        f"{db_name}.files",
        f"{db_name}.files.sig",
    ):
        if not (repo_dir / required).is_file():
            raise RepoBuildError(f"Missing expected pacman repo file: {repo_dir / required}")


def render_rpm_repo_file(config: dict, target_name: str, target_cfg: dict) -> str:
    base_url = config["base_url"].rstrip("/")
    repo_url = f"{base_url}/{target_cfg['repo_path'].strip('/')}/"
    key_url = f"{base_url}/{config['gpg']['ascii_key_path'].lstrip('/')}"
    lines = [
        "[monitorize]",
        f"name=Monitorize - {target_cfg['label']}",
        f"baseurl={repo_url}",
        "enabled=1",
        "gpgcheck=1",
        "repo_gpgcheck=1",
        f"gpgkey={key_url}",
    ]
    if target_name == "tumbleweed":
        lines.append("autorefresh=1")
    else:
        lines.append("metadata_expire=300")
    return "\n".join(lines) + "\n"


def build_rpm_repos_batch(
    config: dict,
    jobs: list[tuple[str, dict, list[Path]]],
    output_root: Path,
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
) -> None:
    """Sign RPMs and build repodata for one or more RPM targets in a single container run."""
    if not jobs:
        return

    staged_targets: list[tuple[str, Path]] = []
    for target_name, target_cfg, pkg_files in jobs:
        repo_dir = output_root / target_cfg["repo_path"]
        packages_dir = repo_dir / "packages"
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        packages_dir.mkdir(parents=True, exist_ok=True)

        repo_file = output_root / target_cfg["repo_file_path"]
        repo_file.parent.mkdir(parents=True, exist_ok=True)
        repo_file.write_text(render_rpm_repo_file(config, target_name, target_cfg), encoding="utf-8")

        print(f"==> [{target_name}] Building signed RPM repo ({len(pkg_files)} package(s)) -> {repo_dir}")
        ordered_names: list[str] = []
        for pkg in pkg_files:
            shutil.copy2(pkg, packages_dir / pkg.name)
            ordered_names.append(pkg.name)
        (repo_dir / ".pkg-order").write_text("\n".join(ordered_names) + ("\n" if ordered_names else ""), encoding="utf-8")
        staged_targets.append((target_name, repo_dir))

    with tempfile.TemporaryDirectory(prefix="monitorize-rpm-batch-") as tmp:
        tmp_path = Path(tmp)
        sec_key = tmp_path / "signing.key"
        export_secret_key_for_container(gnupghome, fingerprint, passphrase, sec_key)
        pass_file = tmp_path / "passphrase"
        pass_file.write_text(passphrase, encoding="utf-8")
        pass_file.chmod(0o600)

        rel_dirs = " ".join(
            shlex.quote(f"/out/{repo_dir.relative_to(output_root).as_posix()}")
            for _, repo_dir in staged_targets
        )

        # Run rpmsign + NEVRA dedup + createrepo_c in a single Fedora container invocation
        # so rpm-sign & createrepo_c are only installed once across all RPM targets.
        script = f"""
set -euo pipefail
shopt -s nullglob
if ! command -v rpmsign >/dev/null 2>&1 || ! command -v createrepo_c >/dev/null 2>&1; then
    dnf -y install --setopt=install_weak_deps=False rpm-sign createrepo_c gnupg2 python3
fi
export GNUPGHOME=/tmp/gnupg
mkdir -p "$GNUPGHOME" && chmod 700 "$GNUPGHOME"
printf 'allow-loopback-pinentry\\n' > "$GNUPGHOME/gpg-agent.conf"
chmod 600 "$GNUPGHOME/gpg-agent.conf"
if [[ -s /keys/passphrase ]]; then
    gpg --batch --pinentry-mode loopback --passphrase-file /keys/passphrase --import /keys/signing.key
    GPG_SIGN_EXTRA="--batch --pinentry-mode loopback --passphrase-file /keys/passphrase"
else
    gpg --batch --import /keys/signing.key
    GPG_SIGN_EXTRA="--batch --pinentry-mode loopback"
fi
gpg --batch --armor --export "{fingerprint}" > /tmp/pub.asc
rpm --import /tmp/pub.asc
KEYID_LOWER="$(printf '%s' "{fingerprint}" | tail -c 16 | tr 'A-F' 'a-f')"
cat > /root/.rpmmacros <<EOF
%_signature gpg
%_gpg_path /tmp/gnupg
%_gpg_name {fingerprint}
%_gpg_digest_algo sha256
%_gpg_sign_cmd_extra_args $GPG_SIGN_EXTRA
EOF
for repo in {rel_dirs}; do
    # Deduplicate RPMs with identical internal NEVRA (e.g. legacy Release: 0 rebuilds), keeping the newest filename.
    python3 - "$repo" <<'PYDEDUP'
import subprocess, sys
from pathlib import Path

repo = Path(sys.argv[1])
order_file = repo / ".pkg-order"
pkg_dir = repo / "packages"
names = [line.strip() for line in order_file.read_text(encoding="utf-8").splitlines() if line.strip()] if order_file.is_file() else []
if order_file.exists():
    order_file.unlink()
seen = {{}}
for name in names:
    p = pkg_dir / name
    if not p.is_file():
        continue
    nevra = subprocess.check_output(
        ["rpm", "-qp", "--nosignature", "--qf", "%{{NAME}}\\t%{{EPOCHNUM}}\\t%{{VERSION}}\\t%{{RELEASE}}\\t%{{ARCH}}", str(p)],
        text=True,
    ).strip()
    if nevra in seen:
        old = seen[nevra]
        print(f"    Removing duplicate NEVRA {{nevra}}: {{old.name}} (keeping {{p.name}})")
        old.unlink(missing_ok=True)
    seen[nevra] = p
PYDEDUP
    for rpm in "$repo"/packages/*.rpm; do
        # Preserve existing valid signatures from our key so published RPM bytes stay immutable
        # and never mismatch Cloudflare's immutable edge cache.
        sig_info="$(rpm -qp --qf '%{{SIGPGP:pgpsig}}\\n%{{SIGGPG:pgpsig}}\\n' "$rpm" 2>/dev/null || true)"
        if rpm -K "$rpm" >/dev/null 2>&1 && printf '%s' "$sig_info" | grep -qi "$KEYID_LOWER"; then
            echo "    Preserving existing valid signature on $(basename "$rpm")"
        else
            rpmsign --addsign "$rpm"
        fi
    done
    createrepo_c --no-database "$repo"
    if [[ -s /keys/passphrase ]]; then
        gpg --batch --yes --pinentry-mode loopback --passphrase-file /keys/passphrase \\
            --local-user "{fingerprint}" --output "$repo/repodata/repomd.xml.asc" --armor --detach-sign \\
            "$repo/repodata/repomd.xml"
    else
        gpg --batch --yes --pinentry-mode loopback \\
            --local-user "{fingerprint}" --output "$repo/repodata/repomd.xml.asc" --armor --detach-sign \\
            "$repo/repodata/repomd.xml"
    fi
done
"""
        run([
            "podman", "run", "--rm", "--arch", "amd64", "--security-opt", "label=disable",
            "--volume", f"{output_root}:/out:Z",
            "--volume", f"{tmp_path}:/keys:ro,Z",
            "registry.fedoraproject.org/fedora:44",
            "bash", "-c", script,
        ])

    for _, repo_dir in staged_targets:
        if not (repo_dir / "repodata/repomd.xml").is_file() or not (repo_dir / "repodata/repomd.xml.asc").is_file():
            raise RepoBuildError(f"Missing repodata/repomd.xml(.asc) in {repo_dir}")


def build_rpm_repo(
    config: dict,
    target_name: str,
    target_cfg: dict,
    pkg_files: list[Path],
    output_root: Path,
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
) -> None:
    build_rpm_repos_batch(
        config,
        [(target_name, target_cfg, pkg_files)],
        output_root,
        gnupghome,
        fingerprint,
        passphrase,
    )


def render_apt_sources_file(config: dict, target_cfg: dict) -> str:
    base_url = config["base_url"].rstrip("/")
    repo_url = f"{base_url}/{target_cfg['repo_path'].strip('/')}"
    return (
        "Types: deb\n"
        f"URIs: {repo_url}\n"
        f"Suites: {target_cfg['codename']}\n"
        "Components: main\n"
        "Architectures: amd64\n"
        "Signed-By: /etc/apt/keyrings/monitorize.gpg\n"
    )


def build_apt_repo(
    config: dict,
    target_name: str,
    target_cfg: dict,
    pkg_files: list[Path],
    output_root: Path,
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
) -> None:
    repo_dir = output_root / target_cfg["repo_path"]
    codename = target_cfg["codename"]
    pool_dir = repo_dir / "pool/main/m/monitorize"
    dists_dir = repo_dir / f"dists/{codename}"
    binary_dir = dists_dir / "main/binary-amd64"

    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    pool_dir.mkdir(parents=True, exist_ok=True)
    binary_dir.mkdir(parents=True, exist_ok=True)

    sources_file = output_root / target_cfg["sources_file_path"]
    sources_file.parent.mkdir(parents=True, exist_ok=True)
    sources_file.write_text(render_apt_sources_file(config, target_cfg), encoding="utf-8")

    print(f"==> [{target_name}] Building signed APT repo ({len(pkg_files)} package(s), suite={codename}) -> {repo_dir}")
    for pkg in pkg_files:
        shutil.copy2(pkg, pool_dir / pkg.name)

    script = f"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if ! command -v apt-ftparchive >/dev/null 2>&1; then
    apt-get update
    apt-get install -y --no-install-recommends apt-utils xz-utils gzip
fi
cd /repo
apt-ftparchive packages pool/main > dists/{codename}/main/binary-amd64/Packages
gzip -9knf dists/{codename}/main/binary-amd64/Packages
xz -9kf dists/{codename}/main/binary-amd64/Packages
mkdir -p dists/{codename}/main/binary-amd64/by-hash/SHA256
for idx in Packages Packages.gz Packages.xz; do
    sha="$(sha256sum "dists/{codename}/main/binary-amd64/$idx" | awk '{{print $1}}')"
    cp -f "dists/{codename}/main/binary-amd64/$idx" "dists/{codename}/main/binary-amd64/by-hash/SHA256/$sha"
done
apt-ftparchive \
    -o APT::FTPArchive::Release::Origin="Monitorize" \
    -o APT::FTPArchive::Release::Label="Monitorize ({target_cfg['label']})" \
    -o APT::FTPArchive::Release::Suite="{codename}" \
    -o APT::FTPArchive::Release::Codename="{codename}" \
    -o APT::FTPArchive::Release::Architectures="amd64" \
    -o APT::FTPArchive::Release::Components="main" \
    -o APT::FTPArchive::Release::Acquire-By-Hash="yes" \
    -o APT::FTPArchive::Release::Description="Official Monitorize APT repository" \
    release dists/{codename} > dists/{codename}/Release
"""
    if shutil.which("apt-ftparchive"):
        # Run natively on Ubuntu GitHub Actions runners (fast!)
        run([
            "bash", "-c",
            script.replace("cd /repo", f"cd {shlex.quote(str(repo_dir))}"),
        ])
    else:
        run([
            "podman", "run", "--rm", "--arch", "amd64", "--security-opt", "label=disable",
            "--volume", f"{repo_dir}:/repo:Z",
            "docker.io/library/debian:trixie",
            "bash", "-c", script,
        ])

    release_file = dists_dir / "Release"
    if not release_file.is_file():
        raise RepoBuildError(f"Missing Release file in {dists_dir}")
    gpg_sign_file(gnupghome, fingerprint, passphrase, release_file, dists_dir / "Release.gpg", armor=True)
    gpg_sign_file(gnupghome, fingerprint, passphrase, release_file, dists_dir / "InRelease", clearsign=True)


def render_flatpakrepo(config: dict, gpg_key_b64: str) -> str:
    base_url = config["base_url"].rstrip("/")
    fp = config["flatpak"]
    return (
        "[Flatpak Repo]\n"
        f"Title={config['title']}\n"
        f"Url={base_url}/{fp['repo_path'].strip('/')}\n"
        f"Homepage={config['homepage']}\n"
        "Comment=Official Monitorize Flatpak repository (full NVIDIA CUDA & desktop virtual display support)\n"
        f"GPGKey={gpg_key_b64}\n"
    )


def render_flatpakref(config: dict, gpg_key_b64: str) -> str:
    base_url = config["base_url"].rstrip("/")
    fp = config["flatpak"]
    return (
        "[Flatpak Ref]\n"
        f"Name={fp['app_id']}\n"
        f"Branch={fp['branch']}\n"
        "Title=Monitorize\n"
        "IsRuntime=false\n"
        f"Url={base_url}/{fp['repo_path'].strip('/')}\n"
        f"RuntimeRepo={fp['runtime_repo']}\n"
        "SuggestRemoteName=monitorize\n"
        f"GPGKey={gpg_key_b64}\n"
    )


OSTREE_SKELETON_DIRS = (
    "extensions",
    "objects",
    "refs/heads",
    "refs/mirrors",
    "refs/remotes",
    "state",
    "tmp/cache",
)


def ensure_ostree_skeleton(repo_dir: Path) -> None:
    """Recreate empty OSTree directories that object stores (R2/S3) do not preserve."""
    for rel in OSTREE_SKELETON_DIRS:
        (repo_dir / rel).mkdir(parents=True, exist_ok=True)


def build_flatpak_repo(
    config: dict,
    flatpak_bundle: Path | None,
    existing_ostree_repo: Path | None,
    output_root: Path,
    gnupghome: Path,
    fingerprint: str,
    passphrase: str,
    binary_gpg_key: bytes,
) -> None:
    fp = config["flatpak"]
    gpg_b64 = base64.b64encode(binary_gpg_key).decode("ascii")

    flatpakrepo_file = output_root / fp["flatpakrepo_path"]
    flatpakref_file = output_root / fp["flatpakref_path"]
    flatpakrepo_file.parent.mkdir(parents=True, exist_ok=True)
    flatpakrepo_file.write_text(render_flatpakrepo(config, gpg_b64), encoding="utf-8")
    flatpakref_file.write_text(render_flatpakref(config, gpg_b64), encoding="utf-8")

    repo_dir = output_root / fp["repo_path"]
    if existing_ostree_repo and existing_ostree_repo.is_dir() and existing_ostree_repo.resolve() != repo_dir.resolve():
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        shutil.copytree(existing_ostree_repo, repo_dir)

    if flatpak_bundle is None and not (repo_dir / "config").is_file():
        print("==> [flatpak] No .flatpak bundle or existing OSTree repo provided; wrote .flatpakrepo/.flatpakref only.")
        return

    if not shutil.which("flatpak") or not shutil.which("ostree"):
        raise RepoBuildError("flatpak and ostree commands are required to publish the Flatpak OSTree repository.")

    env = gpg_env(gnupghome)
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / "config").is_file():
        run(["ostree", "init", "--mode=archive", f"--repo={repo_dir}"], env=env)
    else:
        ensure_ostree_skeleton(repo_dir)

    # Note: flatpak/ostree uses libgpgme (which may invoke /usr/bin/gpg directly).
    # When a passphrase is set, create an isolated temporary GNUPGHOME copy with
    # pinentry-mode loopback + passphrase-file in gpg.conf AND a gpg wrapper in PATH.
    with tempfile.TemporaryDirectory(prefix="monitorize-flatpak-gpg-") as tmp:
        tmp_path = Path(tmp)
        effective_gnupghome = gnupghome
        try:
            if passphrase:
                effective_gnupghome = tmp_path / "gnupg"
                shutil.copytree(gnupghome, effective_gnupghome, ignore=shutil.ignore_patterns("S.*"))
                effective_gnupghome.chmod(0o700)
                pass_file = tmp_path / "passphrase"
                pass_file.write_text(passphrase, encoding="utf-8")
                pass_file.chmod(0o600)
                gpg_conf = effective_gnupghome / "gpg.conf"
                existing_conf = gpg_conf.read_text(encoding="utf-8") if gpg_conf.exists() else ""
                gpg_conf.write_text(
                    existing_conf.rstrip() + f"\nbatch\nyes\npinentry-mode loopback\npassphrase-file {pass_file}\n",
                    encoding="utf-8",
                )
                gpg_conf.chmod(0o600)
                gpg_agent_conf = effective_gnupghome / "gpg-agent.conf"
                existing_agent = gpg_agent_conf.read_text(encoding="utf-8") if gpg_agent_conf.exists() else ""
                if "allow-loopback-pinentry" not in existing_agent:
                    gpg_agent_conf.write_text(
                        existing_agent.rstrip() + "\nallow-loopback-pinentry\n",
                        encoding="utf-8",
                    )
                    gpg_agent_conf.chmod(0o600)
                gpg_bin = shutil.which("gpg") or "/usr/bin/gpg"
                wrapper = tmp_path / "gpg"
                wrapper.write_text(
                    f"#!/usr/bin/env bash\nexec {gpg_bin} --batch --yes --pinentry-mode loopback --passphrase-file {shlex.quote(str(pass_file))} \"$@\"\n",
                    encoding="utf-8",
                )
                wrapper.chmod(0o755)
                env["GNUPGHOME"] = str(effective_gnupghome)
                env["PATH"] = f"{tmp_path}:{env.get('PATH', '')}"

            if flatpak_bundle is not None:
                print(f"==> [flatpak] Importing signed bundle {flatpak_bundle.name} -> {repo_dir}")
                run([
                    "flatpak", "build-import-bundle",
                    "--update-appstream",
                    f"--gpg-homedir={effective_gnupghome}",
                    f"--gpg-sign={fingerprint}",
                    str(repo_dir),
                    str(flatpak_bundle),
                ], env=env)

            print(f"==> [flatpak] Updating OSTree summary & static deltas -> {repo_dir}")
            run([
                "flatpak", "build-update-repo",
                f"--title={config['title']}",
                f"--gpg-homedir={effective_gnupghome}",
                f"--gpg-sign={fingerprint}",
                "--generate-static-deltas",
                "--prune",
                "--prune-depth=2",
                str(repo_dir),
            ], env=env)
        finally:
            if passphrase and shutil.which("gpgconf"):
                subprocess.run(
                    ["gpgconf", "--homedir", str(effective_gnupghome), "--kill", "gpg-agent"],
                    check=False,
                    capture_output=True,
                )


def render_index_html(config: dict, fingerprint: str) -> str:
    base_url = config["base_url"].rstrip("/")
    title = html.escape(config["title"])
    homepage = html.escape(config["homepage"])
    fpr_spaced = " ".join(fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4))
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 820px; margin: 2.5rem auto; padding: 0 1.25rem; line-height: 1.6; color: #1f2328; }}
    code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; background: #f6f8fa; border-radius: 6px; }}
    code {{ padding: 0.15em 0.35em; }}
    pre {{ padding: 0.9rem 1rem; overflow-x: auto; }}
    a {{ color: #0969da; }}
    .box {{ border: 1px solid #d0d7de; border-radius: 8px; padding: 1rem 1.25rem; margin: 1rem 0; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  <p>Official GPG-signed native package and Flatpak repository for <a href="{homepage}">Project Monitorize</a> and <a href="https://github.com/vinnavannewton/monitorize-vkms">Monitorize VKMS</a> (with full NVIDIA CUDA zero-copy support).</p>

  <div class="box">
    <strong>Signing Key:</strong>
    <a href="{base_url}/monitorize.asc">monitorize.asc</a> (ASCII) &middot;
    <a href="{base_url}/monitorize.gpg">monitorize.gpg</a> (binary)<br>
    <strong>Fingerprint:</strong> <code>{html.escape(fpr_spaced)}</code>
  </div>

  <h2>Available Repositories</h2>
  <ul>
    <li><strong>Arch Linux / CachyOS (pacman):</strong> <code>{base_url}/arch/x86_64/</code></li>
    <li><strong>Fedora 44 (dnf):</strong> <a href="{base_url}/rpm/fedora-44/monitorize.repo">monitorize.repo</a></li>
    <li><strong>Fedora 45 (dnf):</strong> <a href="{base_url}/rpm/fedora-45/monitorize.repo">monitorize.repo</a></li>
    <li><strong>openSUSE Tumbleweed (zypper):</strong> <a href="{base_url}/rpm/opensuse-tumbleweed/monitorize.repo">monitorize.repo</a></li>
    <li><strong>Ubuntu 24.04 LTS (apt):</strong> <a href="{base_url}/apt/ubuntu-24.04/monitorize.sources">monitorize.sources</a></li>
    <li><strong>Ubuntu 26.04 LTS (apt):</strong> <a href="{base_url}/apt/ubuntu-26.04/monitorize.sources">monitorize.sources</a></li>
    <li><strong>Debian 13 Trixie (apt):</strong> <a href="{base_url}/apt/debian-13/monitorize.sources">monitorize.sources</a></li>
    <li><strong>Flatpak (universal / immutable / niche distros):</strong> <a href="{base_url}/flatpak/monitorize.flatpakrepo">monitorize.flatpakrepo</a> &middot; <a href="{base_url}/flatpak/com.vinnavan.monitorize.flatpakref">com.vinnavan.monitorize.flatpakref</a></li>
  </ul>

  <p>See the <a href="{homepage}/wiki">Monitorize Installation Wiki</a> for full setup instructions.</p>
</body>
</html>
"""


def collect_target_packages(
    target_name: str,
    target_cfg: dict,
    input_dirs: list[Path],
    existing_repo_root: Path | None,
    keep_versions: int,
) -> list[Path]:
    """Collect matching Monitorize + Monitorize-VKMS packages for a target, applying version retention."""
    fmt = target_cfg["format"]
    ext = {"pacman": ".pkg.tar.zst", "rpm": ".rpm", "apt": ".deb"}[fmt]

    # Map target_name -> expected distro token in Monitorize package filenames
    distro_tokens = {
        "arch": "-archlinux-x86_64.pkg.tar.zst",
        "fedora-44": "-fedora-44-x86_64.rpm",
        "fedora-45": "-fedora-45-x86_64.rpm",
        "tumbleweed": "-opensuse-tumbleweed-x86_64.rpm",
        "ubuntu-24.04": "-ubuntu-24.04-amd64.deb",
        "ubuntu-26.04": "-ubuntu-26.04-amd64.deb",
        "debian-trixie": "-debian-13-amd64.deb",
    }
    mon_suffix = distro_tokens[target_name]
    vkms_glob = target_cfg["vkms_asset_glob"]

    candidates: list[Path] = []

    # 1. Existing pool packages (so single-distro revisions retain other packages/versions)
    if existing_repo_root and existing_repo_root.is_dir():
        existing_sub = existing_repo_root / target_cfg["repo_path"]
        if existing_sub.is_dir():
            for path in existing_sub.rglob(f"*{ext}"):
                if path.is_file() and not path.name.endswith(".sig"):
                    candidates.append(path)

    # 2. Newly provided input directories
    for in_dir in input_dirs:
        if not in_dir.is_dir():
            continue
        for path in in_dir.rglob(f"*{ext}"):
            if not path.is_file() or path.name.endswith(".sig"):
                continue
            if path.name.startswith("monitorize-vkms"):
                if path.match(vkms_glob):
                    candidates.append(path)
            elif path.name.startswith("monitorize-") and path.name.endswith(mon_suffix):
                candidates.append(path)

    return prune_package_files(candidates, keep_versions)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to repo config.json")
    parser.add_argument("--output-dir", type=Path, required=True, help="Output directory for generated static repo")
    parser.add_argument(
        "--input-dir",
        type=Path,
        action="append",
        default=[],
        help="Directory containing native .pkg.tar.zst/.rpm/.deb packages (repeatable)",
    )
    parser.add_argument(
        "--existing-repo-dir",
        type=Path,
        default=None,
        help="Optional directory with previously synced R2 repository state to merge with",
    )
    parser.add_argument("--flatpak-bundle", type=Path, default=None, help="Optional .flatpak bundle to import into OSTree")
    parser.add_argument("--base-url", default=None, help="Override base_url from config.json (e.g. for local testing)")
    parser.add_argument("--gnupghome", type=Path, default=None, help="GNUPGHOME containing the signing secret key")
    parser.add_argument("--gpg-key-id", default=None, help="GPG key fingerprint/ID (default: first secret key)")
    parser.add_argument("--gpg-passphrase-env", default="REPO_GPG_PASSPHRASE", help="Env var holding GPG passphrase (if any)")
    parser.add_argument(
        "--targets",
        default="all",
        help="Comma-separated target names to build (default: all)",
    )
    parser.add_argument("--skip-flatpak", action="store_true", help="Skip building Flatpak OSTree repo")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.base_url:
        config["base_url"] = args.base_url.rstrip("/")

    gnupghome = (args.gnupghome or Path(os.environ.get("GNUPGHOME", Path.home() / ".gnupg"))).resolve()
    passphrase = os.environ.get(args.gpg_passphrase_env, "")
    fingerprint = get_gpg_fingerprint(gnupghome, args.gpg_key_id)
    print(f"==> Signing repository with GPG fingerprint: {fingerprint}")

    output_root = args.output_dir.resolve()
    if args.existing_repo_dir and paths_overlap(args.existing_repo_dir, output_root):
        raise RepoBuildError(
            "--existing-repo-dir and --output-dir must be distinct, non-overlapping directories."
        )
    output_root.mkdir(parents=True, exist_ok=True)

    # Preserve untouched targets from existing_repo_dir if building a subset
    selected_targets = (
        list(config["targets"].keys())
        if args.targets == "all"
        else [t.strip() for t in args.targets.split(",") if t.strip()]
    )
    for t in selected_targets:
        if t not in config["targets"]:
            raise RepoBuildError(f"Unknown target '{t}'. Valid targets: {', '.join(config['targets'])}")

    if args.existing_repo_dir and args.existing_repo_dir.is_dir():
        existing_root = args.existing_repo_dir.resolve()
        for name, cfg in config["targets"].items():
            if name not in selected_targets:
                src = existing_root / cfg["repo_path"]
                dst = output_root / cfg["repo_path"]
                if src.is_dir() and src.resolve() != dst.resolve():
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst)
                for cfg_key in ("repo_file_path", "sources_file_path"):
                    rel_cfg = cfg.get(cfg_key)
                    if rel_cfg:
                        src_file = existing_root / rel_cfg
                        dst_file = output_root / rel_cfg
                        if src_file.is_file() and src_file.resolve() != dst_file.resolve():
                            dst_file.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src_file, dst_file)
        if args.skip_flatpak:
            fp_src = existing_root / "flatpak"
            fp_dst = output_root / "flatpak"
            if fp_src.is_dir() and fp_src.resolve() != fp_dst.resolve():
                if fp_dst.exists():
                    shutil.rmtree(fp_dst)
                shutil.copytree(fp_src, fp_dst)

    binary_key = export_public_keys(
        gnupghome,
        fingerprint,
        output_root / config["gpg"]["ascii_key_path"],
        output_root / config["gpg"]["binary_key_path"],
    )

    keep_versions = int(config["retention"]["keep_versions_per_package"])

    rpm_jobs: list[tuple[str, dict, list[Path]]] = []
    for target_name in selected_targets:
        target_cfg = config["targets"][target_name]
        pkgs = collect_target_packages(
            target_name,
            target_cfg,
            [p.resolve() for p in args.input_dir],
            args.existing_repo_dir.resolve() if args.existing_repo_dir else None,
            keep_versions,
        )
        fmt = target_cfg["format"]
        if fmt == "pacman":
            build_pacman_repo(target_cfg, pkgs, output_root, gnupghome, fingerprint, passphrase)
        elif fmt == "rpm":
            rpm_jobs.append((target_name, target_cfg, pkgs))
        elif fmt == "apt":
            build_apt_repo(config, target_name, target_cfg, pkgs, output_root, gnupghome, fingerprint, passphrase)
        else:
            raise RepoBuildError(f"Unsupported repo format: {fmt}")

    if rpm_jobs:
        build_rpm_repos_batch(config, rpm_jobs, output_root, gnupghome, fingerprint, passphrase)

    if not args.skip_flatpak:
        existing_fp = (
            args.existing_repo_dir / config["flatpak"]["repo_path"]
            if args.existing_repo_dir
            else None
        )
        build_flatpak_repo(
            config,
            args.flatpak_bundle.resolve() if args.flatpak_bundle else None,
            existing_fp,
            output_root,
            gnupghome,
            fingerprint,
            passphrase,
            binary_key,
        )

    (output_root / "index.html").write_text(render_index_html(config, fingerprint), encoding="utf-8")

    # Write a machine-readable build manifest for auditing and atomic publish verification
    files_manifest = sorted(
        str(p.relative_to(output_root).as_posix())
        for p in output_root.rglob("*")
        if p.is_file()
    )
    (output_root / "repo-manifest.json").write_text(
        json.dumps(
            {
                "base_url": config["base_url"],
                "gpg_fingerprint": fingerprint,
                "targets_built": selected_targets,
                "file_count": len(files_manifest),
                "files": files_manifest,
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"==> Repository build complete ({len(files_manifest)} files) at {output_root}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RepoBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)

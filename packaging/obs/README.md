# Monitorize Open Build Service (OBS) Integration

This directory prepares Monitorize's native Linux packages for reproducible, source-based builds and signed repository hosting on the public openSUSE Build Service (`build.opensuse.org`).

Flatpak (`packaging/flatpak/`) and Nix (`flake.nix`, `nix/package.nix`) remain separate workflows.

## Verified Public OBS Targets

All targets in [`targets.json`](targets.json) and [`project-meta.xml.tmpl`](project-meta.xml.tmpl) map to standard `build.opensuse.org` repository identifiers:

| Monitorize target | OBS repository | Upstream OBS path | Format | Architecture | Rebuild policy |
| --- | --- | --- | --- | --- | --- |
| `arch` | `Arch_Extra` | `Arch:Extra/standard` | PKG | `x86_64` | `local` / `local` |
| `fedora-44` | `Fedora_44` | `Fedora:44/standard` | RPM | `x86_64` | `transitive` / `all` |
| `fedora-45` | `Fedora_45` | `Fedora:45/standard` | RPM | `x86_64` | `transitive` / `all` |
| `tumbleweed` | `openSUSE_Tumbleweed` | `openSUSE:Factory/snapshot` | RPM | `x86_64` | `local` / `local` |
| `ubuntu-24.04` | `xUbuntu_24.04` | `Ubuntu:24.04/universe` | DEB | `x86_64` | `transitive` / `all` |
| `ubuntu-26.04` | `xUbuntu_26.04` | `Ubuntu:26.04/universe` | DEB | `x86_64` | `transitive` / `all` |
| `debian-trixie` | `Debian_13` | `Debian:13/standard` | DEB | `x86_64` | `transitive` / `all` |

Rolling distributions (`Arch_Extra`, `openSUSE_Tumbleweed`) use `rebuild="local"` and `block="local"` so Monitorize rebuilds automatically when direct build dependencies change without triggering excessive rebuild storms on unrelated base-system churn.

## Hardware Acceleration: CUDA vs. NVENC on Public OBS

### Why Public OBS Builds Use `SUNSHINE_ENABLE_CUDA=OFF`
- Public `build.opensuse.org` workers have **no outbound internet access** during builds.
- NVIDIA's CUDA Toolkit installer (`~4.5 GiB`) is governed by the proprietary NVIDIA CUDA EULA and cannot be mirrored or redistributed inside public OBS source packages under OBS's source-only and non-free licensing policies.

### What Is Preserved vs. Different

| Capability | OBS Packages | GitHub Release Packages |
| --- | --- | --- |
| **NVIDIA NVENC hardware encoding** (`h264_nvenc`, `hevc_nvenc`, `av1_nvenc` via `libnvidia-encode.so.1`) | **Preserved** (built into FFmpeg via open-source `nv-codec-headers`) | **Preserved** |
| **CUDA zero-copy VRAM colorspace conversion & X11 NvFBC** (`cuda.cu`) | Omitted (`SUNSHINE_ENABLE_CUDA=OFF`) | **Included** (`SUNSHINE_ENABLE_CUDA=ON`) |
| **AMD/Intel VA-API & Vulkan** | **Preserved** | **Preserved** |
| **Wayland, KWin, Portal, KMS, X11** | **Preserved** | **Preserved** |
| **Static Boost linking** (`BOOST_USE_STATIC=ON`) | **Preserved** | **Preserved** |
| **Sunshine file capabilities, udev, systemd, Polkit, firewalld/UFW, optional VKMS** | **Preserved** | **Preserved** |

Users who specifically need CUDA-accelerated VRAM colorspace conversion or X11 NvFBC can continue downloading the full CUDA-enabled native packages from GitHub Releases.

## Offline & Reproducible Builds

OBS build workers run offline. [`prepare.sh`](prepare.sh) reuses Monitorize's canonical packaging recipes (`packaging/arch/PKGBUILD`, `packaging/rpm/monitorize.spec`, `packaging/tumbleweed/monitorize.spec`, `packaging/deb/*/debian/`) and stages a single unified multi-distro source set:

1. Deterministic `monitorize_<version>.orig.tar.gz` (with recursive `external/sunshine` submodules).
2. Deterministic `monitorize_<version>.orig-webui.tar.gz` containing the prebuilt static Sunshine Vite web UI (`assets/web`), applied via [`sunshine-prebuilt-webui.patch`](sunshine-prebuilt-webui.patch) so offline OBS workers never invoke `npm` or require Node 22 on Ubuntu 24.04.
3. SHA256-verified `monitorize_<version>.orig-ffmpeg.tar.gz` and `monitorize_<version>.orig-boost.tar.xz` (when `--fetch-sources` is passed; local cached copies are reused when checksums match).
4. Static-dependency `PKGBUILD` (`Arch_Extra`), unified `monitorize.spec` (`Fedora_44`, `Fedora_45`, `openSUSE_Tumbleweed`), and unified `3.0 (quilt)` `monitorize.dsc` + `monitorize_<version>-1.debian.tar.xz` (`xUbuntu_24.04`, `xUbuntu_26.04`, `Debian_13`).
5. `_constraints` (6 GiB RAM, 12 GiB disk) and `obs-manifest.json` provenance metadata.

## Staging-to-Stable Publication & Version Coordination

- **Staging project:** `<OBS_PROJECT>:testing` — receives automated or manual source syncs first.
- **Stable project:** `<OBS_PROJECT>` — only updated via explicit promotion (`./packaging/obs/sync.sh --project <OBS_PROJECT>:testing --promote <OBS_PROJECT>`) after staging builds succeed.
- **Version coordination:** GitHub Releases use `0.42-1`, `0.42-2` (tracked in [`packaging/revisions.json`](../revisions.json)); OBS automatically appends its own build counter (`.<CI_CNT>.<B_CNT>` for RPM/Arch, `+obs<B_CNT>` for DEB), preventing version conflicts and allowing clean package-manager upgrades from GitHub Release installs to OBS repositories.

## Initial Account Connection & Deployment (User Steps)

All repository-side files are complete and validated locally via `./packaging/obs/validate.sh`. To deploy to your OBS account:

1. **Install `osc`** on your workstation (e.g. `sudo dnf install osc`, `sudo pacman -S osc`, or `sudo apt install osc`).
2. **Authenticate once** with your `build.opensuse.org` account:
   ```bash
   osc -A https://api.opensuse.org whois
   ```
3. **Preview with dry-run** (no OBS changes):
   ```bash
   ./packaging/obs/bootstrap.sh --user <YOUR_OBS_USER> --project home:<YOUR_OBS_USER>:monitorize --dry-run
   ```
4. **Run the initial bootstrap** (creates both `:testing` and stable projects, applies `_meta` and `prjconf`, creates `monitorize`, and uploads sources to `:testing`):
   ```bash
   ./packaging/obs/bootstrap.sh --user <YOUR_OBS_USER> --project home:<YOUR_OBS_USER>:monitorize
   ```
5. **Verify builds on `build.opensuse.org`**, then promote to stable:
   ```bash
   ./packaging/obs/sync.sh \
     --project home:<YOUR_OBS_USER>:monitorize:testing \
     --promote home:<YOUR_OBS_USER>:monitorize
   ```
6. **Optional — Enable GitHub Actions OBS Sync (`.github/workflows/obs-sync.yml`):**
   - Add repository secrets: `OBS_USER` and `OBS_PASSWORD` (or an OBS API token).
   - Add repository variables: `OBS_STAGING_PROJECT=home:<YOUR_OBS_USER>:monitorize:testing`, `OBS_STABLE_PROJECT=home:<YOUR_OBS_USER>:monitorize`, and `MONITORIZE_OBS_ENABLED=true`.
   - Until `MONITORIZE_OBS_ENABLED=true` is set, `.github/workflows/obs-sync.yml` runs in credential-free dry-run/validation mode only.

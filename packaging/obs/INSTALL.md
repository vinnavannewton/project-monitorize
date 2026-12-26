# Installing Monitorize from Open Build Service (OBS) Repositories

Monitorize's signed Open Build Service repositories are published at:

- **Stable:** `https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/`
- **Testing:** `https://download.opensuse.org/repositories/home:/vinnavan:/monitorize:/testing/`

Public OBS builds preserve NVIDIA NVENC hardware encoding (`SUNSHINE_ENABLE_CUDA=OFF`), VA-API, Vulkan, Wayland, KWin, Portal, X11, KMS, and static Boost linking. Direct single-package downloads with full CUDA toolkit support remain available on the [GitHub Releases](https://github.com/vinnavannewton/project-monitorize/releases) page.

---

## Arch Linux (`Arch_Extra`)

### Step 1 — Add repository and signing key
```bash
curl -fsSL https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/Arch_Extra/x86_64/home_vinnavan_monitorize_Arch_Extra.key -o /tmp/monitorize-obs.key && \
  sudo pacman-key --add /tmp/monitorize-obs.key && \
  sudo pacman-key --lsign-key "$(gpg --show-keys --with-colons /tmp/monitorize-obs.key | awk -F: '$1 == "fpr" {print $10; exit}')" && \
  rm -f /tmp/monitorize-obs.key && \
  { grep -qxF '[home_vinnavan_monitorize_Arch_Extra]' /etc/pacman.conf || \
    printf '\n[home_vinnavan_monitorize_Arch_Extra]\nSigLevel = Required DatabaseOptional\nServer = https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/Arch_Extra/$arch\n' | sudo tee -a /etc/pacman.conf >/dev/null; }
```

### Step 2 — Install Monitorize
```bash
sudo pacman -Syu monitorize
```
Future updates arrive automatically with `sudo pacman -Syu`.

### Migrate from a GitHub Release `.pkg.tar.zst`
No manual uninstall is required; `sudo pacman -Syu` upgrades an existing manually installed `monitorize` package cleanly while preserving `~/.config/monitorize` and pairing data.

### Uninstall & remove repository
```bash
sudo pacman -Rns monitorize
```
Remove the `[home_vinnavan_monitorize_Arch_Extra]` stanza from `/etc/pacman.conf` and refresh with `sudo pacman -Sy`.

---

## Fedora 44 / Fedora 45 (`Fedora_44`, `Fedora_45`)

### Step 1 — Add repository
```bash
sudo dnf config-manager addrepo --overwrite --from-repofile="https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/Fedora_$(rpm -E %fedora)/home:vinnavan:monitorize.repo"
```

### Step 2 — Install Monitorize
```bash
sudo dnf install monitorize
```
DNF imports and verifies the repository GPG key on first install. Future updates arrive via `sudo dnf upgrade`.

### Migrate from a GitHub Release `.rpm`
Add the repository above and run `sudo dnf upgrade monitorize`.

### Uninstall & remove repository
```bash
sudo dnf remove monitorize
sudo rm -f /etc/yum.repos.d/home:vinnavan:monitorize.repo
```

---

## openSUSE Tumbleweed (`openSUSE_Tumbleweed`)

### Step 1 — Add repository and signing key
```bash
(sudo zypper lr home_vinnavan_monitorize >/dev/null 2>&1 || \
  sudo zypper addrepo --refresh https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/openSUSE_Tumbleweed/home:vinnavan:monitorize.repo) && \
  sudo zypper --gpg-auto-import-keys refresh home_vinnavan_monitorize
```

### Step 2 — Install Monitorize
```bash
sudo zypper install monitorize
```
Future updates arrive via `sudo zypper dup`.

### Migrate from a GitHub Release `.rpm`
Add the repository above and run `sudo zypper dup --allow-vendor-change`.

### Uninstall & remove repository
```bash
sudo zypper remove monitorize
sudo zypper removerepo home_vinnavan_monitorize
```

---

## Ubuntu 24.04 / 26.04 (`xUbuntu_24.04`, `xUbuntu_26.04`) and Debian 13 (`Debian_13`)

### Step 1 — Add repository and signing key (scoped `signed-by`)

For Ubuntu 24.04 / 26.04:
```bash
(set -eo pipefail; . /etc/os-release && \
  sudo install -d -m 0755 /etc/apt/keyrings && \
  curl -fsSL "https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/xUbuntu_${VERSION_ID}/Release.key" | sudo gpg --dearmor --yes -o /etc/apt/keyrings/monitorize-obs.gpg && \
  echo "deb [signed-by=/etc/apt/keyrings/monitorize-obs.gpg] https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/xUbuntu_${VERSION_ID}/ /" | sudo tee /etc/apt/sources.list.d/monitorize-obs.list >/dev/null)
```

For Debian 13:
```bash
(set -eo pipefail; \
  sudo install -d -m 0755 /etc/apt/keyrings && \
  curl -fsSL https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/Debian_13/Release.key | sudo gpg --dearmor --yes -o /etc/apt/keyrings/monitorize-obs.gpg && \
  echo "deb [signed-by=/etc/apt/keyrings/monitorize-obs.gpg] https://download.opensuse.org/repositories/home:/vinnavan:/monitorize/Debian_13/ /" | sudo tee /etc/apt/sources.list.d/monitorize-obs.list >/dev/null)
```

### Step 2 — Install Monitorize
```bash
sudo apt update && sudo apt install monitorize
```
Future updates arrive via `sudo apt update && sudo apt upgrade`.

### Migrate from a GitHub Release `.deb`
Add the repository above and run `sudo apt update && sudo apt install monitorize`. Because OBS Debian versions sort cleanly above or equal to GitHub Release versions, APT upgrades in place without removing `~/.config/monitorize`.

### Uninstall & remove repository
```bash
sudo apt purge monitorize
sudo rm -f /etc/apt/sources.list.d/monitorize-obs.list /etc/apt/keyrings/monitorize-obs.gpg
sudo apt update
```

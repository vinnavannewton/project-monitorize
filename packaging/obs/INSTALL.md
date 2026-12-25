# Installing Monitorize from Open Build Service (OBS) Repositories

> **Placeholder notice:** Replace `<OBS_PROJECT_PATH>` below with the published OBS repository path once initial OBS deployment is complete (for example, `home:/<OBS_USER>:/monitorize` for a personal project, where colons `:` in the OBS project name become `:/` in `download.opensuse.org` URLs).

Direct single-package downloads (with full CUDA toolkit support) remain available on the [GitHub Releases](https://github.com/vinnavannewton/project-monitorize/releases) page.

---

## Arch Linux (`Arch_Extra`)

### Add repository & trust key
1. Download and verify the OBS repository signing key:
   ```bash
   curl -fsSL "https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/Arch_Extra/x86_64/home_monitorize_Arch_Extra.key" \
     -o /tmp/monitorize-obs.key
   sudo pacman-key --add /tmp/monitorize-obs.key
   sudo pacman-key --lsign-key "$(gpg --show-keys --with-colons /tmp/monitorize-obs.key | awk -F: '$1 == "fpr" {print $10; exit}')"
   rm -f /tmp/monitorize-obs.key
   ```
2. Append the repository to `/etc/pacman.conf`:
   ```ini
   [monitorize]
   SigLevel = Required DatabaseOptional
   Server = https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/Arch_Extra/$arch
   ```

### Install & update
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
Remove the `[monitorize]` stanza from `/etc/pacman.conf` and refresh with `sudo pacman -Sy`.

---

## Fedora 44 / Fedora 45 (`Fedora_44`, `Fedora_45`)

Replace `<FEDORA_VER>` with `44` or `45`.

### Add repository & install
```bash
sudo dnf config-manager addrepo \
  --from-repofile="https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/Fedora_<FEDORA_VER>/<OBS_REPO_FILE>.repo"
sudo dnf install monitorize
```
DNF imports and verifies the repository GPG key on first install. Future updates arrive via `sudo dnf upgrade`.

### Migrate from a GitHub Release `.rpm`
Add the repository above and run `sudo dnf upgrade monitorize`.

### Uninstall & remove repository
```bash
sudo dnf remove monitorize
sudo rm -f /etc/yum.repos.d/*monitorize*.repo
```

---

## openSUSE Tumbleweed (`openSUSE_Tumbleweed`)

### Add repository & install
```bash
sudo zypper addrepo --refresh \
  "https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/openSUSE_Tumbleweed/<OBS_REPO_FILE>.repo"
sudo zypper --gpg-auto-import-keys refresh
sudo zypper install monitorize
```
Future updates arrive via `sudo zypper dup`.

### Migrate from a GitHub Release `.rpm`
Add the repository above and run `sudo zypper dup --allow-vendor-change`.

### Uninstall & remove repository
```bash
sudo zypper remove monitorize
sudo zypper removerepo "<OBS_REPO_ALIAS>"
```

---

## Ubuntu 24.04 / 26.04 (`xUbuntu_24.04`, `xUbuntu_26.04`) and Debian 13 (`Debian_13`)

Set `OBS_DISTRO` to `xUbuntu_24.04`, `xUbuntu_26.04`, or `Debian_13`.

### Add repository & trust signing key (scoped `signed-by`)
```bash
OBS_DISTRO="xUbuntu_24.04"   # or xUbuntu_26.04 / Debian_13
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL "https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/${OBS_DISTRO}/Release.key" \
  | gpg --dearmor | sudo tee /etc/apt/keyrings/monitorize-obs.gpg >/dev/null
echo "deb [signed-by=/etc/apt/keyrings/monitorize-obs.gpg] https://download.opensuse.org/repositories/<OBS_PROJECT_PATH>/${OBS_DISTRO}/ /" \
  | sudo tee /etc/apt/sources.list.d/monitorize-obs.list >/dev/null
sudo apt-get update
sudo apt-get install monitorize
```
Future updates arrive via `sudo apt-get update && sudo apt-get upgrade`.

### Migrate from a GitHub Release `.deb`
Add the repository above and run `sudo apt-get update && sudo apt-get install monitorize`. Because OBS Debian versions sort cleanly above or equal to GitHub Release versions, APT upgrades in place without removing `~/.config/monitorize`.

### Uninstall & remove repository
```bash
sudo apt-get purge monitorize
sudo rm -f /etc/apt/sources.list.d/monitorize-obs.list /etc/apt/keyrings/monitorize-obs.gpg
sudo apt-get update
```

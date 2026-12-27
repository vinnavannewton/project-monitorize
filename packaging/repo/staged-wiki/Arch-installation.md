## <img src="https://upload.wikimedia.org/wikipedia/commons/thumb/1/13/Arch_Linux_%22Crystal%22_icon.svg/330px-Arch_Linux_%22Crystal%22_icon.svg.png" height="28" alt="Arch Linux"> Arch Linux

## Index

- [Method 1: Install from the Monitorize repository (Recommended)](#method-1-install-from-the-monitorize-repository-recommended)

- [Method 2: Install from source](#method-2-install-from-source)

- [Remote login at boot (optional)](#remote-login-at-boot-optional)

## Method 1: Install from the Monitorize repository (Recommended)

Supports **Arch Linux** and **CachyOS** (`x86_64`) with automatic `pacman` updates and full NVIDIA CUDA support.

### Step 1 — Trust the Monitorize signing key

```bash
curl -fsSL https://repo.vinnavan.com/monitorize.asc | sudo pacman-key --add -
FPR="$(curl -fsSL https://repo.vinnavan.com/monitorize.asc | gpg --show-keys --with-colons | awk -F: '$1 == "fpr" { print $10; exit }')"
sudo pacman-key --lsign-key "${FPR}"
```

### Step 2 — Add the repository to `/etc/pacman.conf`

```bash
sudo tee -a /etc/pacman.conf >/dev/null <<'EOF'

[monitorize]
SigLevel = Required DatabaseRequired
Server = https://repo.vinnavan.com/arch/$arch
EOF
```

### Step 3 — Install Monitorize (and optional `monitorize-vkms`)

```bash
sudo pacman -Syu monitorize
# Optional: DKMS kernel virtual display driver for VKMS & login-screen remote login
sudo pacman -S --needed monitorize-vkms
```

<details>
<summary>Alternative: Direct package download (without repository)</summary>

Open the [latest Monitorize release](https://github.com/vinnavannewton/project-monitorize/releases/latest), download `monitorize-<version>-archlinux-x86_64.pkg.tar.zst`, and install with:

```bash
cd ~/Downloads
sudo pacman -U ./monitorize-[0-9]*-archlinux-x86_64.pkg.tar.zst
```

</details>

### Encoder drivers

AMD uses Mesa VA-API, Intel uses the Intel media VA-API driver, and NVIDIA requires its proprietary driver for NVENC. Monitorize can use Sunshine's software encoder when hardware encoding is unavailable.

## Desktop-specific setup

### KDE Plasma:

KDE support requires Plasma 6.7 and above

```bash
sudo pacman -S --needed kscreen
```

---

### GNOME:

GNOME support requires GNOME 50+

No extra packages needed. However, you **must** disable Mutter hardware cursor rendering so the cursor is visible on the virtual monitor stream.

Open `/etc/environment` and add this line at the bottom:

```bash
MUTTER_DEBUG_DISABLE_HW_CURSORS=1
```

Log out and back in for the change to take effect.

---

### Hyprland:

```bash
sudo pacman -S --needed \
  xdg-desktop-portal \
  xdg-desktop-portal-hyprland \
  xdg-desktop-portal-gtk
```

---

## Method 2: Install from source

### Step 1 — Install Core Dependencies:

```bash
sudo pacman -S --needed \
  base-devel \
  cmake \
  gcc \
  npm \
  pkgconf \
  git \
  less \
  openssl \
  opus \
  pipewire \
  glib2 \
  wayland \
  wayland-protocols \
  wlr-randr \
  xorg-xrandr \
  mesa \
  libdrm \
  libva \
  libva-utils \
  libvdpau \
  libpulse \
  libcap \
  libevdev \
  curl \
  miniupnpc \
  boost \
  numactl \
  glslang \
  vulkan-icd-loader \
  libx11 \
  libxcb \
  libxfixes \
  libxrandr \
  libxtst \
  libxi \
  wireplumber \
  python \
  python-jinja \
  python-dbus \
  python-gobject \
  python-pip \
  python-virtualenv \
  python-pyqt6 \
  qt6-declarative \
  qt6-svg \
  qt6-wayland \
  avahi
```

### Step 2 — Input Permission:

```bash
sudo groupadd -f monitorize-input
sudo usermod -aG monitorize-input "$USER"
echo 'KERNEL=="uinput", MODE="0660", GROUP="monitorize-input"' | sudo tee /etc/udev/rules.d/99-monitorize-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo modprobe uinput
echo uinput | sudo tee /etc/modules-load.d/uinput.conf
```

Log out and back in or reboot for group change to take effect.

After logging back in, verify access:

```bash
id -nG | tr ' ' '\n' | grep -Fx monitorize-input
test "$(stat -c %G /dev/uinput)" = monitorize-input
test -r /dev/uinput && test -w /dev/uinput && echo "uinput ready"
```

### Step 3 — Prevent Firewall Blocking Sunshine:

Arch does not enable a firewall by default. If you use UFW, allow Sunshine so Moonlight clients can discover and connect to the desktop:

```bash
# Local Network mDNS Discovery (Avahi / Moonlight)
sudo ufw allow 5353/udp

# Sunshine Backend — Primary Display (Instance 1)
sudo ufw allow 47984/tcp
sudo ufw allow 47989/tcp
sudo ufw allow 47990/tcp
sudo ufw allow 48010/tcp
sudo ufw allow 47998:48010/udp

# Sunshine Backend — Secondary Display (Instance 2)
sudo ufw allow 49084/tcp
sudo ufw allow 49089/tcp
sudo ufw allow 49090/tcp
sudo ufw allow 49110/tcp
sudo ufw allow 49098:49110/udp

# Enable and start Avahi for local network mDNS discovery
sudo systemctl enable --now avahi-daemon
```

### Step 4 — Desktop-Specific (Arch)

### KDE Plasma:

KDE support requires Plasma 6.7 and above

```bash
sudo pacman -S --needed kscreen
```

---

### GNOME:

GNOME support requires GNOME 50+

No extra packages needed. However, you **must** disable Mutter hardware cursor rendering so the cursor is visible on the virtual monitor stream.

Open `/etc/environment` and add this line at the bottom:

```bash
MUTTER_DEBUG_DISABLE_HW_CURSORS=1
```

Log out and back in for the change to take effect.

---

### Hyprland:

```bash
sudo pacman -S --needed \
  xdg-desktop-portal \
  xdg-desktop-portal-hyprland \
  xdg-desktop-portal-gtk
```

---

### Remote login at boot (optional)

Install [Monitorize VKMS 0.3.0+](https://github.com/vinnavannewton/monitorize-vkms#prerequisites) first, following its prerequisites and installation steps.

Complete the Monitorize installation below, then disable **Start at boot** if already enabled and quit Monitorize, including its tray icon. Run from your `project-monitorize` folder:

```bash
sudo systemctl stop monitorize-vkms.service

monitorize_stage="/tmp/monitorize-remote-login-$(date +%s)"

python3 scripts/stage-remote-login.py \
  --output "$monitorize_stage" \
  --sunshine "$PWD/external/sunshine/build/sunshine" \
  --assets "$PWD/external/sunshine/build/assets"

sudo python3 scripts/install-remote-login-assets.py --stage "$monitorize_stage"
```

Open Monitorize. Select **VKMS** and **KMS** or **Monitorize Auto** capture. In **Settings → General**, enable **Start Monitorize after login → Start at boot** and authorize setup. Reboot to test login-screen streaming.

GDM and SDDM support is experimental.

## 🚀 Installation:

Monitorize supports Plasma 6.7+, GNOME 50+, and Hyprland. The installer can run on other desktops, but virtual-display streaming is not supported there.

Clone the `main` branch and its bundled Sunshine backend:

```bash
git clone https://github.com/vinnavannewton/project-monitorize.git
cd project-monitorize
cd linux/scripts
chmod +x install.sh
./install.sh
```

> **Keep the clone:** the launcher and virtual environment point into this folder. Moving or deleting `project-monitorize` breaks the installed app. Run `linux/scripts/install.sh remove` before deleting it.

### Update an existing installation

```bash
cd project-monitorize
git pull --ff-only
git submodule update --init --recursive
cd linux/scripts
./install.sh
```

### Encoder drivers

AMD uses Mesa VA-API, Intel uses the Intel media VA-API driver, and NVIDIA requires its proprietary driver for NVENC. Monitorize can use Sunshine's software encoder when hardware encoding is unavailable.

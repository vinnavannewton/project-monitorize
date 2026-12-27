## <img src="https://upload.wikimedia.org/wikipedia/commons/thumb/4/41/Fedora_icon_(2021).svg/960px-Fedora_icon_(2021).svg.png" height="28" alt="Fedora"> Fedora

Monitorize supports Fedora 44 x86_64 with KDE Plasma 6.7+, GNOME 50+, or a
supported Hyprland session.

## Index

- [Method 1: Install from the Monitorize repository (Recommended)](#method-1-install-from-the-monitorize-repository-recommended)

- [Method 2: Install from source](#method-2-install-from-source)

- [Remote login at boot (optional)](#remote-login-at-boot-optional)

## Method 1: Install from the Monitorize repository (Recommended)

Supports **Fedora 44** and **Fedora 45** (`x86_64`) with automatic `dnf` updates and full NVIDIA CUDA support.

### Step 1 — Add the Monitorize repository

For **Fedora 45**:

```bash
sudo curl -fsSL https://repo.vinnavan.com/rpm/fedora-45/monitorize.repo -o /etc/yum.repos.d/monitorize.repo
```

For **Fedora 44**:

```bash
sudo curl -fsSL https://repo.vinnavan.com/rpm/fedora-44/monitorize.repo -o /etc/yum.repos.d/monitorize.repo
```

### Step 2 — Install Monitorize (and optional `monitorize-vkms`)

```bash
sudo dnf install monitorize
# Optional: DKMS kernel virtual display driver for VKMS & login-screen remote login
sudo dnf install monitorize-vkms kernel-devel
```

<details>
<summary>Alternative: Direct RPM download (without repository)</summary>

Open the [latest Monitorize release](https://github.com/vinnavannewton/project-monitorize/releases/latest), download the matching `monitorize-<version>-fedora-<release>-x86_64.rpm`, and install with:

```bash
cd ~/Downloads
sudo dnf install ./monitorize-[0-9]*-fedora-*-x86_64.rpm
```

</details>

## Encoder drivers

Make sure encoders are properly installed in your system, AMD uses Mesa VA-API, Intel uses the Intel media VA-API driver, and NVIDIA
requires its proprietary driver for NVENC. Software encoding is available as a slower fallback.

## Desktop-specific setup

### KDE Plasma 6.7+

```bash
sudo dnf install -y kscreen
```

### GNOME 50+

Disable Mutter hardware cursor rendering so the cursor remains visible in the
virtual-monitor stream:

```bash
sudo sh -c 'touch /etc/environment &&
  sed -i "/^MUTTER_DEBUG_DISABLE_HW_CURSORS=/d" /etc/environment &&
  printf "%s\n" "MUTTER_DEBUG_DISABLE_HW_CURSORS=1" >> /etc/environment'
```

### Hyprland

```bash
sudo dnf install -y \
  xdg-desktop-portal-hyprland \
  xdg-desktop-portal-gtk
```

## Method 2: Install from source

### Step 1 — Enable RPM Fusion

```bash
bash -c 'sudo dnf install -y https://download1.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm'
```

### Step 2 — Install build dependencies

```bash
sudo dnf install -y --skip-unavailable \
  git \
  less \
  patch \
  cmake \
  gcc \
  gcc-c++ \
  nodejs \
  npm \
  pkgconf-pkg-config \
  openssl \
  openssl-devel \
  opus-devel \
  pipewire-devel \
  glib2-devel \
  wayland-devel \
  wayland-utils \
  wayland-protocols-devel \
  wlr-randr \
  xrandr \
  mesa-libgbm-devel \
  libdrm-devel \
  libva-devel \
  libva-utils \
  libvdpau-devel \
  pulseaudio-libs-devel \
  libcap-devel \
  libevdev-devel \
  libcurl-devel \
  miniupnpc-devel \
  boost-devel \
  numactl-devel \
  glslang \
  vulkan-loader-devel \
  libX11-devel \
  libxcb-devel \
  libXfixes-devel \
  libXrandr-devel \
  libXtst-devel \
  libXi-devel \
  pipewire \
  python3 \
  python3-jinja2 \
  python3-dbus \
  python3-gobject \
  python3-devel \
  python3-pip \
  python3-virtualenv \
  python3-pyqt6 \
  qt6-qtdeclarative \
  qt6-qtquickcontrols2 \
  qt6-qtsvg \
  qt6-qtwayland \
  avahi
```

### Step 3 — Configure input permission

```bash
sudo groupadd -f monitorize-input
sudo usermod -aG monitorize-input "$USER"
echo 'KERNEL=="uinput", MODE="0660", GROUP="monitorize-input"' | sudo tee /etc/udev/rules.d/99-monitorize-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo modprobe uinput
echo uinput | sudo tee /etc/modules-load.d/uinput.conf
```

### Step 4 — Configure firewalld

If you use firewalld, allow mDNS and both Sunshine instances:

```bash
sudo firewall-cmd --permanent --add-service=mdns

sudo firewall-cmd --permanent --add-port=47984/tcp
sudo firewall-cmd --permanent --add-port=47989/tcp
sudo firewall-cmd --permanent --add-port=47990/tcp
sudo firewall-cmd --permanent --add-port=48010/tcp
sudo firewall-cmd --permanent --add-port=47998-48010/udp

sudo firewall-cmd --permanent --add-port=49084/tcp
sudo firewall-cmd --permanent --add-port=49089/tcp
sudo firewall-cmd --permanent --add-port=49090/tcp
sudo firewall-cmd --permanent --add-port=49110/tcp
sudo firewall-cmd --permanent --add-port=49098-49110/udp

sudo firewall-cmd --reload
```

### Step 5 — Desktop-Specific (Fedora)

### KDE Plasma 6.7+

```bash
sudo dnf install -y kscreen
```

---

### GNOME 50+

Disable Mutter hardware cursor rendering so the cursor remains visible in the
virtual-monitor stream:

```bash
sudo sh -c 'touch /etc/environment &&
  sed -i "/^MUTTER_DEBUG_DISABLE_HW_CURSORS=/d" /etc/environment &&
  printf "%s\n" "MUTTER_DEBUG_DISABLE_HW_CURSORS=1" >> /etc/environment'
```

---

### Hyprland

```bash
sudo dnf install -y \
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

### Step 6 — Clone and install

```bash
git clone https://github.com/vinnavannewton/project-monitorize.git
cd project-monitorize
cd linux/scripts
chmod +x install.sh
./install.sh
```

> **Keep the clone:** the launcher and virtual environment point into this
> folder. Moving or deleting `project-monitorize` breaks the source
> installation. Run `linux/scripts/install.sh remove` before deleting it.

Restart after installation, then verify input access:

```bash
reboot
```

```bash
test -r /dev/uinput && test -w /dev/uinput && echo "uinput ready"
```

### Update a source installation

```bash
cd project-monitorize
git pull --ff-only
git submodule update --init --recursive
cd linux/scripts
./install.sh
```

## Encoder drivers

Make sure encoders are properly installed in your system, AMD uses Mesa VA-API, Intel uses the Intel media VA-API driver, and NVIDIA
requires its proprietary driver for NVENC. Software encoding is available as a slower fallback.

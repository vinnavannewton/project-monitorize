## Ubuntu (APT)

Monitorize supports **Ubuntu 26.04 AMD64** with KDE Plasma 6.7+, GNOME 50+, or
a supported Hyprland session.

## Index

- [Method 1: Install from the Monitorize APT repository (Recommended)](#method-1-install-from-the-monitorize-apt-repository-recommended)

- [Method 2: Install from source](#method-2-install-from-source)

- [Remote login at boot (optional)](#remote-login-at-boot-optional)

## Method 1: Install from the Monitorize APT repository (Recommended)

Supports **Ubuntu 26.04 LTS**, **Ubuntu 24.04 LTS**, and **Debian 13 Trixie** (`amd64`) with GPG-signed automatic `apt` updates and full NVIDIA CUDA support.

### Step 1 — Install the Monitorize signing key

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://repo.vinnavan.com/monitorize.gpg | sudo tee /etc/apt/keyrings/monitorize.gpg >/dev/null
```

### Step 2 — Add the APT repository for your release

For **Ubuntu 26.04 LTS**:

```bash
sudo curl -fsSL https://repo.vinnavan.com/apt/ubuntu-26.04/monitorize.sources -o /etc/apt/sources.list.d/monitorize.sources
```

For **Ubuntu 24.04 LTS**:

```bash
sudo curl -fsSL https://repo.vinnavan.com/apt/ubuntu-24.04/monitorize.sources -o /etc/apt/sources.list.d/monitorize.sources
```

For **Debian 13 (Trixie)** *(currently provides `monitorize-vkms`; native `monitorize` Debian 13 CD builds are paused)*:

```bash
sudo curl -fsSL https://repo.vinnavan.com/apt/debian-13/monitorize.sources -o /etc/apt/sources.list.d/monitorize.sources
```

### Step 3 — Install Monitorize (and optional `monitorize-vkms`)

```bash
sudo apt update
sudo apt install monitorize
# Optional: DKMS kernel virtual display driver for VKMS & login-screen remote login
sudo apt install monitorize-vkms
```

<details>
<summary>Alternative: Direct DEB download (without repository)</summary>

Open the [latest Monitorize release](https://github.com/vinnavannewton/project-monitorize/releases/latest), download the matching `.deb`, and install with:

```bash
cd ~/Downloads
sudo apt install ./monitorize-[0-9]*-ubuntu-26.04-amd64.deb
```

</details>

## Encoder drivers

Make sure an encoder is available: AMD uses Mesa VA-API, Intel uses the Intel
media VA-API driver, and NVIDIA requires its proprietary driver for NVENC.
Software encoding is available as a slower fallback.

## Desktop-specific setup

### KDE Plasma 6.7+

```bash
sudo apt install -y kscreen
```

### GNOME 50+

Disable Mutter hardware cursor rendering so the cursor remains visible in the
virtual-monitor stream:

```bash
sudo sh -c 'touch /etc/environment &&
  sed -i "/^MUTTER_DEBUG_DISABLE_HW_CURSORS=/d" /etc/environment &&
  printf "%s\\n" "MUTTER_DEBUG_DISABLE_HW_CURSORS=1" >> /etc/environment'
```

### Hyprland

```bash
sudo apt install -y \
  xdg-desktop-portal \
  xdg-desktop-portal-hyprland \
  xdg-desktop-portal-gtk
```

###

## Method 2: Install from source

### Step 1 — Install Core Dependencies:

```bash
sudo apt install -y \
  build-essential \
  gcc-14 \
  g++-14 \
  cmake \
  nodejs \
  npm \
  pkg-config \
  git \
  less \
  libssl-dev \
  libopus-dev \
  libpipewire-0.3-dev \
  libglib2.0-dev \
  libwayland-dev \
  wayland-protocols \
  wlr-randr \
  x11-xserver-utils \
  libgbm-dev \
  libdrm-dev \
  libva-dev \
  vainfo \
  libvdpau-dev \
  libpulse-dev \
  libcap-dev \
  libcap2-bin \
  libevdev-dev \
  openssl \
  libcurl4-openssl-dev \
  libminiupnpc-dev \
  libboost-all-dev \
  libnuma-dev \
  glslang-tools \
  libvulkan-dev \
  libx11-dev \
  libxcb1-dev \
  libxcb-shm0-dev \
  libxcb-xfixes0-dev \
  libxfixes-dev \
  libxrandr-dev \
  libxtst-dev \
  libxi-dev \
  python3-jinja2 \
  intel-media-va-driver \
  mesa-va-drivers \
  pipewire \
  wireplumber \
  python3-dbus \
  python3-gi \
  python3-dev \
  python3-pip \
  python3-venv \
  python3-pyqt6 \
  python3-pyqt6.qtquick \
  libqt6svg6 \
  qt6-svg-plugins \
  libqt6waylandclient6 \
  qml6-module-qtquick \
  qml6-module-qtquick-controls \
  qml6-module-qtquick-layouts \
  qml6-module-qtquick-window \
  qml6-module-qtquick-templates \
  qml6-module-qtqml-workerscript \
  qt6-base-dev \
  qt6-wayland \
  libxkbcommon0 \
  psmisc \
  avahi-daemon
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
test -r /dev/uinput && test -w /dev/uinput && echo "uinput ready"
```

### Step 3 — Prevent Firewall Blocking Sunshine:

If UFW is enabled, allow Sunshine so Moonlight clients can discover and connect to the desktop:

```bash
# Local Network mDNS Discovery (Avahi / Moonlight)
sudo ufw allow 5353/udp

# Sunshine Backend — Virtual Display 1(Instance 1)
sudo ufw allow 47984/tcp
sudo ufw allow 47989/tcp
sudo ufw allow 47990/tcp
sudo ufw allow 48010/tcp
sudo ufw allow 47998:48010/udp

# optional Sunshine Backend — Virtual Display 2 (Instance 2)
sudo ufw allow 49084/tcp
sudo ufw allow 49089/tcp
sudo ufw allow 49090/tcp
sudo ufw allow 49110/tcp
sudo ufw allow 49098:49110/udp
```

### Step 4 — Desktop-Specific (Ubuntu)

### KDE Plasma:

Monitorize supports **KDE Plasma 6.7+**. Stock Kubuntu 26.04 ships Plasma 6.6,
so it is not supported yet. A future Ubuntu or Kubuntu release that ships
Plasma 6.7 or newer is supported by this requirement.

```bash
sudo apt install -y kscreen
```

---

### GNOME 50+

Disable Mutter hardware cursor rendering so the cursor remains visible in the
virtual-monitor stream:

```bash
sudo sh -c 'touch /etc/environment &&
  sed -i "/^MUTTER_DEBUG_DISABLE_HW_CURSORS=/d" /etc/environment &&
  printf "%s\\n" "MUTTER_DEBUG_DISABLE_HW_CURSORS=1" >> /etc/environment'
```

Then logout and back in.

---

### Hyprland:

```bash
sudo apt install -y \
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

### Step 5 — Clone and install

Clone the `main` branch and its bundled Sunshine backend:

```bash
git clone https://github.com/vinnavannewton/project-monitorize.git
cd project-monitorize
cd linux/scripts
chmod +x install.sh
./install.sh
```

> **Keep the clone:** the launcher and virtual environment point into this folder. Moving or deleting `project-monitorize` breaks the installed app. Run `linux/scripts/install.sh remove` before deleting it.

### To update an existing installation

```bash
cd project-monitorize
git pull --ff-only
git submodule update --init --recursive
cd linux/scripts
./install.sh
```

## Encoder drivers

Make sure an encoder is available: AMD uses Mesa VA-API, Intel uses the Intel
media VA-API driver, and NVIDIA requires its proprietary driver for NVENC.
Software encoding is available as a slower fallback.

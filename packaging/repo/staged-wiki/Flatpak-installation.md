## Flatpak (Universal / Immutable Distributions)

Monitorize publishes a self-hosted, GPG-signed Flatpak repository at `https://repo.vinnavan.com/flatpak/` with full NVIDIA CUDA/NVENC, VA-API, and desktop virtual display support.

### Install from the Monitorize Flatpak repository (Recommended)

```bash
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak remote-add --user --if-not-exists monitorize https://repo.vinnavan.com/flatpak/monitorize.flatpakrepo
flatpak install --user monitorize com.vinnavan.monitorize
```

Or install directly with the `.flatpakref` file:

```bash
flatpak install --user https://repo.vinnavan.com/flatpak/com.vinnavan.monitorize.flatpakref
```

Run Monitorize:

```bash
flatpak run com.vinnavan.monitorize
```

Update later with:

```bash
flatpak update --user com.vinnavan.monitorize
```

### System Setup & Optional Host Features

Use Monitorize's **System Setup** screen inside the app for controller input (`uinput`), firewall access, and the optional host KMS capture bridge.

- **Traditional (mutable) distros:** You can optionally install `monitorize-vkms` separately on the host for VKMS virtual displays and login-screen remote login.
- **Removing the optional KMS bridge:** Stop streaming and run `flatpak run com.vinnavan.monitorize setup --remove-kms-bridge` before uninstalling.

### Limitations on Immutable Distributions

On immutable distributions (such as Bazzite, Fedora Silverblue/Kinoite, and SteamOS):

- **Flatpak only:** You can only install the Flatpak build from Monitorize's repository; native host packages and the `monitorize-vkms` DKMS kernel module cannot be installed normally.
- **No login-screen virtual display:** Pre-login / start-screen virtual display creation is unavailable without `monitorize-vkms`.
- **Portal pop-ups on KDE Plasma and Hyprland:** Seamless virtual display creation is not possible under Flatpak on KDE and Hyprland — both display an XDG Desktop Portal permission pop-up. Although portal restore tokens can remember approval, tokens periodically refresh or expire, which breaks unattended remote setups.
- **Recommended use:** Suitable for normal interactive desktop use (approving the prompt when needed), but not suitable for a proper unattended remote-access setup.

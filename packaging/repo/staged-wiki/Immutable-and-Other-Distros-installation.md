## Immutable / Other Distributions (Flatpak)

Use the self-hosted, GPG-signed Monitorize Flatpak repository at `https://repo.vinnavan.com/flatpak/` on immutable distributions (such as Bazzite, Fedora Silverblue/Kinoite, Aurora, and SteamOS) and any other Linux distribution without a dedicated native package (such as Solus, Void, or Gentoo).

The Flatpak bundles Monitorize together with its Sunshine streaming engine (including full NVIDIA CUDA/NVENC, VA-API, and compositor-native virtual display support).

## Install from the Monitorize Flatpak repository (Recommended)

### Step 1 — Add the Monitorize Flatpak repository

```bash
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak remote-add --user --if-not-exists monitorize https://repo.vinnavan.com/flatpak/monitorize.flatpakrepo
```

### Step 2 — Install and run Monitorize

```bash
flatpak install --user monitorize com.vinnavan.monitorize
flatpak run com.vinnavan.monitorize
```

Or install directly with the `.flatpakref` file:

```bash
flatpak install --user https://repo.vinnavan.com/flatpak/com.vinnavan.monitorize.flatpakref
```

Update later with:

```bash
flatpak update --user com.vinnavan.monitorize
```

## System Setup & Optional Host Features

- Open Monitorize's **System Setup** screen inside the app to configure controller input (`uinput`), firewall access, and the optional host KMS capture bridge.
- Desktop-native virtual displays use the compositor directly.
- **Mutable (non-immutable) distributions only:**
  - If you want VKMS virtual displays, install [monitorize-vkms](https://github.com/vinnavannewton/monitorize-vkms) separately on the host.
  - Streaming from the login screen requires separate [Remote Login host support](https://github.com/vinnavannewton/project-monitorize/blob/main/packaging/remote-login/README.md#flatpak-host-support).
- **Before uninstalling:** If you enabled the optional KMS bridge, stop streaming and run:
  ```bash
  flatpak run com.vinnavan.monitorize setup --remove-kms-bridge
  ```

## Limitations on Immutable Distributions

On immutable distributions (such as Bazzite, Fedora Silverblue/Kinoite, and SteamOS):

- **Flatpak only:** You can only install the Flatpak build from Monitorize's repository; native host packages and the `monitorize-vkms` DKMS kernel module cannot be installed normally.
- **No login-screen virtual display:** Pre-login / start-screen virtual display streaming is unavailable without `monitorize-vkms`.
- **Portal pop-ups on KDE Plasma and Hyprland:** Seamless virtual display creation is not possible under Flatpak on KDE and Hyprland — both show an XDG Desktop Portal permission pop-up. Although portal restore tokens can remember approval, tokens periodically refresh or expire, which breaks unattended remote setups.
- **Recommended use:** Suitable for normal interactive desktop use (where you can approve a prompt if it reappears), but not suitable for a proper unattended remote-access setup.

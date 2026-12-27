<div align="center">
  <img src="linux/monitorize/assets/monitorize_desktop_logo.png" alt="Monitorize logo" width="160" />
  <h1>Monitorize</h1>
  <p><strong>A virtual display manager for Linux with built-in streaming.</strong></p>
  <p>
    <a href="https://github.com/vinnavannewton/project-monitorize/actions/workflows/desktop.yml"><img src="https://img.shields.io/github/actions/workflow/status/vinnavannewton/project-monitorize/desktop.yml?branch=main&label=Desktop%20CI" alt="Desktop CI" /></a>
    <a href="https://github.com/vinnavannewton/project-monitorize/actions/workflows/desktop-release.yml"><img src="https://img.shields.io/github/actions/workflow/status/vinnavannewton/project-monitorize/desktop-release.yml?label=Desktop%20CD" alt="Desktop CD" /></a>
    <a href="https://github.com/vinnavannewton/project-monitorize/releases/latest"><img src="https://img.shields.io/github/v/release/vinnavannewton/project-monitorize?sort=date&filter=monitorize-v*&display_name=tag&label=Latest%20release" alt="Latest release" /></a>
    <a href="https://github.com/vinnavannewton/project-monitorize/releases"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fvinnavannewton%2Fproject-monitorize%2Fstats%2Fdownloads.json" alt="Total downloads" /></a>
  </p>
</div>

https://github.com/user-attachments/assets/14a21a68-011b-43bf-9f26-fc9ea731d80b

![Monitorize configuration and session screens](assets/Demo.png)

Monitorize creates and manages virtual displays on Linux using compositor-native outputs or [monitorize-vkms](https://github.com/vinnavannewton/monitorize-vkms). Use virtual displays on their own, or stream them to another device through built-in Sunshine integration.

For streaming, connect with [Moonlight](https://moonlight-stream.org/) on Android, Linux, Windows, macOS, iOS, or another supported device.

## Installation prompt for AI agents

Copy this prompt into an AI assistant of your choice for help installing and configuring Monitorize on your Linux host.

<details>
<summary>Show installation prompt</summary>

```text
Help me install and configure Project Monitorize on my Linux host.

Before taking any action on my host, read both READMEs and every page in
each repository's GitHub wiki, where available. If a repository has no wiki,
use its README and in-repo documentation for setup.

Project Monitorize
https://github.com/vinnavannewton/project-monitorize
https://github.com/vinnavannewton/project-monitorize/wiki

Monitorize VKMS
https://github.com/vinnavannewton/monitorize-vkms
https://github.com/vinnavannewton/monitorize-vkms/wiki

1. Use what I have already told you. If my goal is unclear, ask whether I want
   a tablet or laptop as a second display, both as two additional displays
   alongside my existing monitor, or remote desktop access from the login
   screen. For remote desktop, find out whether the host has a usable physical
   display at sign-in or is headless. Identify the host's distro and release,
   whether the distro is immutable (such as Bazzite, Fedora Silverblue/Kinoite,
   Aurora, or SteamOS), running kernel, desktop environment, and Wayland or X11
   session. For boot access, check the display manager separately. Inspect the
   host if you can and ask only for the missing details.

2. Check the current desktop support table and choose the right installation
   method for my distro from the installation wiki:
   https://github.com/vinnavannewton/project-monitorize#supported-desktops
   https://github.com/vinnavannewton/project-monitorize#installation

   Follow this exact installation routing:
   - Main supported native distros (Fedora 44/45, Arch Linux / CachyOS /
     Omarchy, Ubuntu 24.04/26.04, openSUSE Tumbleweed):
     ALWAYS prefer Method 1 (the official Monitorize package repository at
     https://repo.vinnavan.com) so both monitorize and optional monitorize-vkms
     install cleanly with automatic package-manager updates and full NVIDIA
     CUDA support. Do NOT download GitHub Release binary packages manually
     (Method 2) or build from source (Method 3) unless the repository method
     cannot be used.
   - Immutable distributions (Bazzite, Fedora Silverblue/Kinoite, Aurora,
     SteamOS, etc.):
     Tell me these limits BEFORE installing:
     * Only the Flatpak build from the official Monitorize Flatpak repository
       (https://repo.vinnavan.com/flatpak/monitorize.flatpakrepo) can be
       installed. Follow the Immutable / Other Distros (Flatpak) wiki page
       (do NOT download manual .flatpak bundles or try to install native
       packages).
     * monitorize-vkms (DKMS kernel module) CANNOT be installed normally on
       immutable distros because /usr is read-only. Do NOT attempt DKMS or
       source install of monitorize-vkms.
     * Pre-login / start-screen virtual display streaming is NOT available on
       immutable distros.
     * On KDE Plasma and Hyprland under Flatpak, virtual display creation shows
       an XDG Desktop Portal permission pop-up; saved restore tokens
       periodically refresh or expire, so proper unattended remote-access
       setups are unreliable on immutable distros. Normal interactive desktop
       use (where I can approve a prompt if it reappears) works fine.
   - Other traditional (mutable) distributions without a dedicated native
     package (such as Solus, Void Linux, Gentoo, Alpine, etc.):
     * Install Monitorize from the official Monitorize Flatpak repository using
       the Immutable / Other Distros (Flatpak) wiki page.
     * If VKMS virtual displays or login-screen hosting are needed, these
       mutable distros CAN install monitorize-vkms from source once matching
       kernel headers are installed. Follow the Other Distros page in the
       Monitorize VKMS wiki:
       https://github.com/vinnavannewton/monitorize-vkms/wiki/Other-Distros-installation

   Prefer compositor-native displays for a supported desktop extension setup.
   Use Monitorize VKMS where native creation is unavailable and VKMS is
   supported (on mutable distros), or when I need login-screen hosting.
   Compositor-native capture can request screen-sharing permission. If I want
   to avoid recurring prompts, check whether my setup supports VKMS with direct
   capture. Help me enable Passwordless Display Creation if I want VKMS
   displays without recurring password prompts. Complete any first-run input,
   firewall, and capture authorization needed for the chosen setup.

3. If VKMS is needed (mutable distros only), check Secure Boot and follow the
   matching distro page in the Monitorize VKMS wiki (preferring Method 1 via
   https://repo.vinnavan.com on Fedora, Arch/CachyOS/Omarchy, Ubuntu/Debian,
   and openSUSE Tumbleweed, or Other Distros source install elsewhere),
   including matching kernel headers for the running kernel. Verify the
   installed module after reboot with monitorize-vkms verify.
   https://github.com/vinnavannewton/monitorize-vkms/wiki

   Recommend disabling Secure Boot in BIOS/UEFI as the simpler VKMS setup
   path. Explain that this removes Secure Boot protection. If I choose it,
   guide me through my machine's firmware settings and verify after reboot.
   If I prefer to keep Secure Boot enabled, read and follow the current
   project wiki guide for signing-key enrollment.
   https://github.com/vinnavannewton/project-monitorize/wiki/Enroll-a-Secure-Boot-Key

4. For an extra screen, configure one Extend display. For a tablet and
   laptop together, configure two Extend displays and pair each Moonlight
   client with its own Monitorize listener.

   For login-screen access, install Monitorize VKMS and the matching
   remote-login components. Check display-manager support for the requested
   setup and select Monitorize Auto or KMS capture. Enable boot hosting with
   monitorize boot enable. In the GUI, this is Also start at boot (login
   screen) under Start Monitorize after login in Settings > General.
   Leave Create virtual display at login off when a usable physical display
   is attached, including when I use Extend or Virtual displays only after
   signing in. On a supported headless host, enable it with
   monitorize boot login-virtual-on. Explain any display-manager limitation
   before changing boot settings.

   For remote login or a headless display setup, recommend SSH as a recovery
   option. With my approval, restrict inbound SSH to my intended trusted LAN
   or VPN interfaces or source networks before enabling the SSH server on
   the streaming host at boot. Verify that I can connect from another device
   on the intended network and that SSH is unreachable from untrusted
   networks before relying on it for recovery.

   Explain that SSH gives me terminal access if a distro update, Monitorize
   crash, or configuration problem leaves the graphical session or stream
   unavailable. Show me how to check monitorize status and locate and edit
   monitorize.json with monitorize config path. Use monitorize reload to apply
   settings when the controller is available. For desktop-managed hosting,
   monitorize start requires an active local graphical session for my user.
   If I need streaming before desktop login, guide me through enabling and
   testing login-screen boot hosting on a supported setup using step 4.

5. Summarize the setup you chose for my goal. If you have terminal access to
   my host, use the Monitorize CLI and JSON to configure it for me. Follow the
   Terminal and SSH section for the right launcher. Run monitorize config path
   to generate or locate monitorize.json from my current settings. Edit the
   requested settings in that file, apply them with monitorize reload, and
   check the result. Use the setup and boot commands for system permissions
   and boot policy. Use monitorize start and monitorize status to check that
   the requested session is ready.

   Confirm with me before making privileged changes or rebooting. If a step
   needs me to approve a prompt, change firmware settings, or run a command,
   give me the exact step and wait for my result. Verify it and resume.
   If you have no host access, give me the CLI commands and guide me using
   the results I share.
   https://github.com/vinnavannewton/project-monitorize#terminal-and-ssh

6. Help me pair in Moonlight and check video and input on each requested
   display. For boot hosting, test the login screen and reconnect to the
   desktop after signing in. Ask me to confirm tests that require my
   Moonlight device. Finish by telling me how to connect and what you verified.
```

</details>

## Features

- Create and manage up to two virtual displays.

- Start at boot or after login for remote desktop use.

- Support compositor-native virtual displays and virtual display via kernel through VKMS provideed by monitorize-vkms.

- Stream virtual displays or mirror an existing monitor.

- Configure streaming encoders, codecs, audio, touch, and stylus options via the integrated sunshine streamer.

- Keeps Monitorize's Sunshine instances separate from your existing Sunshine setup.

## Supported desktops

This table shows whether each desktop environment supports via compositor-native virtual displays, [monitorize-vkms](https://github.com/vinnavannewton/monitorize-vkms), or both.

| Desktop Environment                    | Compositor | monitorize-vkms |
| -------------------------------------- |:----------:|:---------------:|
| KDE Plasma 6.7+                        | ✅          | ✅               |
| GNOME 50+                              | ✅          | ✅               |
| Hyprland (Aquamarine 0.15.1+ for VKMS) | ✅          | ✅               |
| Niri                                   | ❌          | ✅               |
| Cinnamon X11                           | ❌          | ✅               |
| COSMIC                                 | ❌          | ❌               |

## Login-screen streaming

Requires [Monitorize VKMS](https://github.com/vinnavannewton/monitorize-vkms).

| Login manager                  | Support                     |
| ------------------------------ | --------------------------- |
| Plasma Login Manager (Wayland) | Existing or virtual display |
| SDDM (X11)                     | Existing display            |
| SDDM (Wayland, KWin)           | Existing display            |
| GDM (Wayland)                  | Existing display            |
| LightDM (X11, Slick Greeter)   | Existing display            |
| Other login managers           | Unsupported                 |

## Installation

- [Fedora](https://github.com/vinnavannewton/project-monitorize/wiki/Fedora-installation)
- [Arch Linux](https://github.com/vinnavannewton/project-monitorize/wiki/Arch-installation)
- [Ubuntu](https://github.com/vinnavannewton/project-monitorize/wiki/Ubuntu-installation)
- [openSUSE Tumbleweed](https://github.com/vinnavannewton/project-monitorize/wiki/openSUSE-Tumbleweed-installation)
- [Immutable / Other Distros (Flatpak)](https://github.com/vinnavannewton/project-monitorize/wiki/Immutable-and-Other-Distros-installation)
- [NixOS / Nix(Unmaintained)](https://github.com/vinnavannewton/project-monitorize/wiki/Nix-installation)

## Contributing

Want to contribute? See the [Contributing guide](https://github.com/vinnavannewton/project-monitorize/wiki/Contributing).

## Usage

For DEs with no compositor-native virtual display support, use via VKMS by installing [monitorize-vkms](https://github.com/vinnavannewton/monitorize-vkms).

Tip: If the stream is black or crashes, try changing the stream from auto to other options in monitorize based on what your hardware supports.

## Star History

<a href="https://www.star-history.com/?repos=vinnavannewton%2FProjectMonitorize&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=vinnavannewton/ProjectMonitorize&type=date&theme=dark&legend=top-left&sealed_token=UrJIpYgjHe4fJj10B7GKSJo0AdhR5bGEFiNv9cpP4iJQEhNXknPXAq5aX7g6bk2y7UAMoa3xfVqKyRWSANVZobe2uVlMjvYXbCaeOmO5w6tdzEvCjnFejmzXxjtW2mIf4Yny6uOhs2jXSxC01ZMh5Q_Dd6dRD2NniWjkaltRE1SzVWfwyOP0rZwE5oCI" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=vinnavannewton/ProjectMonitorize&type=date&legend=top-left&sealed_token=UrJIpYgjHe4fJj10B7GKSJo0AdhR5bGEFiNv9cpP4iJQEhNXknPXAq5aX7g6bk2y7UAMoa3xfVqKyRWSANVZobe2uVlMjvYXbCaeOmO5w6tdzEvCjnFejmzXxjtW2mIf4Yny6uOhs2jXSxC01ZMh5Q_Dd6dRD2NniWjkaltRE1SzVWfwyOP0rZwE5oCI" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=vinnavannewton/ProjectMonitorize&type=date&legend=top-left&sealed_token=UrJIpYgjHe4fJj10B7GKSJo0AdhR5bGEFiNv9cpP4iJQEhNXknPXAq5aX7g6bk2y7UAMoa3xfVqKyRWSANVZobe2uVlMjvYXbCaeOmO5w6tdzEvCjnFejmzXxjtW2mIf4Yny6uOhs2jXSxC01ZMh5Q_Dd6dRD2NniWjkaltRE1SzVWfwyOP0rZwE5oCI" />
 </picture>
</a>

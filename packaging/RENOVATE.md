# Renovate Bot Setup for Monitorize

Monitorize uses [Renovate](https://docs.renovatebot.com/) configured via [`renovate.json5`](../renovate.json5) and the canonical dependency manifest [`packaging/dependencies.toml`](dependencies.toml).

## What Is Automated

- **GitHub Actions** (`.github/workflows/*.yml`)
- **Boost static source pin** (`packaging/dependencies.toml`, propagated to Arch, Tumbleweed, Debian/Ubuntu, and Flatpak)
- **Sunshine FFmpeg prebuilt dependencies** (`LizardByte/build-deps`)
- **Sunshine fork submodule** (`external/sunshine` via `git-submodules`, without modifying fork internals or stripping Monitorize patches)
- **Python dependencies** (`pyproject.toml`)
- **Node.js build pin** (for Ubuntu 24.04 DEB builds)
- **Flatpak dependency sources** (`packaging/flatpak/com.vinnavan.monitorize.yml`, `packaging/flatpak/modules/ffmpeg.json`)
- **Nix flake inputs** (`flake.lock`)

All dependency PRs have `automerge: false` so breaking updates are never merged without CI and maintainer review.

## Updating Checksums & Propagating Pins

When Renovate opens a PR updating a version in `packaging/dependencies.toml`:

```bash
./scripts/sync-dependencies.py --update-checksums
./scripts/sync-dependencies.py --check
```

`Desktop CI` automatically runs `./scripts/sync-dependencies.py --check` on every PR so drifted versions or mismatched checksums cannot be merged.

## External Authorization Required (Repository Owner)

1. Install the **Mend Renovate** GitHub App on your GitHub account/organization:
   - https://github.com/apps/renovate
2. Grant it access to `vinnavannewton/project-monitorize` (or select "Only select repositories" -> `project-monitorize`).
3. Renovate will detect `renovate.json5` on the default branch and open/update the **Dependency Dashboard** issue automatically.
4. No repository secrets or PATs are required for standard GitHub App operation.

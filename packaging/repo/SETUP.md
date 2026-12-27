# Monitorize Repository Setup (`repo.vinnavan.com`)

Everything in CI, package signing, OSTree Flatpak repo generation, Cloudflare R2 atomic sync, and guarded auto-heal is ready in this repository. Only the one-time account/key steps below remain to go live.

---

## 1. Create the Cloudflare R2 bucket & custom domain

1. In the Cloudflare Dashboard → **R2 Object Storage** → **Create bucket**:
   - Bucket name: `monitorize-repo` (matches `packaging/repo/config.json`)
   - Location: Automatic
2. Open the `monitorize-repo` bucket → **Settings** → **Custom Domains** → **Connect Domain**:
   - Domain: `repo.vinnavan.com` (Cloudflare DNS adds the record automatically for `vinnavan.com`)
   - Wait for status **Active**.
3. Create an R2 API token (**R2** → **Manage R2 API Tokens** → **Create API Token**):
   - Permissions: **Object Read & Write**
   - Specify bucket: `monitorize-repo`
   - Save: **Account ID**, **Access Key ID**, and **Secret Access Key**.
4. *(Recommended)* Create a Cloudflare Zone API Token (**My Profile** → **API Tokens** → **Create Token** → Custom):
   - Permission: **Zone → Cache Purge → Purge**
   - Zone Resources: **Include → Specific zone → `vinnavan.com`**
   - Save the token and your `vinnavan.com` **Zone ID** (from the zone Overview sidebar).
5. *(Recommended)* In `vinnavan.com` → **Caching → Cache Rules** (ensures edge caching honors R2 `Cache-Control` headers cleanly):
   - Match: Hostname equals `repo.vinnavan.com`
   - Cache eligibility: **Eligible for cache**
   - Edge TTL: **Use cache-control header if present**

---

## 2. Generate and back up the permanent repository GPG signing key

Run locally on a trusted machine:

```bash
mkdir -p ~/.monitorize-repo-gpg && chmod 700 ~/.monitorize-repo-gpg
export GNUPGHOME=~/.monitorize-repo-gpg

gpg --batch --generate-key <<'EOF'
Key-Type: RSA
Key-Length: 4096
Name-Real: Monitorize Package Repository
Name-Email: vinnavannewton@proton.me
Expire-Date: 0
%commit
EOF
```

Enter a strong passphrase when prompted, then export the private key (for GitHub Secrets) and a revocation certificate (for offline backup):

```bash
FPR="$(gpg --batch --with-colons --list-secret-keys | awk -F: '$1 == "fpr" { print $10; exit }')"
echo "Signing key fingerprint: ${FPR}"

gpg --armor --export-secret-keys "${FPR}" > ~/monitorize-repo-private.asc
gpg --armor --gen-revoke "${FPR}" > ~/monitorize-repo-revoke.asc
chmod 600 ~/monitorize-repo-private.asc ~/monitorize-repo-revoke.asc
```

> **Back up `~/monitorize-repo-private.asc`, `~/monitorize-repo-revoke.asc`, and the passphrase in your password manager/offline backup**, then delete the plaintext files from `~/` once uploaded to GitHub Secrets.

---

## 3. Configure GitHub Secrets and Variables on `project-monitorize`

```bash
REPO="vinnavannewton/project-monitorize"

# Signing key & passphrase
gh secret set REPO_GPG_PRIVATE_KEY --repo "${REPO}" < ~/monitorize-repo-private.asc
gh secret set REPO_GPG_PASSPHRASE --repo "${REPO}"

# Cloudflare R2 credentials
gh secret set R2_ACCOUNT_ID --repo "${REPO}"
gh secret set R2_ACCESS_KEY_ID --repo "${REPO}"
gh secret set R2_SECRET_ACCESS_KEY --repo "${REPO}"

# Optional: Cloudflare CDN cache purge for mutable index files
gh secret set CLOUDFLARE_ZONE_ID --repo "${REPO}"
gh secret set CLOUDFLARE_API_TOKEN --repo "${REPO}"

# Enable live publishing (optional: also enable guarded auto-heal)
gh variable set MONITORIZE_R2_ENABLED --body "true" --repo "${REPO}"
# Optional — enable guarded auto-heal rebuilds for confirmed ABI failures:
# (If branch protection rules on `main` block `github-actions[bot]` pushes,
# also set a fine-grained PAT with Contents + Actions write in `MONITORIZE_AUTO_HEAL_TOKEN`.)
# gh secret set MONITORIZE_AUTO_HEAL_TOKEN --repo "${REPO}"
# gh variable set MONITORIZE_AUTO_HEAL_ENABLED --body "true" --repo "${REPO}"
```

Delete the temporary local secret export after verifying:

```bash
rm -f ~/monitorize-repo-private.asc
```

---

## 4. Publish `monitorize-vkms` packages & run the first live repository publish

1. Publish the `monitorize-vkms` DKMS packages to a GitHub Release:
   ```bash
   gh workflow run build-packages.yml --repo vinnavannewton/monitorize-vkms -f publish_release=true
   ```
   Wait for that run to finish green (creates release `monitorize-vkms-v1.6` with Arch, Fedora, Tumbleweed, and DEB packages).
2. Run the first live publish for `https://repo.vinnavan.com`:
   ```bash
   gh workflow run repo-publish.yml --repo vinnavannewton/project-monitorize
   ```
3. Verify the live site:
   ```bash
   curl -fsSI https://repo.vinnavan.com/
   curl -fsSI https://repo.vinnavan.com/monitorize.asc
   curl -fsSI https://repo.vinnavan.com/flatpak/monitorize.flatpakrepo
   ```

---

## 5. Activate the staged GitHub Wiki installation guides

Once `https://repo.vinnavan.com/` responds cleanly, copy the staged `repo.vinnavan.com` installation pages into your local `project-monitorize.wiki` clone and push:

```bash
./packaging/repo/activate-wiki-docs.sh /path/to/project-monitorize.wiki
```

Review the printed `git diff`, then commit and push the wiki repo.

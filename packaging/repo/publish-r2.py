#!/usr/bin/env python3
"""Atomically publish a generated Monitorize repository tree to Cloudflare R2.

Atomic upload order prevents 404s and Hash Sum Mismatch errors during updates:
  Phase 1: Upload immutable versioned blobs FIRST (packages, .sig, repodata/<hash>-*,
           OSTree objects/deltas) with `Cache-Control: public, max-age=31536000, immutable`.
  Phase 2: Upload mutable index/config files SECOND (repomd.xml*, InRelease, Release*,
           Packages*, monitorize.db*, Flatpak summary*, *.repo, *.sources, *.flatpakrepo)
           with `Cache-Control: public, max-age=300, must-revalidate`.
  Phase 3: Delete pruned obsolete remote objects LAST (only after new indexes are live).
  Phase 4: Optionally purge only the mutable index URLs from Cloudflare CDN edge cache.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "config.json"

# Immutable files are content-addressed or versioned and safe to cache at Cloudflare's edge for 1 year.
IMMUTABLE_SUFFIXES = (
    ".rpm",
    ".deb",
    ".pkg.tar.zst",
    ".pkg.tar.zst.sig",
    ".filez",
    ".dirtree",
    ".dirmeta",
    ".commit",
    ".commitmeta",
    ".sizes2",
)
REPODATA_HASHED_RE = re.compile(r"(?:^|/)repodata/[0-9a-f]{32,}-")
APT_BY_HASH_RE = re.compile(r"(?:^|/)by-hash/SHA(?:256|512)/[0-9a-f]{64,}$")
FLATPAK_IMMUTABLE_PREFIXES = (
    "flatpak/repo/objects/",
    "flatpak/repo/deltas/",
    "flatpak/repo/delta-indexes/",
)
# Top-level signed repository entrypoints must be published AFTER secondary mutable
# indexes (such as APT Packages* or pacman *.db.tar.gz*) for atomic switch-over.
MUTABLE_ENTRYPOINT_NAMES = (
    "InRelease",
    "Release",
    "Release.gpg",
    "repomd.xml",
    "repomd.xml.asc",
    "monitorize.db",
    "monitorize.db.sig",
    "summary",
    "summary.sig",
    "repo-manifest.json",
)


@dataclass(frozen=True)
class UploadItem:
    rel_path: str
    local_path: Path
    phase: str  # "immutable" or "mutable"
    cache_control: str
    content_type: str
    md5_hex: str
    size: int


def is_immutable_path(rel_path: str) -> bool:
    rel = rel_path.lstrip("/")
    if rel.startswith(FLATPAK_IMMUTABLE_PREFIXES):
        return True
    if REPODATA_HASHED_RE.search(rel):
        return True
    if APT_BY_HASH_RE.search(rel):
        return True
    if rel.endswith(IMMUTABLE_SUFFIXES):
        return True
    return False


def mutable_upload_sort_key(item: UploadItem) -> tuple[int, str]:
    name = item.rel_path.rsplit("/", 1)[-1]
    if name in MUTABLE_ENTRYPOINT_NAMES:
        # Signatories (.sig/.asc/.gpg) immediately after or alongside their targets;
        # entrypoints always after secondary index files.
        priority = 2 if name.endswith((".sig", ".asc", ".gpg")) else 1
        return (priority, item.rel_path)
    return (0, item.rel_path)


def guess_content_type(rel_path: str) -> str:
    if rel_path.endswith(".html"):
        return "text/html; charset=utf-8"
    if rel_path.endswith(".json"):
        return "application/json; charset=utf-8"
    if rel_path.endswith((".asc", ".repo", ".sources", ".flatpakrepo", ".flatpakref", ".xml")):
        return "text/plain; charset=utf-8"
    if rel_path.endswith(".rpm"):
        return "application/x-rpm"
    if rel_path.endswith(".deb"):
        return "application/vnd.debian.binary-package"
    if rel_path.endswith(".zst"):
        return "application/zstd"
    if rel_path.endswith(".gz"):
        return "application/gzip"
    if rel_path.endswith(".xz"):
        return "application/x-xz"
    guessed, _ = mimetypes.guess_type(rel_path)
    return guessed or "application/octet-stream"


def md5_hex(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_prefixes(prefixes: Iterable[str] | None) -> tuple[str, ...]:
    if not prefixes:
        return ()
    cleaned: list[str] = []
    for raw in prefixes:
        p = raw.lstrip("/")
        if p and p not in cleaned:
            cleaned.append(p)
    return tuple(cleaned)


def matches_any_prefix(key: str, prefixes: tuple[str, ...]) -> bool:
    return any(key.startswith(prefix) for prefix in prefixes)


def build_publish_plan(
    repo_dir: Path,
    config: dict,
    remote_etags: dict[str, str] | None = None,
    *,
    force_mutable: bool = False,
    preserve_prefixes: Iterable[str] | None = None,
) -> tuple[list[UploadItem], list[UploadItem], list[str]]:
    """Return (immutable_uploads, mutable_uploads, remote_deletes)."""
    remote_etags = remote_etags or {}
    preserved = normalize_prefixes(preserve_prefixes)
    cc_immutable = config["cache_control"]["immutable"]
    cc_mutable = config["cache_control"]["mutable"]

    immutable_uploads: list[UploadItem] = []
    mutable_uploads: list[UploadItem] = []
    local_keys: set[str] = set()

    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_dir).as_posix()
        local_keys.add(rel)
        digest = md5_hex(path)
        size = path.stat().st_size
        remote_etag = remote_etags.get(rel, "").strip('"')
        immutable = is_immutable_path(rel)

        # Skip unchanged objects to save Class A writes and avoid redundant CDN purges.
        if remote_etag == digest and (immutable or not force_mutable):
            continue

        item = UploadItem(
            rel_path=rel,
            local_path=path,
            phase="immutable" if immutable else "mutable",
            cache_control=cc_immutable if immutable else cc_mutable,
            content_type=guess_content_type(rel),
            md5_hex=digest,
            size=size,
        )
        if immutable:
            immutable_uploads.append(item)
        else:
            mutable_uploads.append(item)

    mutable_uploads.sort(key=mutable_upload_sort_key)
    remote_deletes = sorted(
        k
        for k in remote_etags
        if k not in local_keys and not matches_any_prefix(k, preserved)
    )
    return immutable_uploads, mutable_uploads, remote_deletes


def make_r2_client(workers: int = 24):
    try:
        import boto3  # type: ignore
        from botocore.config import Config  # type: ignore
    except ImportError as exc:
        raise RuntimeError("boto3 is required for live R2 sync. Install with: pip install boto3") from exc

    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip() or (
        f"https://{account_id}.r2.cloudflarestorage.com" if account_id else ""
    )
    if not endpoint or not access_key or not secret_key:
        raise RuntimeError(
            "Missing R2 credentials. Set R2_ACCOUNT_ID (or R2_ENDPOINT_URL), "
            "R2_ACCESS_KEY_ID, and R2_SECRET_ACCESS_KEY."
        )
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            max_pool_connections=max(32, workers + 8),
            retries={"max_attempts": 5, "mode": "standard"},
        ),
    )


def list_remote_objects(
    client,
    bucket: str,
    prefixes: Iterable[str] | None = None,
) -> dict[str, str]:
    etags: dict[str, str] = {}
    paginator = client.get_paginator("list_objects_v2")
    norm_prefixes = normalize_prefixes(prefixes)
    if norm_prefixes:
        for prefix in norm_prefixes:
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                for obj in page.get("Contents", []):
                    etags[obj["Key"]] = obj.get("ETag", "").strip('"')
    else:
        for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                etags[obj["Key"]] = obj.get("ETag", "").strip('"')
    return etags


def download_existing_state(
    client,
    bucket: str,
    dest_dir: Path,
    *,
    prefixes: Iterable[str] | None = None,
    workers: int = 24,
) -> int:
    """Download existing R2 repository state concurrently for incremental merging."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    remote = list_remote_objects(client, bucket, prefixes=prefixes)
    keys = sorted(remote)
    if not keys:
        return 0

    for key in keys:
        (dest_dir / key).parent.mkdir(parents=True, exist_ok=True)

    def _download(key: str) -> str:
        client.download_file(bucket, key, str(dest_dir / key))
        return key

    max_workers = max(1, min(workers, len(keys)))
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_download, key) for key in keys]
        for fut in as_completed(futures):
            fut.result()
            done += 1
            if done % 500 == 0 or done == len(keys):
                print(f"  [pull] Downloaded {done}/{len(keys)} object(s)")
    return done


def purge_cloudflare_cache(base_url: str, mutable_items: list[UploadItem]) -> None:
    zone_id = os.environ.get("CLOUDFLARE_ZONE_ID", "").strip()
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not zone_id or not api_token:
        print("==> Skipping Cloudflare cache purge (CLOUDFLARE_ZONE_ID / CLOUDFLARE_API_TOKEN not set).")
        return

    urls = [f"{base_url.rstrip('/')}/{item.rel_path}" for item in mutable_items]
    if any(item.rel_path == "index.html" for item in mutable_items):
        urls.append(f"{base_url.rstrip('/')}/")
    if not urls:
        return
    print(f"==> Purging {len(urls)} mutable metadata URL(s) from Cloudflare CDN cache")
    # Cloudflare purge_cache accepts up to 30 URLs per API call.
    for i in range(0, len(urls), 30):
        batch = urls[i:i + 30]
        req = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache",
            data=json.dumps({"files": batch}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if not body.get("success"):
                    raise RuntimeError(f"Cloudflare purge failed: {body}")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raise RuntimeError(
                f"Cloudflare cache purge HTTP {exc.code}: {err_body or exc.reason}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Cloudflare cache purge request failed: {exc}") from exc


def execute_publish(
    client,
    bucket: str,
    repo_dir: Path,
    config: dict,
    *,
    workers: int = 24,
    no_delete: bool = False,
    no_purge: bool = False,
    force_mutable: bool = False,
    purge_packages: bool = False,
    preserve_prefixes: Iterable[str] | None = None,
    transfer_cfg=None,
) -> tuple[list[UploadItem], list[UploadItem], list[str]]:
    """Run the 4-phase atomic publish against an S3/R2 client."""
    remote_etags = list_remote_objects(client, bucket)
    imm, mut, dels = build_publish_plan(
        repo_dir,
        config,
        remote_etags=remote_etags,
        force_mutable=force_mutable,
        preserve_prefixes=preserve_prefixes,
    )

    print(
        f"==> Publishing to r2://{bucket}: "
        f"{len(imm)} immutable upload(s), {len(mut)} mutable upload(s), {len(dels)} obsolete delete(s)"
    )

    def _upload(item: UploadItem) -> UploadItem:
        kwargs = {
            "ExtraArgs": {
                "CacheControl": item.cache_control,
                "ContentType": item.content_type,
            }
        }
        if transfer_cfg is not None:
            kwargs["Config"] = transfer_cfg
        client.upload_file(str(item.local_path), bucket, item.rel_path, **kwargs)
        return item

    # Phase 1: Immutable versioned packages & OSTree objects FIRST (concurrent)
    if imm:
        max_workers = max(1, min(workers, len(imm)))
        done = 0
        ostree_done = 0
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_upload, item) for item in imm]
            for fut in as_completed(futures):
                uploaded = fut.result()
                done += 1
                if uploaded.rel_path.startswith(FLATPAK_IMMUTABLE_PREFIXES):
                    ostree_done += 1
                    if ostree_done % 250 == 0:
                        print(f"  [phase 1 / immutable] Uploaded {done}/{len(imm)} blob(s)...")
                else:
                    print(f"  [phase 1 / immutable] PUT {uploaded.rel_path} ({uploaded.size} bytes)")
        print(f"  [phase 1 / immutable] Completed {done}/{len(imm)} upload(s)")

    # Phase 2: Mutable index/metadata files SECOND, strictly ordered by priority tier
    # (tier 0: secondary indexes -> tier 1: entrypoints -> tier 2: detached signatures).
    tiers: dict[int, list[UploadItem]] = {}
    for item in mut:
        tier = mutable_upload_sort_key(item)[0]
        tiers.setdefault(tier, []).append(item)

    for tier in sorted(tiers):
        tier_items = tiers[tier]
        max_workers = max(1, min(workers, len(tier_items)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_upload, item) for item in tier_items]
            for fut in as_completed(futures):
                uploaded = fut.result()
                print(f"  [phase 2 / mutable t{tier}] PUT {uploaded.rel_path} ({uploaded.size} bytes)")

    # Phase 3: Prune obsolete files LAST and verify zero partial delete failures
    if dels and not no_delete:
        print(f"  [phase 3 / prune]     Deleting {len(dels)} obsolete object(s)")
        for i in range(0, len(dels), 1000):
            batch = [{"Key": k} for k in dels[i:i + 1000]]
            resp = client.delete_objects(Bucket=bucket, Delete={"Objects": batch})
            errors = (resp or {}).get("Errors") or []
            if errors:
                raise RuntimeError(f"R2 delete_objects reported {len(errors)} error(s): {errors[:5]}")

    # Phase 4: Purge updated mutable metadata URLs + any overwritten immutable URLs at Cloudflare edge
    if not no_purge:
        overwritten_imm = [item for item in imm if item.rel_path in remote_etags]
        extra_purge: list[UploadItem] = []
        if purge_packages:
            for path in sorted(repo_dir.rglob("*")):
                if path.is_file() and path.name.endswith((".rpm", ".deb", ".pkg.tar.zst", ".pkg.tar.zst.sig")):
                    rel = path.relative_to(repo_dir).as_posix()
                    extra_purge.append(
                        UploadItem(rel, path, "immutable", config["cache_control"]["immutable"], "application/octet-stream", "", 0)
                    )
        seen_paths: set[str] = set()
        purge_items: list[UploadItem] = []
        for item in (*mut, *overwritten_imm, *extra_purge):
            if item.rel_path not in seen_paths:
                seen_paths.add(item.rel_path)
                purge_items.append(item)
        purge_cloudflare_cache(config["base_url"], purge_items)

    print(f"==> Atomic publish to {config['base_url']} complete.")
    return imm, mut, dels


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_pull = sub.add_parser("pull", help="Download existing R2 repo state into a local directory")
    p_pull.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p_pull.add_argument("--bucket", default=None)
    p_pull.add_argument("--dest-dir", type=Path, required=True)
    p_pull.add_argument(
        "--prefix",
        action="append",
        default=[],
        help="Optional key prefix to pull (repeatable; pulls entire bucket if omitted)",
    )
    p_pull.add_argument("--workers", type=int, default=24, help="Concurrent download workers (default: 24)")

    p_pub = sub.add_parser("publish", help="Atomically publish a built repository tree to R2")
    p_pub.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p_pub.add_argument("--bucket", default=None)
    p_pub.add_argument("--repo-dir", type=Path, required=True)
    p_pub.add_argument("--dry-run", action="store_true", help="Compute and print publish plan without touching R2")
    p_pub.add_argument("--no-delete", action="store_true", help="Do not delete obsolete remote files")
    p_pub.add_argument("--no-purge", action="store_true", help="Skip Cloudflare cache purge API call")
    p_pub.add_argument("--purge-packages", action="store_true", help="Also purge cached package URLs (.rpm/.deb/.pkg.tar.zst/.sig) on Cloudflare edge")
    p_pub.add_argument("--force-mutable", action="store_true", help="Re-upload mutable files even if ETag matches")
    p_pub.add_argument(
        "--preserve-prefix",
        action="append",
        default=[],
        help="Remote key prefix to preserve from Phase 3 deletion (repeatable; for partial publishes)",
    )
    p_pub.add_argument("--workers", type=int, default=24, help="Concurrent upload workers (default: 24)")

    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf-8"))
    bucket = args.bucket or os.environ.get("R2_BUCKET_NAME", "").strip() or config["bucket_name"]

    if args.command == "pull":
        client = make_r2_client(workers=args.workers)
        count = download_existing_state(
            client,
            bucket,
            args.dest_dir,
            prefixes=args.prefix or None,
            workers=args.workers,
        )
        print(f"==> Pulled {count} existing object(s) from r2://{bucket} into {args.dest_dir}")
        return 0

    repo_dir = args.repo_dir.resolve()
    if not repo_dir.is_dir():
        print(f"error: repo directory does not exist: {repo_dir}", file=sys.stderr)
        return 1

    if args.dry_run:
        imm, mut, dels = build_publish_plan(
            repo_dir,
            config,
            remote_etags={},
            force_mutable=args.force_mutable,
            preserve_prefixes=args.preserve_prefix or None,
        )
        print(json.dumps({
            "mode": "dry-run",
            "bucket": bucket,
            "base_url": config["base_url"],
            "preserve_prefixes": list(normalize_prefixes(args.preserve_prefix or None)),
            "phase1_immutable_uploads": [i.rel_path for i in imm],
            "phase2_mutable_uploads": [m.rel_path for m in mut],
            "phase3_remote_deletes": dels,
        }, indent=2))
        return 0

    client = make_r2_client(workers=args.workers)
    from boto3.s3.transfer import TransferConfig  # type: ignore

    # Keep single-PUT uploads up to 256 MiB so R2 ETags remain plain MD5 hex digests
    # and unchanged objects are skipped on subsequent publishes.
    transfer_cfg = TransferConfig(multipart_threshold=256 * 1024 * 1024)
    execute_publish(
        client,
        bucket,
        repo_dir,
        config,
        workers=args.workers,
        no_delete=args.no_delete,
        no_purge=args.no_purge,
        force_mutable=args.force_mutable,
        purge_packages=args.purge_packages,
        preserve_prefixes=args.preserve_prefix or None,
        transfer_cfg=transfer_cfg,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

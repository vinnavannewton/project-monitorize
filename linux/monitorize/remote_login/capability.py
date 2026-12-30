"""Validate the installed fork's exact-output contract without executing it."""
import mmap
import hashlib
import subprocess
from functools import lru_cache
from pathlib import Path

MARKERS=(b'MONITORIZE_CONTROL_PROTOCOL=1',b'MONITORIZE_STRICT_KMS_OUTPUT_MISSING')
ENGINE=Path('/usr/libexec/monitorize/sunshine')


@lru_cache(maxsize=8)
def _engine_digest(path,metadata):
    # File identity/timestamps invalidate the cache after rebuild, install or rollback.
    with path.open('rb') as source:
        return hashlib.file_digest(source,'sha256').digest()


def matching_engines(source,installed=ENGINE):
    """Compare bytes without executing either binary or depending on debug symbols."""
    def digest(path):
        path=Path(path);info=path.stat()
        return _engine_digest(path,(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns))
    try:return digest(source)==digest(installed)
    except OSError:return False


def _checkout_engines(repository, bundle=None):
    """Yield local engines in selection order, even if their web assets are missing."""
    if bundle is None:
        from monitorize.platform.sunshine_service import _sunshine_bundles, get_sunshine_candidates
        assets_by_engine = dict(_sunshine_bundles())
        candidates = ((item[0], assets_by_engine.get(item[0])) for item in get_sunshine_candidates())
    else:
        candidates = (bundle,)
    checkout = Path(repository).resolve()
    for engine, resources in candidates:
        try:
            binary = Path(engine).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if binary.is_relative_to(checkout) and binary.is_file():
            yield binary, resources


def source_engine_bundle(repository, *, bundle=None):
    """Repair requires both the engine and its matching assets in this checkout."""
    checkout = Path(repository).resolve()
    for binary, resources in _checkout_engines(checkout, bundle):
        if not resources:
            continue
        try:
            assets = Path(resources).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if assets.is_relative_to(checkout) and assets.is_dir():
            return binary, assets
    return None


def source_engine_update_error(*,repository=None,installed=ENGINE):
    """Only a source checkout with its own installed engine needs synchronization."""
    repository=Path(repository) if repository is not None else Path(__file__).resolve().parents[3]
    if not (repository/'linux/scripts/install.sh').is_file():return ''
    selected = next(_checkout_engines(repository), None)
    if selected is None:
        return ''
    source, _ = selected
    if matching_engines(source,installed):return ''
    return ('The source desktop engine ('+str(source)+') and installed remote-login engine differ. '
            'For source-managed service files, open Settings and choose Repair remote login to install matching files with administrator authorization. '
            'Package-owned service files must match the running app version and remain managed by the package manager.')


def exact_kms_engine(path):
    try:
        with Path(path).open('rb') as source:
            if source.read(4)!=b'\x7fELF':return False
            with mmap.mmap(source.fileno(),0,access=mmap.ACCESS_READ) as binary:
                return all(binary.find(marker)>=0 for marker in MARKERS)
    except (OSError,ValueError):return False


def engine_launch_error(path=ENGINE):
    """Check the engine as the caller, with the system loader environment."""
    from .health import missing_library_error
    try:
        result = subprocess.run(
            [str(path), '--version'], env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return 'Sunshine could not run its version check. Verify the Monitorize engine installation.'
    if result.returncode:
        return missing_library_error(result.stderr[-32768:]) or (
            f'Sunshine failed its version check (exit status {result.returncode}). '
            'Verify the Monitorize engine installation.')
    return ''

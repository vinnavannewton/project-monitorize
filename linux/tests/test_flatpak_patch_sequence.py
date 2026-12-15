"""Check packaged Sunshine patches against the source revisions they target."""
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUNSHINE = ROOT / "external/sunshine"


class FlatpakPatchSequenceTests(unittest.TestCase):
    def test_manifest_patch_sequence_applies_to_pinned_source(self):
        manifest = (ROOT / "packaging/flatpak/com.vinnavan.monitorize.yml").read_text()
        section = manifest.split("url: https://github.com/vinnavannewton/monitorize-sunshine.git", 1)[1]
        section = section.split("  - name: monitorize", 1)[0]
        revision = re.search(r"commit: ([0-9a-f]{40})", section).group(1)
        patches = re.findall(r"path: (.+\.patch)", section)
        self.assertIn("../../packaging/sunshine-strict-selection.patch", patches)
        self.assertIn("sunshine-flatpak-vaapi.patch", patches)
        self.assertIn("sunshine-flatpak-session-reuse.patch", patches)

        build_commit = re.search(r"(?m)^\s+COMMIT: ([0-9a-f]{40})$", manifest).group(1)
        checkout_commit = subprocess.check_output(["git", "-C", str(SUNSHINE), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(revision, build_commit)
        self.assertEqual(revision, checkout_commit)

        with tempfile.TemporaryDirectory() as directory:
            archive = subprocess.run(
                ["git", "-C", str(SUNSHINE), "archive", revision],
                check=True, capture_output=True,
            )
            archive_path = Path(directory) / "source.tar"
            archive_path.write_bytes(archive.stdout)
            with tarfile.open(archive_path) as source:
                source.extractall(directory, filter="data")
            for patch in patches:
                result = subprocess.run(
                    ["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i",
                     str((ROOT / "packaging/flatpak" / patch).resolve())],
                    cwd=directory, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, f"{patch}: {result.stdout}{result.stderr}")
            rtsp = (Path(directory) / "src/rtsp.cpp").read_text()
            self.assertIn("MONITORIZE_STRICT_CODEC_REJECTED", rtsp)
            nvhttp = (Path(directory) / "src/nvhttp.cpp").read_text()
            self.assertIn("force_non_h264 ? 0 : SCM_H264", nvhttp)
            self.assertIn("!force_non_h264 && video::last_encoder_probe_supported_yuv444_for_codec[0]", nvhttp)
            pipewire = (Path(directory) / "src/platform/linux/pipewire.cpp").read_text()
            self.assertIn("FLATPAK_VAAPI_USE_DMABUF = false", pipewire)
            portalgrab = (Path(directory) / "src/platform/linux/portalgrab.cpp").read_text()
            self.assertIn("class persistent_portal_session_t", portalgrab)


if __name__ == "__main__":
    unittest.main()

import unittest
from pathlib import Path
from unittest.mock import patch

from monitorize.platform import gpu_discovery as gpu


class GpuDiscoveryTest(unittest.TestCase):
    def test_flatpak_rediscovers_a_hotplugged_vaapi_device(self):
        node = "/dev/dri/renderD129"
        with (
            patch.object(gpu.os.path, "isfile", return_value=True),
            patch.object(gpu.shutil, "which", return_value="/usr/bin/flatpak-spawn"),
            patch.object(gpu, "_render_nodes_by_pci", side_effect=[{}, {"0000:03:00.0": node}]),
            patch.object(gpu, "_run", return_value="VAProfileH264High : VAEntrypointEncSlice") as run,
        ):
            self.assertEqual(gpu.discover_vaapi_h264_gpus(), ())
            self.assertEqual(gpu.discover_vaapi_h264_gpus()[0]["render_node"], node)
            run.assert_called_once_with([
                "/usr/bin/flatpak-spawn", "--host", "--directory=/", "vainfo",
                "--display", "drm", "--device", node,
            ])

    def test_vaapi_lists_only_h264_encode_devices(self):
        with (
            patch.object(gpu, "_render_nodes_by_pci", return_value={
                "0000:03:00.0": "/dev/dri/renderD129",
                "0000:04:00.0": "/dev/dri/renderD130",
            }),
            patch.object(gpu, "_run", side_effect=[
                "Driver version: Mesa driver for AMD Radeon RX 7600\n"
                "VAProfileH264High : VAEntrypointEncSlice",
                "Driver version: decode-only\n"
                "VAProfileH264High : VAEntrypointVLD",
            ]),
        ):
            devices = gpu.discover_vaapi_h264_gpus()

        self.assertEqual([device["id"] for device in devices], ["0000:03:00.0"])
        self.assertEqual(devices[0]["render_node"], "/dev/dri/renderD129")

    def test_vaapi_accepts_low_power_and_non_high_h264_profiles(self):
        with (
            patch.object(gpu, "_render_nodes_by_pci", return_value={
                "0000:00:02.0": "/dev/dri/renderD128",
                "0000:04:00.0": "/dev/dri/renderD129",
            }),
            patch.object(gpu, "_run", side_effect=[
                "Driver version: Intel iHD\n"
                "VAProfileH264Main : VAEntrypointEncSliceLP",
                "Driver version: Mesa Gallium driver\n"
                "VAProfileH264ConstrainedBaseline : VAEntrypointEncPicture",
            ]),
        ):
            devices = gpu.discover_vaapi_h264_gpus()

        self.assertEqual(
            [device["id"] for device in devices],
            ["0000:00:02.0", "0000:04:00.0"],
        )

    def test_nvidia_filters_devices_without_an_encoder_engine(self):
        with (
            patch.object(gpu, "_render_nodes_by_pci", return_value={
                "0000:01:00.0": "/dev/dri/renderD128",
            }),
            patch.object(gpu, "_run", return_value=(
                "0, 00000000:01:00.0, GPU-00000000-0000-1111-0000-000000000000, NVIDIA RTX A, 0\n"
                "1, 00000000:02:00.0, GPU-00000000-0000-2222-0000-000000000000, NVIDIA Display Only, N/A\n"
            )),
        ):
            devices = gpu.discover_nvidia_h264_gpus()

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["id"], "0000:01:00.0")
        self.assertEqual(devices[0]["cuda_index"], "0")
        self.assertEqual(devices[0]["cuda_uuid"], "GPU-00000000-0000-1111-0000-000000000000")

    def test_flatpak_uses_the_host_nvidia_smi(self):
        with (
            patch.object(gpu.os.path, "isfile", return_value=True),
            patch.object(gpu.shutil, "which", return_value="/usr/bin/flatpak-spawn"),
            patch.object(gpu, "_run", return_value="") as run,
        ):
            gpu.discover_nvidia_h264_gpus()

        self.assertEqual(run.call_args.args[0][:4], [
            "/usr/bin/flatpak-spawn", "--host", "--directory=/", "nvidia-smi",
        ])

    def test_selector_is_hidden_for_one_gpu_and_includes_auto_for_two(self):
        one = ({"id": "0000:01:00.0", "label": "GPU 1"},)
        two = one + ({"id": "0000:02:00.0", "label": "GPU 2"},)
        with patch.object(gpu, "compatible_gpus", return_value=one):
            self.assertEqual(gpu.encoding_gpu_options("VA-API"), [])
        with patch.object(gpu, "compatible_gpus", return_value=two):
            options = gpu.encoding_gpu_options("VA-API")
        self.assertEqual(options[0]["id"], "")
        self.assertEqual([option["id"] for option in options[1:]], [
            "0000:01:00.0", "0000:02:00.0"
        ])

    def test_resolution_uses_stable_pci_id(self):
        device = {
            "id": "0000:03:00.0",
            "render_node": "/dev/dri/renderD131",
            "cuda_index": "",
        }
        with patch.object(gpu, "compatible_gpus", return_value=(device,)):
            self.assertIs(
                gpu.resolve_encoding_gpu("VA-API", "0000:03:00.0"), device
            )
            self.assertIsNone(
                gpu.resolve_encoding_gpu("VA-API", "../../bad"),
            )

    def test_configuration_exposes_conditional_gpu_selection(self):
        qml_dir = Path(__file__).parents[1] / "monitorize" / "qml"
        card = (qml_dir / "SunshineDisplayCard.qml").read_text()
        self.assertIn('text: "Encoding GPU"', card)
        self.assertIn("visible: card.gpuOptions.length > 0", card)
        self.assertIn("card.gpuId = card.gpuOptions[currentIndex]", card)


if __name__ == "__main__":
    unittest.main()

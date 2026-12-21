import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import tifffile

from pipeline.registration import (
    brainreg_axis_order,
    check_registration_disk_space,
    persist_brainreg_outputs,
    prepare_registration_input,
)


class RegistrationPreprocessTests(unittest.TestCase):
    def test_streams_anisotropic_stack_to_near_atlas_resolution(self):
        source_data = np.broadcast_to(
            np.arange(11, dtype=np.uint16)[:, None, None],
            (11, 4, 4),
        ).copy()
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "reference.tiff"
            output = Path(temporary) / "brainreg_input.tiff"
            tifffile.imwrite(source, source_data, photometric="minisblack")

            prepared, voxel_sizes, audit = prepare_registration_input(
                source,
                output,
                [5.0, 25.0, 25.0],
                [25.0, 25.0, 25.0],
            )

            result = tifffile.imread(prepared)
        self.assertEqual(result.shape, (2, 4, 4))
        self.assertEqual(result.dtype, np.uint16)
        np.testing.assert_array_equal(result[:, 0, 0], [2, 8])
        np.testing.assert_allclose(voxel_sizes, [27.5, 25.0, 25.0])
        self.assertEqual(audit["downsample_factors_zyx"], [5, 1, 1])
        self.assertEqual(audit["raw_shape_zyx"], [11, 4, 4])
        self.assertEqual(audit["registration_shape_zyx"], [2, 4, 4])

    def test_reuses_reference_when_already_near_atlas_resolution(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "reference.tiff"
            tifffile.imwrite(
                source,
                np.ones((3, 4, 5), dtype=np.uint16),
                photometric="minisblack",
            )
            output = Path(temporary) / "unused.tiff"

            prepared, voxel_sizes, audit = prepare_registration_input(
                source,
                output,
                [25.0, 25.0, 25.0],
                [25.0, 25.0, 25.0],
            )

        self.assertEqual(prepared, source)
        self.assertEqual(voxel_sizes, (25.0, 25.0, 25.0))
        self.assertFalse(output.exists())
        self.assertEqual(audit["downsample_factors_zyx"], [1, 1, 1])

    def test_transverse_input_is_reordered_to_brainreg_axes_before_downsampling(self):
        source_data = np.broadcast_to(
            np.arange(5, dtype=np.uint16)[:, None, None],
            (5, 3, 2),
        ).copy()
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "reference.tiff"
            output = Path(temporary) / "brainreg_input.tiff"
            tifffile.imwrite(source, source_data, photometric="minisblack")

            prepared, voxel_sizes, audit = prepare_registration_input(
                source,
                output,
                [5.0, 25.0, 25.0],
                [25.0, 25.0, 25.0],
                axis_order=brainreg_axis_order("transverse"),
            )
            result = tifffile.imread(prepared)

        self.assertEqual(audit["registration_axis_order"], ["Y", "Z", "X"])
        self.assertEqual(result.shape, (3, 1, 2))
        np.testing.assert_array_equal(result[:, 0, 0], [2, 2, 2])
        np.testing.assert_allclose(voxel_sizes, [25.0, 25.0, 25.0])

    def test_persists_completed_atlas_and_rewrites_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scratch = root / "scratch"
            output = root / "job" / "brainreg"
            scratch.mkdir()
            (scratch / "registered_atlas_original_orientation.tiff").write_bytes(b"atlas")
            (scratch / "brainreg.json").write_text(
                json.dumps({"brainreg_directory": str(scratch)})
            )

            copied = persist_brainreg_outputs(scratch, output)

            self.assertIn("registered_atlas_original_orientation.tiff", copied)
            self.assertEqual(
                (output / "registered_atlas_original_orientation.tiff").read_bytes(),
                b"atlas",
            )
            config = json.loads((output / "brainreg.json").read_text())
            self.assertEqual(config["brainreg_directory"], str(output))

    def test_persisted_original_orientation_atlas_is_restored_to_reference_axes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scratch = root / "scratch"
            output = root / "job" / "brainreg"
            scratch.mkdir()
            source_atlas = np.arange(24, dtype=np.uint32).reshape(2, 3, 4)
            tifffile.imwrite(
                scratch / "registered_atlas_original_orientation.tiff",
                source_atlas,
                photometric="minisblack",
            )
            (scratch / "brainreg.json").write_text(json.dumps({}))

            persist_brainreg_outputs(scratch, output, axis_order=(1, 0, 2))

            restored = tifffile.imread(
                output / "registered_atlas_original_orientation.tiff"
            )
            config = json.loads((output / "brainreg.json").read_text())
        np.testing.assert_array_equal(restored, source_atlas.transpose(1, 0, 2))
        self.assertEqual(
            config["lightsheet_axis_mapping"]["brainreg_input_axes"],
            ["Y", "Z", "X"],
        )

    def test_registration_preflight_reports_insufficient_workspace_storage(self):
        with patch(
            "pipeline.registration.shutil.disk_usage",
            side_effect=[
                SimpleNamespace(free=100),
                SimpleNamespace(free=10_000_000_000),
            ],
        ):
            with self.assertRaisesRegex(RuntimeError, "workspace disk space"):
                check_registration_disk_space("/output", "/scratch", 100)


if __name__ == "__main__":
    unittest.main()

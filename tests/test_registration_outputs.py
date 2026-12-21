import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import app
import app as app_module


class RegistrationOutputTests(unittest.TestCase):
    def test_scene_explains_when_registration_is_still_running(self):
        app.config["TESTING"] = True
        job_id = "d" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            output_dir = job_dir / "brainreg"
            output_dir.mkdir(parents=True)
            (job_dir / "job.json").write_text(
                json.dumps(
                    {
                        "id": job_id,
                        "registration_dir": str(output_dir),
                        "registration_status": "running",
                    }
                )
            )
            with patch.object(app_module, "JOB_ROOT", job_root):
                response = app.test_client().post(f"/jobs/{job_id}/scene", json={})

        self.assertEqual(response.status_code, 400)
        self.assertIn("Brainreg is still running", response.json["error"])
        self.assertIn("registered_atlas_original_orientation.tiff", response.json["error"])

    def test_output_page_explains_files_and_downloads_them(self):
        app.config["TESTING"] = True
        job_id = "c" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            output_dir = job_dir / "brainreg"
            output_dir.mkdir(parents=True)
            output_file = output_dir / "registered_atlas_original_orientation.tiff"
            output_file.write_bytes(b"test atlas")
            (output_dir / "volumes.csv").write_text("structure_name,total_volume_mm3\n")
            (job_dir / "job.json").write_text(
                json.dumps({"id": job_id, "registration_dir": str(output_dir)})
            )
            with patch.object(app_module, "JOB_ROOT", job_root):
                client = app.test_client()
                page = client.get(f"/jobs/{job_id}/outputs")
                download = client.get(
                    f"/jobs/{job_id}/outputs/registered_atlas_original_orientation.tiff"
                )
                download_data = download.get_data()
                download.close()

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"registered_atlas_original_orientation.tiff", page.data)
        self.assertIn(b"original orientation", page.data)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download_data, b"test atlas")


if __name__ == "__main__":
    unittest.main()

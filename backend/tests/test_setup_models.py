import hashlib
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from backend.scripts import setup_models


class SetupModelsTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.model_bytes = b"test weights" * 1024
        self.checksum = hashlib.sha256(self.model_bytes).hexdigest()

    def test_download_publishes_checked_model_and_reuses_it(self):
        destination = self.root / "models" / "sface.onnx"
        with patch.object(setup_models, "urlopen", return_value=BytesIO(self.model_bytes)) as fetch:
            setup_models._install_model("SFace", destination, setup_models.SFACE_URL, sha256=self.checksum)
            setup_models._install_model("SFace", destination, setup_models.SFACE_URL, sha256=self.checksum)

        fetch.assert_called_once()
        self.assertEqual(destination.read_bytes(), self.model_bytes)
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_bad_checksum_leaves_no_partial_file_and_can_be_retried(self):
        destination = self.root / "yolov8n.pt"
        with patch.object(setup_models, "urlopen", return_value=BytesIO(b"wrong" * 1024)):
            with self.assertRaisesRegex(RuntimeError, "checksum does not match"):
                setup_models._install_model("YOLOv8n", destination, setup_models.YOLO_URL, sha256=self.checksum)
        self.assertEqual(list(self.root.iterdir()), [])

        with patch.object(setup_models, "urlopen", return_value=BytesIO(self.model_bytes)):
            setup_models._install_model("YOLOv8n", destination, setup_models.YOLO_URL, sha256=self.checksum)
        self.assertEqual(destination.read_bytes(), self.model_bytes)

    def test_installs_only_the_detector_from_the_insightface_archive(self):
        destination = self.root / "det_10g.onnx"
        download = BytesIO()
        with ZipFile(download, "w") as archive:
            archive.writestr(setup_models.BUFFALO_L_DETECTOR, self.model_bytes)
            archive.writestr("w600k_r50.onnx", b"unused recognition weights")
        download.seek(0)

        with patch.object(setup_models, "urlopen", return_value=download):
            setup_models._install_model(
                "InsightFace", destination, setup_models.BUFFALO_L_URL,
                archive_member=setup_models.BUFFALO_L_DETECTOR,
            )

        self.assertEqual(destination.read_bytes(), self.model_bytes)
        self.assertEqual(list(self.root.iterdir()), [destination])

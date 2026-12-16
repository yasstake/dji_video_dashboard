import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image


SCRIPT = Path(__file__).parents[1] / "scripts" / "earth2geotiff.py"


class EarthExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "GeoTIFF"
        self.export("a")

    def export(self, name, heading=0, tilt=0):
        folder = self.root / name
        (folder / "footage").mkdir(parents=True)
        frame = {
            "coordinate": {"latitude": 0, "longitude": 0, "altitude": 1000},
            "position": {"x": 6372010, "y": 0, "z": 0},
            "rotation": {"x": 0, "y": -90 + tilt, "z": 90 - heading},
            "fovVertical": 20,
        }
        (folder / (name + ".json")).write_text(json.dumps({"cameraFrames": [frame]}))
        Image.new("RGB", (32, 16), "red").save(folder / "footage" / (name + "_0.jpeg"))

    def cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, self.root, *args],
                              capture_output=True, text=True)

    def test_convert_and_protect_existing(self):
        self.assertEqual(self.cli("--check").returncode, 0)
        self.assertFalse(self.dest.exists())
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.dest / "a_0.tif"
        with Image.open(path) as im:
            self.assertIn(4326, im.tag_v2[34735])
            self.assertGreater(im.tag_v2[33550][0], 0)
            self.assertGreater(im.getpixel((im.width//2, im.height//2))[0], 240)
        path.write_bytes(b"keep")
        self.assertNotEqual(self.cli().returncode, 0)
        self.assertEqual(path.read_bytes(), b"keep")

    def test_nonzero_heading_stops_batch(self):
        self.export("b", heading=0.0000001)
        result = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("北が0", result.stderr)
        self.assertFalse(self.dest.exists())

    def test_tilt_stops_batch(self):
        self.export("b", tilt=1)
        self.assertNotEqual(self.cli().returncode, 0)
        self.assertFalse(self.dest.exists())

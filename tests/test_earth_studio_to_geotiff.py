import importlib.util
import math
import tempfile
import unittest
from pathlib import Path

from PIL import Image


SCRIPT = Path(__file__).parents[1] / "scripts" / "earth_studio_to_geotiff.py"
SPEC = importlib.util.spec_from_file_location("earth_studio_to_geotiff", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class EarthStudioToGeoTiffTest(unittest.TestCase):
    def test_calculates_bounds_from_camera_and_track_point(self):
        metadata = {
            "cameraFrames": [{
                "coordinate": {"latitude": 35.0, "longitude": 139.0, "altitude": 1100.0},
                "fov": 20.0,
            }],
            "trackPoints": [{
                "name": "center",
                "coordinate": {"latitude": 35.0, "longitude": 139.0, "altitude": 100.0},
            }],
        }

        bounds, info = MODULE.calculate_bounds(metadata, 1920, 1080)

        west, south, east, north = bounds
        self.assertAlmostEqual((west + east) / 2, 139.0)
        self.assertAlmostEqual((south + north) / 2, 35.0)
        self.assertAlmostEqual(info["camera_height_agl"], 1000.0)
        self.assertEqual(info["ground_altitude"], 100.0)
        self.assertLess(west, 139.0)
        self.assertGreater(north, 35.0)

    def test_uses_default_fov_and_sea_level_without_track_points(self):
        metadata = {
            "cameraFrames": [{
                "coordinate": {"latitude": 43.0, "longitude": 140.0, "altitude": 500.0},
            }],
        }

        _, info = MODULE.calculate_bounds(metadata, 1000, 1000)

        self.assertEqual(info["fov_deg"], 20.0)
        self.assertEqual(info["ground_altitude"], 0.0)

    def test_rotates_affine_transform_clockwise_from_north(self):
        metadata = {
            "cameraFrames": [{
                "coordinate": {"latitude": 35.0, "longitude": 139.0, "altitude": 1000.0},
                "fov": 20.0,
            }],
        }
        width, height = 1920, 1080
        _, info = MODULE.calculate_bounds(metadata, width, height, heading_deg=90.0)
        a, b, c, d, e, f = info["transform"]

        def coordinate(x, y):
            return a * x + b * y + c, d * x + e * y + f

        center = coordinate(width / 2, height / 2)
        top_center = coordinate(width / 2, 0)
        right_center = coordinate(width, height / 2)
        self.assertAlmostEqual(center[0], 139.0)
        self.assertAlmostEqual(center[1], 35.0)
        self.assertGreater(top_center[0], center[0])  # 上方向は東
        self.assertAlmostEqual(top_center[1], center[1])
        self.assertAlmostEqual(right_center[0], center[0])
        self.assertLess(right_center[1], center[1])  # 右方向は南

    def test_reads_direct_heading_from_json(self):
        metadata = {
            "cameraFrames": [{
                "coordinate": {"latitude": 35.0, "longitude": 139.0, "altitude": 1000.0},
                "heading": 225.0,
            }],
        }
        _, info = MODULE.calculate_bounds(metadata, 1920, 1080)
        self.assertEqual(info["heading_deg"], 225.0)
        self.assertEqual(info["heading_source"], "JSON:heading")

    def test_writes_model_transformation_for_rotated_image(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            output = Path(directory) / "output.tif"
            Image.new("RGB", (10, 10), "green").save(source)
            transform = (0.0, -0.01, 140.0, -0.01, 0.0, 36.0)

            MODULE.convert(source, output, (139.9, 35.9, 140.0, 36.0), transform=transform)

            with Image.open(output) as result:
                matrix = tuple(result.tag_v2[34264])
                self.assertEqual(matrix[0:4], (0.0, -0.01, 0.0, 140.0))
                self.assertNotIn(33550, result.tag_v2)
                self.assertNotIn(33922, result.tag_v2)

    def test_reads_normalized_track_point_coordinate(self):
        coordinate = {
            "position": {"attributes": [
                {"type": "longitude", "value": {"relative": (139.0 + 180.0) / 360.0}},
                {"type": "latitude", "value": {"relative": (35.0 + 90.0) / 180.0}},
                {"type": "altitude", "value": {"relative": (100.0 - 1.0) / (65117481.0 - 1.0)}},
            ]}
        }
        latitude, longitude, altitude = MODULE._coordinate_values(coordinate)
        self.assertAlmostEqual(latitude, 35.0)
        self.assertAlmostEqual(longitude, 139.0)
        self.assertAlmostEqual(altitude, 100.0)

    def test_reads_logarithmic_track_point_altitude(self):
        expected_altitude = 250.0
        relative = math.log(expected_altitude) / math.log(65117481.0)
        coordinate = {
            "position": {"attributes": [
                {"type": "longitude", "value": {"relative": 0.5}},
                {"type": "latitude", "value": {"relative": 0.5}},
                {"type": "altitude", "value": {"relative": relative, "logarithmic": True}},
            ]}
        }
        _, _, altitude = MODULE._coordinate_values(coordinate)
        self.assertAlmostEqual(altitude, expected_altitude)

    def test_infers_frame_from_sequence_filename(self):
        self.assertEqual(MODULE.infer_frame_index("render_0042.png", 100), 42)

    def test_writes_wgs84_georeferencing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            output = Path(directory) / "output.tif"
            Image.new("RGB", (100, 50), "blue").save(source)

            MODULE.convert(source, output, (139.0, 35.0, 140.0, 36.0))

            with Image.open(output) as result:
                self.assertEqual(result.size, (100, 50))
                self.assertEqual(tuple(result.tag_v2[33550]), (0.01, 0.02, 0.0))
                self.assertEqual(tuple(result.tag_v2[33922]), (0.0, 0.0, 0.0, 139.0, 36.0, 0.0))
                self.assertIn(4326, tuple(result.tag_v2[34735]))

    def test_rejects_invalid_bounds(self):
        with self.assertRaisesRegex(ValueError, "WEST < EAST"):
            MODULE.validate_bounds((140.0, 35.0, 139.0, 36.0))


if __name__ == "__main__":
    unittest.main()

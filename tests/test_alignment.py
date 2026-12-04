"""Synthetic alignment regression cases; no student data required."""
import pathlib
import sys
import unittest

import cv2
import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import omr_utils as omr


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.shape = (1400, 1000, 3)
        self.centers = [(60, 60), (940, 60), (60, 1340)]
        self.template = self.sheet(self.centers, 0)

    def sheet(self, centers, intensity):
        image = np.full(self.shape, 255, np.uint8)
        for x, y in centers:
            cv2.rectangle(image, (x-12, y-12), (x+11, y+11),
                          (intensity,) * 3, -1)
        return image

    def test_gray_markers_with_dark_distractors(self):
        centers = [(62, 49), (946, 54), (58, 1320)]
        student = self.sheet(centers, 120)
        for x, y in [(137, 95), (865, 100)]:
            cv2.rectangle(student, (x-20, y-20), (x+20, y+20), (0, 0, 0), -1)
        markers = omr.detect_fiducial_markers(student)
        for corner, expected in zip(omr.FIDUCIAL_CORNERS, centers):
            np.testing.assert_allclose(markers[corner], expected, atol=1)
        aligned = omr.align_image(student, self.template, {})
        markers = omr.detect_fiducial_markers(aligned)
        for corner, expected in zip(omr.FIDUCIAL_CORNERS, self.centers):
            np.testing.assert_allclose(markers[corner], expected, atol=2)

    def test_hollow_square_is_not_marker(self):
        image = np.full(self.shape, 255, np.uint8)
        cv2.rectangle(image, (48, 48), (71, 71), (0, 0, 0), 2)
        self.assertIsNone(omr.detect_corner_fiducial(image, "tl"))

    def test_missing_markers_fails_closed(self):
        blank = np.full(self.shape, 255, np.uint8)
        with self.assertRaises(omr.AlignmentError):
            omr.align_image(blank, self.template, {})

    def test_geometry_guard(self):
        for matrix in [
            [[1.25, .15, -100], [0, 1, 0]],
            [[-1, 0, 1000], [0, 1, 0]],
            [[1, 0, 200], [0, 1, 0]],
            [[1, 0, 0], [0, 0, 0]],
        ]:
            with self.subTest(matrix=matrix):
                self.assertFalse(omr.validate_affine_transform(
                    np.array(matrix, dtype=float), self.shape, self.shape)[0])
        self.assertTrue(omr.validate_affine_transform(
            np.array([[1.01, .01, -2], [-.005, .98, 10]]),
            self.shape, self.shape)[0])

    def test_reject_wrong_marker_triangle(self):
        # All three points are square-like and near a corner, but the
        # bottom marker would require excessive shear.
        student = self.sheet([(25, 60), (975, 60), (102, 1340)], 0)
        self.assertIsNone(omr.align_image_using_detected_markers(student, self.template))


if __name__ == "__main__":
    unittest.main()

import unittest
from waraq.engineering import calibrated_scale,distance,area


class EngineeringTests(unittest.TestCase):
    def test_reference_distance_and_polygon_area(self):
        scale=calibrated_scale(72,1)
        self.assertAlmostEqual(distance((0,0),(216,288),scale),5)
        self.assertAlmostEqual(area([(0,0),(144,0),(144,216),(0,216)],scale),6)

    def test_rejects_uncalibrated_measurements(self):
        with self.assertRaises(ValueError):calibrated_scale(0,1)
        with self.assertRaises(ValueError):distance((0,0),(1,1),0)
        with self.assertRaises(ValueError):area([(0,0),(1,0)],1)

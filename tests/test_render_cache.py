import unittest
from waraq.render_service import ImageCache


class ImageCacheTests(unittest.TestCase):
    def test_budget_counts_decoded_pixels_and_evicts_least_recent(self):
        cache=ImageCache(80)
        cache.put('a',b'a',10);cache.put('b',b'b',10)
        self.assertEqual(cache.get('a'),b'a')
        cache.put('c',b'c',10)
        self.assertIsNone(cache.get('b'))
        self.assertEqual(cache.get('a'),b'a')
        self.assertLessEqual(cache.used,80)

    def test_oversize_is_not_retained_and_replacement_releases_cost(self):
        cache=ImageCache(40)
        cache.put('a',b'a',10)
        cache.put('a',b'large',11)
        self.assertEqual(cache.used,0)
        self.assertIsNone(cache.get('a'))
        cache.put('b',b'x'*41,1)
        self.assertEqual(cache.used,0)

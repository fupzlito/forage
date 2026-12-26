"""engine: cdp (alias obscura) must validate and dispatch to _cdp_render."""

import unittest

from app.config import load_config


class TestCdpEngine(unittest.TestCase):
    def test_cdp_without_url_raises(self):
        cfg = load_config()
        # Replace browser section via env-less load then validate manually
        import copy

        merged = copy.deepcopy(cfg.__dict__ if hasattr(cfg, '__dict__') else {})
        # Simpler: build a config from env override path in load_config
        import os

        os.environ['FORAGE_BROWSER_ENGINE'] = 'cdp'
        os.environ.pop('FORAGE_BROWSER_CDP_URL', None)
        try:
            with self.assertRaises(ValueError) as exc:
                load_config()
            self.assertIn('cdp', str(exc.exception))
        finally:
            os.environ.pop('FORAGE_BROWSER_ENGINE', None)

    def test_obscura_alias_still_valid(self):
        import os

        os.environ['FORAGE_BROWSER_ENGINE'] = 'obscura'
        os.environ['FORAGE_BROWSER_CDP_URL'] = 'http://chromium:9222'
        try:
            cfg = load_config()
            self.assertEqual(cfg.browser.engine, 'obscura')
            self.assertEqual(cfg.browser.cdp_url, 'http://chromium:9222')
        finally:
            os.environ.pop('FORAGE_BROWSER_ENGINE', None)
            os.environ.pop('FORAGE_BROWSER_CDP_URL', None)


if __name__ == '__main__':
    unittest.main()

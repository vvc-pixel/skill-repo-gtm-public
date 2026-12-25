#!/usr/bin/env python3
"""Every vendored client keeps its token on HTTPS. Run: python3 .shared/test_https_only.py"""

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HELPERS = sorted(ROOT.glob("*/scripts/sf_common.py")) + sorted(ROOT.glob("*/scripts/hs_common.py"))


def client(path, base):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.SF(base, "tok", "63.0") if path.stem == "sf_common" else mod.HS(base, "tok")


class HttpsOnlyTest(unittest.TestCase):
    def test_every_helper(self):
        self.assertTrue(HELPERS)
        for path in HELPERS:
            with self.subTest(path=str(path.relative_to(ROOT))), \
                    mock.patch("urllib.request.urlopen") as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = b"{}"
                with self.assertRaises(SystemExit):
                    client(path, "http://example.test").get_json("/x")
                with self.assertRaises(SystemExit):
                    client(path, "https://example.test").get_json("http://example.test/x")
                urlopen.assert_not_called()

                client(path, "https://example.test").get_json("/x")
                req = urlopen.call_args[0][0]
                self.assertEqual(req.get_header("Authorization"), "Bearer tok")
                # urllib copies req.headers, not unredirected_hdrs, onto redirects.
                self.assertNotIn("Authorization", req.headers)


if __name__ == "__main__":
    unittest.main()

import contextlib
import io
import unittest
from unittest.mock import patch

import playlist_manager as pm


class PlaylistTests(unittest.TestCase):
    def test_pkce(self):
        self.assertEqual(pm.pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_id_forms(self):
        identifier = "A" * 22
        for value in (identifier, "spotify:playlist:" + identifier,
                      "https://open.spotify.com/playlist/" + identifier + "?si=abc"):
            self.assertEqual(pm.playlist_id(value), identifier)
        for value in ("https://example.com/playlist/" + identifier, "wrong",
                      "https://open.spotify.com/track/" + identifier):
            with self.assertRaises(ValueError):
                pm.playlist_id(value)

    def test_pagination(self):
        page2 = pm.API + "/playlists/abc/items?offset=50"
        with patch.object(pm, "request_json", side_effect=[
            {"items": [{"a": 1}], "next": page2},
            {"items": [{"a": 2}], "next": None},
        ]) as request:
            self.assertEqual(list(pm.playlist_items("abc", "test-token")), [{"a": 1}, {"a": 2}])
            self.assertEqual(request.call_count, 2)
            request.assert_called_with(page2, token="test-token")

    def test_reject_foreign_pagination(self):
        with patch.object(pm, "request_json", return_value={"items": [], "next": "https://example.com"}):
            with self.assertRaises(RuntimeError):
                list(pm.playlist_items("abc", "test-token"))

    def test_description_and_report(self):
        track = {"type": "track", "name": "Example", "artists": [{"name": "Artist"}],
                 "album": {"release_date": "2025-11", "release_date_precision": "month"}}
        self.assertEqual(pm.describe({"item": track})[:4],
                         ("2025-11", "month", "Example", "Artist"))
        self.assertEqual(pm.describe({"track": track}), pm.describe({"item": track}))
        self.assertEqual(pm.describe({"item": None})[0], "Unknown")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            pm.print_report([{"item": track}, {"item": None}])
        self.assertIn("2025: 1", output.getvalue())
        self.assertIn("Unknown: 1", output.getvalue())
        self.assertIn("Total items: 2", output.getvalue())


if __name__ == "__main__":
    unittest.main()

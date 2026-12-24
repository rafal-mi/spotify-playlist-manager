import contextlib
import io
import unittest
from unittest.mock import patch, call, MagicMock
import json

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


class PrependTests(unittest.TestCase):
    playlist = "A" * 22
    identifier = "B" * 22
    uri = "spotify:track:" + identifier
    track = {"type": "track", "id": identifier, "uri": uri, "name": "Example"}

    def test_track_id_forms(self):
        for value in (self.identifier, self.uri,
                      "https://open.spotify.com/track/" + self.identifier + "?si=abc"):
            self.assertEqual(pm.track_id(value), self.identifier)
        with self.assertRaises(ValueError):
            pm.track_id("spotify:playlist:" + self.identifier)

    def test_json_request(self):
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b'{"snapshot_id":"abc"}')
        payload = {"uris": [self.uri], "position": 0}
        with patch.object(pm, "urlopen", return_value=response) as open_url:
            self.assertEqual(pm.request_json(pm.API, token="test", payload=payload),
                             {"snapshot_id": "abc"})
            request = open_url.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            self.assertEqual(json.loads(request.data), payload)

    def test_duplicate_dry_run_and_cancel_never_write(self):
        for items, dry_run, answer in (
            ([{"item": self.track}], False, "y"),
            ([], True, "y"),
            ([], False, "n"),
        ):
            with self.subTest(items=items, dry_run=dry_run, answer=answer), \
                 patch.object(pm, "playlist_items", return_value=iter(items)), \
                 patch.object(pm, "request_json", side_effect=[self.track, {"name": "Test"}]) as req, \
                 patch("builtins.input", return_value=answer) as prompt, \
                 contextlib.redirect_stdout(io.StringIO()):
                pm.prepend(self.playlist, self.identifier, "token", dry_run=dry_run)
                self.assertEqual(req.call_count, 2)
                if items or dry_run:
                    prompt.assert_not_called()

    def test_confirmed_prepend_and_verification(self):
        endpoint = f"{pm.API}/playlists/{self.playlist}/items"
        with patch.object(pm, "playlist_items", return_value=iter([])), \
             patch.object(pm, "request_json", side_effect=[
                 self.track, {"name": "Test"}, {"snapshot_id": "abc"},
                 {"items": [{"item": self.track}]},
             ]) as req, patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            pm.prepend(self.playlist, self.identifier, "token")
            self.assertEqual(req.call_args_list[-2:], [
                call(endpoint, token="token", payload={"uris": [self.uri], "position": 0}),
                call(endpoint + "?limit=1", token="token"),
            ])
            self.assertIn("Verified", out.getvalue())

    def test_verification_mismatch(self):
        with patch.object(pm, "playlist_items", return_value=iter([])), \
             patch.object(pm, "request_json", side_effect=[
                 self.track, {}, {"snapshot_id": "abc"}, {"items": [{"item": None}]}
             ]) as req, patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "first item did not match"):
                pm.prepend(self.playlist, self.identifier, "token")
            self.assertEqual(req.call_count, 4)

    def test_scope_selection(self):
        with patch.dict(pm.os.environ, {"SPOTIFY_CLIENT_ID": "test"}), \
             patch.object(pm, "authorize", return_value="token") as auth, \
             patch.object(pm, "prepend"), patch.object(pm, "playlist_items", return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()):
            pm.main([self.playlist])
            auth.assert_called_with("test", pm.READ_SCOPE)
            pm.main([self.playlist, "--prepend", self.identifier, "--dry-run"])
            auth.assert_called_with("test", pm.READ_SCOPE)
            pm.main([self.playlist, "--prepend", self.identifier])
            auth.assert_called_with("test", pm.WRITE_SCOPE)


if __name__ == "__main__":
    unittest.main()

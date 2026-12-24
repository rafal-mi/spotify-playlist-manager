import contextlib
import io
import unittest
from unittest.mock import patch, call, MagicMock
import json
from pathlib import Path
import stat
import tempfile
import time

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


class InsertionTests(unittest.TestCase):
    playlist = "A" * 22
    identifier = "B" * 22
    uri = "spotify:track:" + identifier
    track = {"type": "track", "id": identifier, "uri": uri, "name": "Example",
             "album": {"release_date": "2026-06-15", "release_date_precision": "day"}}

    @staticmethod
    def entry(released, precision="day"):
        return {"item": {"type": "track", "name": released,
                         "album": {"release_date": released, "release_date_precision": precision}}}

    def test_chronological_positions(self):
        items = [self.entry("2026-12-01"), self.entry("2026-06-15"), self.entry("2025-01-01")]
        for candidate, expected in (("2026-12-02", 0), ("2026-10-01", 1),
                                    ("2026-06-15", 1), ("2026-01-01", 2),
                                    ("2024-01-01", 3)):
            with self.subTest(candidate=candidate):
                self.assertEqual(pm.chronological_position(items, self.entry(candidate)),
                                 (expected, 0, 0))

    def test_partial_and_unknown_dates(self):
        items = [self.entry("2026-07", "month"), self.entry("2026-06", "month"),
                 {"item": None}, self.entry("2025", "year")]
        self.assertEqual(pm.chronological_position(items, {"item": self.track}),
                         (1, 0, 2))
        with self.assertRaisesRegex(ValueError, "no usable"):
            pm.chronological_position(items, {"item": None})

    def test_unsorted_playlist_best_fit(self):
        items = [self.entry("2025-01-01"), self.entry("2026-12-01"),
                 self.entry("2026-10-01"), self.entry("2025-09-01")]
        self.assertEqual(pm.chronological_position(items, {"item": self.track}),
                         (3, 1, 0))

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
                pm.insert_track(self.playlist, self.identifier, "token", dry_run=dry_run)
                self.assertEqual(req.call_count, 2)
                if items or dry_run:
                    prompt.assert_not_called()

    def test_confirmed_insertion_and_verification(self):
        endpoint = f"{pm.API}/playlists/{self.playlist}/items"
        with patch.object(pm, "playlist_items", return_value=iter([self.entry("2026-07-01"), self.entry("2026-05-01")])), \
             patch.object(pm, "request_json", side_effect=[
                 self.track, {"name": "Test"}, {"snapshot_id": "abc"},
                 {"items": [{"item": self.track}]},
             ]) as req, patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            pm.insert_track(self.playlist, self.identifier, "token")
            self.assertEqual(req.call_args_list[-2:], [
                call(endpoint, token="token", payload={"uris": [self.uri], "position": 1}),
                call(endpoint + "?limit=1&offset=1", token="token"),
            ])
            self.assertIn("Verified", out.getvalue())

    def test_verification_mismatch(self):
        with patch.object(pm, "playlist_items", return_value=iter([])), \
             patch.object(pm, "request_json", side_effect=[
                 self.track, {}, {"snapshot_id": "abc"}, {"items": [{"item": None}]}
             ]) as req, patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "inserted item did not match"):
                pm.insert_track(self.playlist, self.identifier, "token")
            self.assertEqual(req.call_count, 4)

    def test_scope_selection(self):
        with patch.dict(pm.os.environ, {"SPOTIFY_CLIENT_ID": "test"}), \
             patch.object(pm, "get_access_token", return_value="token") as auth, \
             patch.object(pm, "insert_track"), patch.object(pm, "playlist_items", return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()):
            pm.main([self.playlist])
            auth.assert_called_with("test", pm.READ_SCOPE, reauthorize=False)
            pm.main([self.playlist, "--prepend", self.identifier, "--dry-run"])
            auth.assert_called_with("test", pm.READ_SCOPE, reauthorize=False)
            pm.main([self.playlist, "--prepend", self.identifier])
            auth.assert_called_with("test", pm.WRITE_SCOPE, reauthorize=False)


class TokenCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config" / "tokens.json"
        location = patch.object(pm, "token_cache_path", return_value=self.path)
        location.start()
        self.addCleanup(location.stop)

    def response(self, token="access", refresh="refresh", scope=pm.READ_SCOPE):
        return {"access_token": token, "refresh_token": refresh,
                "expires_in": 3600, "scope": scope}

    def test_first_authorization_and_reuse(self):
        with patch.object(pm, "authorize", return_value=self.response()) as auth:
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "access")
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "access")
            auth.assert_called_once_with("client", pm.READ_SCOPE)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def expire(self):
        cache = pm.load_token_cache(self.path)
        for entry in cache.values():
            entry["expires_at"] = time.time() - 1
        pm.save_token_cache(self.path, cache)

    def test_refresh_and_rotated_token(self):
        with patch.object(pm, "authorize", return_value=self.response()):
            pm.get_access_token("client", pm.READ_SCOPE)
        self.expire()
        with patch.object(pm, "authorize") as auth, \
             patch.object(pm, "request_json", return_value=self.response("new", "rotated")) as req:
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "new")
            auth.assert_not_called()
            req.assert_called_once_with(pm.ACCOUNTS + "/api/token", form={
                "grant_type": "refresh_token", "client_id": "client", "refresh_token": "refresh"})
        self.assertEqual(next(iter(pm.load_token_cache(self.path).values()))["refresh_token"], "rotated")
        self.expire()
        response = self.response("newer")
        del response["refresh_token"]
        with patch.object(pm, "request_json", return_value=response) as req:
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "newer")
            self.assertEqual(req.call_args.kwargs["form"]["refresh_token"], "rotated")
        self.assertEqual(next(iter(pm.load_token_cache(self.path).values()))["refresh_token"], "rotated")

    def test_scope_and_client_separation(self):
        with patch.object(pm, "authorize", side_effect=[
            self.response("read"), self.response("write", scope=pm.WRITE_SCOPE), self.response("other"),
        ]) as auth:
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "read")
            self.assertEqual(pm.get_access_token("client", pm.WRITE_SCOPE), "write")
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "read")
            self.assertEqual(pm.get_access_token("other", pm.READ_SCOPE), "other")
            self.assertEqual(auth.call_count, 3)

    def test_revoked_refresh_authorizes_again(self):
        with patch.object(pm, "authorize", return_value=self.response()):
            pm.get_access_token("client", pm.READ_SCOPE)
        self.expire()
        with patch.object(pm, "request_json", side_effect=pm.SpotifyHTTPError(
            400, "Invalid grant", invalid_grant=True)), \
             patch.object(pm, "authorize", return_value=self.response("renewed")) as auth, \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE), "renewed")
            auth.assert_called_once()

    def test_network_failure_does_not_open_browser(self):
        with patch.object(pm, "authorize", return_value=self.response()):
            pm.get_access_token("client", pm.READ_SCOPE)
        self.expire()
        with patch.object(pm, "request_json", side_effect=RuntimeError("network")), \
             patch.object(pm, "authorize") as auth:
            with self.assertRaisesRegex(RuntimeError, "network"):
                pm.get_access_token("client", pm.READ_SCOPE)
            auth.assert_not_called()

    def test_force_reauthorization(self):
        with patch.object(pm, "authorize", side_effect=[self.response(), self.response("new")]) as auth:
            pm.get_access_token("client", pm.READ_SCOPE)
            self.assertEqual(pm.get_access_token("client", pm.READ_SCOPE, reauthorize=True), "new")
            self.assertEqual(auth.call_count, 2)

    def test_insecure_cache_rejected(self):
        pm.save_token_cache(self.path, {})
        self.path.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "Unsafe token cache"):
            pm.load_token_cache(self.path)


if __name__ == "__main__":
    unittest.main()

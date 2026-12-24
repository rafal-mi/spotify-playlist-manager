import contextlib
import io
from itertools import permutations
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


class SortTests(unittest.TestCase):
    playlist = "A" * 22

    @staticmethod
    def entry(identifier, released, precision="day", added="2026-12-01T00:00:00Z"):
        return {"item": {"type": "track", "uri": "spotify:track:" + identifier,
                         "name": identifier, "album": {"release_date": released,
                                                       "release_date_precision": precision}},
                "added_at": added, "added_by": {"id": "test-user"}}

    def sample(self):
        # The same Spotify URI occurs twice. Keep both occurrences in their
        # original relative order, including their distinct added_at values.
        return [self.entry("old", "2025-01-01"),
                self.entry("duplicate", "2026-07-01", added="2026-12-01T00:00:00Z"),
                {"item": None}, self.entry("newest", "2026-12-01"),
                self.entry("duplicate", "2026-07-01", added="2026-12-02T00:00:00Z")]

    def test_release_order_with_duplicates_and_unknown(self):
        items = self.sample()
        desired = pm.release_order(items)
        self.assertEqual(desired, [3, 1, 2, 4, 0])
        self.assertEqual(pm.release_order([items[i] for i in desired]), list(range(len(items))))

    def test_partial_interval_order(self):
        items = [self.entry("old", "2026-01-01"),
                 self.entry("year", "2026", "year"),
                 self.entry("new", "2026-12-01")]
        self.assertEqual(pm.release_order(items), [1, 2, 0])
        self.assertEqual(pm.release_order([]), [])

    def test_reorder_permutations(self):
        for size in range(6):
            for desired in permutations(range(size)):
                current = list(range(size))
                for start, before, length in pm.reorder_moves(list(desired)):
                    self.assertGreater(start, before)
                    block = current[start:start + length]
                    del current[start:start + length]
                    current[before:before] = block
                self.assertEqual(current, list(desired))
        self.assertEqual(pm.reorder_moves([2, 3, 0, 1]), [(2, 0, 2)])

    def test_put_method(self):
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b'{"snapshot_id":"abc"}')
        payload = {"range_start": 3, "insert_before": 0, "range_length": 1, "snapshot_id": "old"}
        with patch.object(pm, "urlopen", return_value=response) as open_url:
            pm.request_json(pm.API, token="test", method="PUT", payload=payload)
            request = open_url.call_args.args[0]
            self.assertEqual(request.get_method(), "PUT")
            self.assertEqual(json.loads(request.data), payload)

    def test_check_cancel_and_already_sorted(self):
        for apply, sorted_already in ((False, False), (True, False), (True, True)):
            items = self.sample()
            if sorted_already:
                items = [items[i] for i in pm.release_order(items)]
            with self.subTest(apply=apply, sorted_already=sorted_already), \
                 patch.object(pm, "playlist_items", return_value=iter(items)), \
                 patch.object(pm, "request_json", return_value={"snapshot_id": "original"}) as req, \
                 patch("builtins.input", return_value="n") as prompt, \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                pm.sort_playlist(self.playlist, "token", apply=apply)
                self.assertEqual(req.call_count, 2)
                self.assertTrue(all(c.kwargs.get("method") is None for c in req.call_args_list))
                if not apply or sorted_already:
                    prompt.assert_not_called()
                self.assertIn("Already sorted" if sorted_already else "Out of order", out.getvalue())

    def test_apply_and_verify_including_duplicates(self):
        items = self.sample()
        original = items.copy()
        expected = [items[i] for i in pm.release_order(items)]
        version = 0

        def api(url, *, token=None, method=None, payload=None):
            nonlocal version
            if method == "PUT":
                self.assertEqual(set(payload), {"range_start", "insert_before", "range_length", "snapshot_id"})
                self.assertEqual(payload["snapshot_id"], str(version))
                start, before, length = (payload[key] for key in ("range_start", "insert_before", "range_length"))
                block = items[start:start + length]
                del items[start:start + length]
                items[before:before] = block
                version += 1
            return {"snapshot_id": str(version), "name": "Test"}

        with patch.object(pm, "playlist_items", side_effect=lambda *args: iter(items.copy())), \
             patch.object(pm, "request_json", side_effect=api), \
             patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()) as out:
            pm.sort_playlist(self.playlist, "token", apply=True)
        self.assertEqual(items, expected)
        self.assertEqual(len(items), len(original))
        self.assertIn("Verified: all 5 items retained", out.getvalue())

    def test_concurrent_edit_stops_before_write(self):
        with patch.object(pm, "playlist_items", return_value=iter(self.sample())), \
             patch.object(pm, "request_json", side_effect=[
                 {"snapshot_id": "old"}, {"snapshot_id": "old"}, {"snapshot_id": "changed"},
             ]) as req, patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "changed outside"):
                pm.sort_playlist(self.playlist, "token", apply=True)
            self.assertTrue(all(c.kwargs.get("method") is None for c in req.call_args_list))

    def test_failed_verification_after_write(self):
        items = self.sample()
        original = [items[0], items[1]]
        # One reorder request, but the server's returned playlist stays unchanged.
        def api(url, *, token=None, method=None, payload=None):
            return {"snapshot_id": "new" if method == "PUT" else "old"}
        with patch.object(pm, "playlist_items", side_effect=lambda *args: iter(original)), \
             patch.object(pm, "request_json", side_effect=api), \
             patch.object(pm.time, "sleep"), patch("builtins.input", return_value="y"), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "expected post-reorder item order"):
                pm.sort_playlist(self.playlist, "token", apply=True)

    def test_reorder_items_delayed_visibility(self):
        items = self.sample()
        expected = [pm.item_identity(entry) for entry in items]
        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "new"}), \
             patch.object(pm.time, "sleep") as sleep, \
             patch.object(pm, "playlist_items", side_effect=[iter(items[::-1]), iter(items)]), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pm.verify_reorder(self.playlist, "token", "new", expected), items)
            sleep.assert_called_once_with(1)

    def test_reorder_stale_snapshot_but_correct_items(self):
        items = self.sample()
        expected = [pm.item_identity(entry) for entry in items]
        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "old"}), \
             patch.object(pm, "playlist_items", return_value=iter(items)), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pm.verify_reorder(self.playlist, "token", "returned", expected), items)
            self.assertIn("using PUT snapshot", out.getvalue())

    def test_reorder_snapshot_changes_during_read(self):
        items = self.sample()
        expected = [pm.item_identity(entry) for entry in items]
        with patch.object(pm, "playlist_snapshot", side_effect=[
            {"snapshot_id": "old"}, {"snapshot_id": "new"},
            {"snapshot_id": "new"}, {"snapshot_id": "new"},
        ]), patch.object(pm, "playlist_items", side_effect=[iter(items), iter(items)]), \
             patch.object(pm.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pm.verify_reorder(self.playlist, "token", "new", expected), items)
            sleep.assert_called_once_with(1)

    def test_multi_move_with_stale_metadata(self):
        items = self.sample()
        expected = [items[i] for i in pm.release_order(items)]
        version = 0

        def api(url, *, token=None, method=None, payload=None):
            nonlocal version
            if method == "PUT":
                self.assertEqual(payload["snapshot_id"], str(version))
                start, before, length = (payload[key] for key in ("range_start", "insert_before", "range_length"))
                block = items[start:start + length]
                del items[start:start + length]
                items[before:before] = block
                version += 1
                return {"snapshot_id": str(version)}
            return {"snapshot_id": "0"}  # GET metadata deliberately never catches up

        with patch.object(pm, "playlist_items", side_effect=lambda *args: iter(items.copy())), \
             patch.object(pm, "request_json", side_effect=api), \
             patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()) as out:
            pm.sort_playlist(self.playlist, "token", apply=True)
        self.assertEqual(items, expected)
        self.assertGreater(version, 1)
        self.assertIn("Verified: all 5 items retained", out.getvalue())

    def test_scope_and_mutation_selection(self):
        with patch.dict(pm.os.environ, {"SPOTIFY_CLIENT_ID": "test"}), \
             patch.object(pm, "get_access_token", return_value="token") as auth, \
             patch.object(pm, "sort_playlist") as sort:
            for args, scope, apply in ((["--check-order"], pm.READ_SCOPE, False),
                                       (["--sort", "--dry-run"], pm.READ_SCOPE, False),
                                       (["--sort"], pm.WRITE_SCOPE, True)):
                self.assertEqual(pm.main([self.playlist, *args]), 0)
                auth.assert_called_with("test", scope, reauthorize=False)
                sort.assert_called_with(self.playlist, "token", apply=apply)

    def test_incomplete_pagination_detected(self):
        with patch.object(pm, "request_json", return_value={"items": [self.sample()[0]],
                                                            "next": None, "total": 2}):
            with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                list(pm.playlist_items(self.playlist, "token"))


class ArchiveTests(unittest.TestCase):
    source = "A" * 22
    destination = "Z" * 22

    @staticmethod
    def track(number, released, precision="day"):
        return SortTests.entry(f"{number:022d}", released, precision)

    def test_select_release_year_keep_duplicates(self):
        older = self.track(1, "2025-01-03")
        newer = self.track(2, "2025-10", "month")
        other = self.track(3, "2026-03-01")
        unknown = {"item": None}
        local = self.track(4, "2025-06-01")
        local["item"]["is_local"] = True
        selected, blocked, missing = pm.archive_candidates(
            [older, newer, other, older, unknown, local], 2025)
        self.assertEqual(selected, [newer, older, older])
        self.assertEqual(blocked, [local])
        self.assertEqual(missing, [unknown])

    def test_verification_matches_occurrences_not_set(self):
        first, second = self.track(1, "2025-10-01"), self.track(2, "2025-09-01")
        self.assertTrue(pm.same_archive_order([first, second, first], [first, second, first]))
        self.assertFalse(pm.same_archive_order([first, second], [first, second, first]))
        self.assertFalse(pm.same_archive_order([first, first, second], [first, second, first]))
        remapped = self.track(3, "2025-10-01")
        remapped["item"]["linked_from"] = {"uri": first["item"]["uri"]}
        self.assertTrue(pm.same_archive_order([remapped], [first]))

    def test_dry_run_and_cancel_and_existing_title(self):
        items = [self.track(1, "2025-10-01")]
        for apply, existing, answer in ((False, [], "y"), (True, [], "n"),
                                        (True, [{"name": "  premieres 2025 ", "id": "z"}], "y")):
            with self.subTest(apply=apply, existing=existing), \
                 patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "source"}), \
                 patch.object(pm, "playlist_items", side_effect=lambda *args: iter(items)), \
                 patch.object(pm, "current_user_playlists", return_value=iter(existing)), \
                 patch.object(pm, "request_json") as req, patch("builtins.input", return_value=answer) as prompt, \
                 contextlib.redirect_stdout(io.StringIO()):
                pm.archive_year(self.source, 2025, "token", apply=apply)
                req.assert_not_called()
                if not apply or existing:
                    prompt.assert_not_called()

    def test_blocked_track_prevents_archive(self):
        item = self.track(2, "2025-10-01")
        item["item"]["is_local"] = True
        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "source"}), \
             patch.object(pm, "playlist_items", return_value=iter([item])), \
             patch.object(pm, "request_json") as req, patch("builtins.input") as prompt, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            pm.archive_year(self.source, 2025, "token", apply=True)
            req.assert_not_called()
            prompt.assert_not_called()
            self.assertIn("Cannot copy 1", out.getvalue())

    def test_create_and_copy_in_batches_without_source_writes(self):
        original = [self.track(i, "2025-10-01") for i in range(101)]
        original += [original[0], self.track(500, "2026-06-01")]
        archive = []
        by_uri = {entry["item"]["uri"]: entry for entry in original}
        def fetch_items(identifier, token):
            return iter(original.copy() if identifier == self.source else archive.copy())

        def api(url, *, token=None, payload=None):
            if url == pm.API + "/me/playlists":
                self.assertEqual(payload["name"], "Premieres 2025")
                self.assertFalse(payload["public"])
                return {"id": self.destination}
            self.assertEqual(url, f"{pm.API}/playlists/{self.destination}/items")
            archive.extend(by_uri[uri] for uri in payload["uris"])
            return {"snapshot_id": "archive"}

        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "source"}), \
             patch.object(pm, "playlist_items", side_effect=fetch_items), \
             patch.object(pm, "current_user_playlists", side_effect=lambda *args: iter([])), \
             patch.object(pm, "request_json", side_effect=api) as req, \
             patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()) as out:
            pm.archive_year(self.source, 2025, "token", apply=True)
        self.assertEqual(archive, original[:-1])
        self.assertEqual([len(c.kwargs["payload"]["uris"]) for c in req.call_args_list[1:]], [100, 2])
        self.assertIn("Verified archive: 102", out.getvalue())
        self.assertIn("Verified source: all 103", out.getvalue())

    def test_creation_same_as_source_refused(self):
        item = self.track(2, "2025-10-01")
        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "source"}), \
             patch.object(pm, "playlist_items", side_effect=lambda *args: iter([item])), \
             patch.object(pm, "current_user_playlists", side_effect=lambda *args: iter([])), \
             patch.object(pm, "request_json", return_value={"id": self.source}) as req, \
             patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "refusing to write"):
                pm.archive_year(self.source, 2025, "token", apply=True)
            self.assertEqual(req.call_count, 1)

    def test_failed_add_is_not_retried(self):
        item = self.track(2, "2025-10-01")
        with patch.object(pm, "playlist_snapshot", return_value={"snapshot_id": "source"}), \
             patch.object(pm, "playlist_items", side_effect=lambda identifier, *_: iter(
                 [item] if identifier == self.source else [])), \
             patch.object(pm, "current_user_playlists", side_effect=lambda *args: iter([])), \
             patch.object(pm, "request_json", side_effect=[
                 {"id": self.destination}, RuntimeError("timeout"),
             ]) as req, patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "No source write was attempted"):
                pm.archive_year(self.source, 2025, "token", apply=True)
            self.assertEqual(req.call_count, 2)

    def test_delayed_archive_read(self):
        item = self.track(2, "2025-10-01")
        with patch.object(pm, "playlist_items", side_effect=[
            pm.SpotifyHTTPError(404, "not visible"), iter([]), iter([item])
        ]), patch.object(pm.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            pm.verify_archive_items(self.destination, "token", [item])
            self.assertEqual(sleep.call_count, 2)

    def test_scope_and_dry_run(self):
        with patch.dict(pm.os.environ, {"SPOTIFY_CLIENT_ID": "test"}), \
             patch.object(pm, "get_access_token", return_value="token") as auth, \
             patch.object(pm, "archive_year") as archive:
            pm.main([self.source, "--archive-year", "2025", "--dry-run"])
            auth.assert_called_with("test", pm.READ_SCOPE, reauthorize=False)
            archive.assert_called_with(self.source, 2025, "token", apply=False)
            pm.main([self.source, "--archive-year", "2025"])
            auth.assert_called_with("test", pm.WRITE_SCOPE, reauthorize=False)
            archive.assert_called_with(self.source, 2025, "token", apply=True)


class SplitTests(unittest.TestCase):
    source = "A" * 22
    archive = "B" * 22

    def track(self, number, released):
        return ArchiveTests.track(number, released)

    def test_exact_archive_required_and_resume(self):
        older = self.track(1, "2025-01-03")
        newer = self.track(2, "2025-10-01")
        retained = self.track(3, "2026-03-01")
        selected, keep, uris = pm.split_plan([retained, newer, older], [newer, older], 2025)
        self.assertEqual(selected, [newer, older])
        self.assertEqual(keep, [retained])
        self.assertEqual(len(uris), 2)
        with self.assertRaisesRegex(RuntimeError, "Archive does not match"):
            pm.split_plan([retained, newer, older], [newer], 2025)
        with self.assertRaisesRegex(RuntimeError, "Archive does not match"):
            pm.split_plan([retained, older], [newer, older], 2025)
        self.assertEqual(pm.split_plan([retained, older], [newer, older], 2025, resume=True)[0], [older])
        with self.assertRaisesRegex(RuntimeError, "Archive does not match"):
            pm.split_plan([retained, newer], [older], 2025, resume=True)

    def test_reject_duplicate_and_shared_source_uri(self):
        older = self.track(1, "2025-01-03")
        with self.assertRaisesRegex(RuntimeError, "duplicated"):
            pm.split_plan([older, older], [older, older], 2025)
        same_uri = self.track(1, "2026-01-03")
        with self.assertRaisesRegex(RuntimeError, "shares a removal identifier"):
            pm.split_plan([older, same_uri], [older], 2025)

    def test_reject_wrong_year_and_relinked(self):
        older = self.track(1, "2025-01-03")
        other_year = self.track(2, "2026-01-01")
        with self.assertRaisesRegex(RuntimeError, "outside the archive year"):
            pm.split_plan([older], [other_year], 2025)
        relinked = self.track(1, "2025-01-03")
        relinked["item"]["linked_from"] = {"uri": self.track(3, "2025-01-03")["item"]["uri"]}
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            pm.split_plan([relinked], [relinked], 2025)

    def test_dry_run_and_wrong_confirmation(self):
        selected, retained = self.track(1, "2025-01-03"), self.track(2, "2026-03-01")
        def read(id_, token):
            return iter([retained, selected] if id_ == self.source else [selected])
        def snapshot(id_, token):
            return {"snapshot_id": "snap", "name": "Premieres 2026/25" if id_ == self.source else "Premieres 2025"}
        for apply in (False, True):
            with patch.object(pm, "playlist_items", side_effect=read), \
                 patch.object(pm, "playlist_snapshot", side_effect=snapshot), \
                 patch.object(pm, "request_json") as req, patch("builtins.input", return_value="y") as prompt, \
                 contextlib.redirect_stdout(io.StringIO()):
                pm.split_year(self.source, self.archive, 2025, "token", apply=apply)
                req.assert_not_called()
                if not apply:
                    prompt.assert_not_called()

    def test_remove_batches_and_rename_only_source(self):
        archived = [self.track(i, "2025-10-01") for i in range(124)]
        retained = [self.track(200, "2026-03-01"), self.track(201, "2026-02-01")]
        source = retained + archived
        original_archive = archived.copy()
        source_name = "Premieres 2026/25"
        snapshot = 0

        def read(id_, token):
            return iter(source.copy() if id_ == self.source else archived.copy())

        def metadata(id_, token):
            return {"snapshot_id": str(snapshot) if id_ == self.source else "archive",
                    "name": source_name if id_ == self.source else "Premieres 2025"}

        def api(url, *, token=None, method=None, payload=None):
            nonlocal source, snapshot, source_name
            if method == "DELETE":
                self.assertEqual(url, f"{pm.API}/playlists/{self.source}/items")
                self.assertEqual(payload["snapshot_id"], str(snapshot))
                deleted = {entry["uri"] for entry in payload["items"]}
                source = [entry for entry in source if entry["item"]["uri"] not in deleted]
                snapshot += 1
                return {"snapshot_id": str(snapshot)}
            self.assertEqual(method, "PUT")
            self.assertEqual(url, f"{pm.API}/playlists/{self.source}")
            self.assertEqual(payload, {"name": "Premieres 2026"})
            source_name = payload["name"]
            return {}

        with patch.object(pm, "playlist_items", side_effect=read), \
             patch.object(pm, "playlist_snapshot", side_effect=metadata), \
             patch.object(pm, "current_user_playlists", side_effect=lambda *_: iter([])), \
             patch.object(pm, "request_json", side_effect=api) as req, \
             patch("builtins.input", return_value="REMOVE 124"), contextlib.redirect_stdout(io.StringIO()) as out:
            pm.split_year(self.source, self.archive, 2025, "token", apply=True, rename_to="Premieres 2026")
        self.assertEqual(source, retained)
        self.assertEqual(archived, original_archive)
        self.assertEqual([len(c.kwargs["payload"]["items"]) for c in req.call_args_list[:2]], [100, 24])
        self.assertEqual(source_name, "Premieres 2026")
        self.assertIn("Verified archive: all 124", out.getvalue())

    def test_archive_changed_before_removal(self):
        selected = self.track(1, "2025-01-03")
        calls = 0
        def read(id_, token):
            nonlocal calls
            if id_ == self.source:
                return iter([selected])
            calls += 1
            return iter([selected] if calls == 1 else [])
        def snapshot(id_, token):
            return {"snapshot_id": "snap", "name": "Premieres 2025" if id_ == self.archive else "Source"}
        with patch.object(pm, "playlist_items", side_effect=read), \
             patch.object(pm, "playlist_snapshot", side_effect=snapshot), \
             patch.object(pm, "request_json") as req, patch("builtins.input", return_value="REMOVE 1"), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Archive contents changed"):
                pm.split_year(self.source, self.archive, 2025, "token", apply=True)
            req.assert_not_called()

    def test_rename_response_empty_body(self):
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b"")
        with patch.object(pm, "urlopen", return_value=response):
            self.assertEqual(pm.request_json(pm.API, token="test", method="PUT", payload={"name": "Name"}), {})

    def test_cli_scopes(self):
        with patch.dict(pm.os.environ, {"SPOTIFY_CLIENT_ID": "test"}), \
             patch.object(pm, "get_access_token", return_value="token") as auth, \
             patch.object(pm, "split_year") as split:
            args = [self.source, "--split-year", "2025", "--archive-playlist", self.archive,
                    "--rename-to", "Premieres 2026"]
            self.assertEqual(pm.main(args + ["--dry-run"]), 0)
            auth.assert_called_with("test", pm.READ_SCOPE, reauthorize=False)
            split.assert_called_with(self.source, self.archive, 2025, "token",
                                     apply=False, rename_to="Premieres 2026", resume=False)
            self.assertEqual(pm.main(args), 0)
            auth.assert_called_with("test", pm.WRITE_SCOPE, reauthorize=False)


if __name__ == "__main__":
    unittest.main()

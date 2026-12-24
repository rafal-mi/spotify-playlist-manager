"""Inspect, edit, sort or archive Spotify playlists using OAuth PKCE."""
import argparse
import base64
from calendar import monthrange
from collections import Counter
from datetime import date
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
import webbrowser

REDIRECT_URI = "http://127.0.0.1:8888/callback"
ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
READ_SCOPE = "playlist-read-private"
WRITE_SCOPE = READ_SCOPE + " playlist-modify-public playlist-modify-private"


def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def spotify_id(value, kind):
    prefix = f"spotify:{kind}:"
    if value.startswith(prefix):
        value = value.removeprefix(prefix)
    elif value.startswith("https://"):
        url = urlsplit(value)
        parts = url.path.strip("/").split("/")
        if url.netloc != "open.spotify.com" or len(parts) != 2 or parts[0] != kind:
            raise ValueError(f"Expected a Spotify {kind} link.")
        value = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9]{22}", value):
        raise ValueError(f"Expected a 22-character Spotify {kind} ID, URI or URL.")
    return value


def playlist_id(value):
    return spotify_id(value, "playlist")


def track_id(value):
    return spotify_id(value, "track")


class SpotifyHTTPError(RuntimeError):
    def __init__(self, status, message, *, invalid_grant=False):
        super().__init__(message)
        self.status = status
        self.invalid_grant = invalid_grant


def request_json(url, *, token=None, form=None, payload=None, method=None):
    if form is not None and payload is not None:
        raise ValueError("Choose either form or JSON data.")
    headers = {"Accept": "application/json"}
    if url.startswith(API + "/") and method in (None, "GET") and form is None and payload is None:
        headers["Cache-Control"] = "no-cache"
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if form is not None:
        data = urlencode(form).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(url, data=data, headers=headers, method=method), timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else {}
    except HTTPError as exc:
        # Never include credentials or request bodies in error messages.
        hint = ""
        if exc.code == 403:
            hint = " Check app access, playlist ownership and permissions."
        elif exc.code == 429:
            hint = " Rate limit reached; try again later."
        invalid_grant = False
        if url == f"{ACCOUNTS}/api/token" and exc.code == 400:
            try:
                invalid_grant = json.loads(exc.read(16384)).get("error") == "invalid_grant"
            except (ValueError, AttributeError, OSError):
                pass
        raise SpotifyHTTPError(exc.code, f"Spotify returned HTTP {exc.code}.{hint}",
                               invalid_grant=invalid_grant) from None
    except URLError as exc:
        raise RuntimeError(f"Network request failed: {exc.reason}") from None


def authorize(client_id, scope=READ_SCOPE):
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # The callback URL contains a temporary authorization code.

        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path != "/callback" or not secrets.compare_digest(
                params.get("state", [""])[0], state
            ):
                self.send_error(400, "Invalid callback")
                return
            code = params.get("code", [""])[0]
            if code and "error" not in params:
                result["code"] = code
                message = b"Authorization received. You can close this tab."
            else:
                result["error"] = True
                message = b"Authorization failed or was declined. Return to the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(message)

    query = urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": scope,
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": pkce_challenge(verifier),
    })
    url = f"{ACCOUNTS}/authorize?{query}"
    with HTTPServer(("127.0.0.1", 8888), Callback) as server:
        server.timeout = 1
        print(f"Authorize playlist access ({scope}) in your browser:", file=sys.stderr)
        print(url, file=sys.stderr)
        webbrowser.open(url)
        deadline = time.monotonic() + 180
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if "code" not in result:
        raise RuntimeError("Authorization was declined or timed out.")
    response = request_json(f"{ACCOUNTS}/api/token", form={
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "code": result["code"],
        "code_verifier": verifier,
    })
    return response


def token_cache_path():
    return Path.home() / ".config" / "spotify-playlist-manager" / "tokens.json"


def check_private(path, *, directory=False):
    info = path.lstat()
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not correct_type or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"Unsafe token cache permissions or file type: {path}")


def load_token_cache(path):
    if not path.parent.exists():
        return {}
    check_private(path.parent, directory=True)
    try:
        # On Ubuntu, O_NOFOLLOW prevents a symlink from being opened.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r", encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError(f"Unsafe token cache permissions or file type: {path}")
        try:
            entries = json.load(file)
        except ValueError:
            raise RuntimeError(f"Invalid token cache: {path}. Remove it to authorize again.") from None
        if not isinstance(entries, dict):
            raise RuntimeError(f"Invalid token cache: {path}. Remove it to authorize again.")
        return entries


def save_token_cache(path, entries):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private(path.parent, directory=True)
    if path.exists() or path.is_symlink():
        check_private(path)
    # Write a complete new file with mode 0600, then atomically replace it.
    fd, temporary = tempfile.mkstemp(prefix=".tokens-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump(entries, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def token_entry(response, requested_scope, previous=None):
    """Keep the former refresh token if Spotify does not return a replacement."""
    previous = previous or {}
    scope = response.get("scope", previous.get("scope", requested_scope))
    required = set(requested_scope.split())
    if not required.issubset(set(scope.split())):
        raise RuntimeError("Spotify did not grant the requested permissions.")
    token = response.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("Spotify did not return an access token.")
    expires_in = response.get("expires_in")
    if not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise RuntimeError("Spotify did not return a valid token lifetime.")
    return {
        "access_token": token,
        "refresh_token": response.get("refresh_token") or previous.get("refresh_token"),
        "expires_at": time.time() + expires_in,
        "scope": scope,
    }


def get_access_token(client_id, scope, *, reauthorize=False):
    path = token_cache_path()
    cache = load_token_cache(path)
    # Keep read-only and write-capable authorizations separate, including
    # their refresh tokens. Also isolate different registered client IDs.
    key = f"{client_id}:{' '.join(sorted(scope.split()))}"
    previous = cache.get(key, {})
    if not isinstance(previous, dict):
        previous = {}
    if not reauthorize and set(scope.split()).issubset(set(previous.get("scope", "").split())):
        if previous.get("access_token") and previous.get("expires_at", 0) > time.time() + 60:
            return previous["access_token"]
        if previous.get("refresh_token"):
            try:
                response = request_json(f"{ACCOUNTS}/api/token", form={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": previous["refresh_token"],
                })
            except SpotifyHTTPError as exc:
                if not exc.invalid_grant:
                    raise
                print("Refresh token is no longer valid. Authorize again.", file=sys.stderr)
            else:
                entry = token_entry(response, scope, previous)
                cache[key] = entry
                save_token_cache(path, cache)
                return entry["access_token"]

    response = authorize(client_id, scope)
    entry = token_entry(response, scope)
    cache[key] = entry
    save_token_cache(path, cache)
    return entry["access_token"]


def paged_items(url, token):
    seen = set()
    count = 0
    total = None
    while url:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "api.spotify.com":
            raise RuntimeError("Unexpected pagination URL.")
        if url in seen:
            raise RuntimeError("Repeated pagination URL.")
        seen.add(url)
        page = request_json(url, token=token)
        if "offset" in page and page["offset"] != count:
            raise RuntimeError("Unexpected playlist page offset.")
        if "total" in page:
            if total is not None and total != page["total"]:
                raise RuntimeError("Playlist item count changed during pagination.")
            total = page["total"]
        for entry in page["items"]:
            count += 1
            yield entry
        url = page.get("next")
    if total is not None and count != total:
        raise RuntimeError("Incomplete playlist read.")


def playlist_items(identifier, token):
    return paged_items(f"{API}/playlists/{identifier}/items?limit=100&additional_types=track,episode", token)


def current_user_playlists(token):
    return paged_items(f"{API}/me/playlists?limit=50", token)


def describe(entry):
    # Current API uses item; accept the older track field as well.
    track = entry.get("item", entry.get("track")) or {}
    if track.get("type") != "track":
        return ("Unknown", "-", track.get("name") or "[unavailable or non-track item]", "-", "-")
    album = track.get("album") or {}
    date = album.get("release_date") or "Unknown"
    precision = album.get("release_date_precision") or "-"
    artists = ", ".join(a["name"] for a in track.get("artists", []) if a.get("name"))
    return (date, precision, track.get("name") or "[unnamed]", artists or "-",
            (track.get("external_urls") or {}).get("spotify") or "-")


def print_report(items):
    counts = Counter()
    print("No. | Album release | Precision | Track | Artist | Spotify URL")
    for number, entry in enumerate(items, 1):
        date, precision, title, artists, url = describe(entry)
        year = date[:4] if re.match(r"^\d{4}(?:-|$)", date) else "Unknown"
        counts[year] += 1
        print(f"{number:4} | {date:13} | {precision:9} | {title} | {artists} | {url}")
    print("\nCounts by album release year (not necessarily original song premiere):")
    for year, count in sorted(counts.items()):
        print(f"  {year}: {count}")
    print(f"Total items: {sum(counts.values())}")


def track_identifiers(track):
    """IDs available on a catalog item, including the original if relinked."""
    return {value for value in (track.get("uri"), track.get("id"),
                               (track.get("linked_from") or {}).get("uri"),
                               (track.get("linked_from") or {}).get("id")) if value}


def matches_track(entry, identifiers):
    track = entry.get("item", entry.get("track")) or {}
    return bool(track_identifiers(track) & identifiers)


def release_interval(entry):
    """Return the possible album release date range, or None if unknown."""
    track = entry.get("item", entry.get("track")) or {}
    if track.get("type") != "track":
        return None
    album = track.get("album") or {}
    value = album.get("release_date") or ""
    precision = album.get("release_date_precision")
    try:
        if precision == "day" and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            day = date.fromisoformat(value)
            return day, day
        if precision == "month" and re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            year, month = map(int, value.split("-"))
            return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        if precision == "year" and re.fullmatch(r"[0-9]{4}", value):
            year = int(value)
            return date(year, 1, 1), date(year, 12, 31)
    except ValueError:
        pass
    return None


def chronological_position(items, new_entry):
    """Return (position, conflicts, uncertain).

    For a newest-first playlist, a wrong-side item is either definitely
    newer but after the insertion point, or definitely older but before it.
    Choose the earliest position minimizing such conflicts, preserving
    existing order. Overlapping date ranges are not artificially ordered.
    """
    interval = release_interval(new_entry)
    if interval is None:
        raise ValueError("The new track has no usable album release date.")
    low, high = interval
    relations = []
    uncertain = 0
    for entry in items:
        current = release_interval(entry)
        if current is None:
            relations.append(0)
            uncertain += 1
        elif current[0] > high:
            relations.append(1)  # definitely newer
        elif current[1] < low:
            relations.append(-1)  # definitely older
        else:
            relations.append(0)
            if current[0] != current[1] or low != high:
                uncertain += 1
    # At position zero all newer items are on the wrong side.
    conflicts = relations.count(1)
    best_position, best_conflicts = 0, conflicts
    for position, relation in enumerate(relations, 1):
        # Crossing a newer item removes a conflict; crossing an older one adds it.
        conflicts -= relation
        if conflicts < best_conflicts:
            best_position, best_conflicts = position, conflicts
    return best_position, best_conflicts, uncertain


def insert_track(playlist, identifier, token, *, dry_run=False):
    uri = f"spotify:track:{identifier}"
    track = request_json(f"{API}/tracks/{identifier}", token=token)
    target = request_json(f"{API}/playlists/{playlist}", token=token)
    identifiers = track_identifiers(track) | {identifier, uri}
    new_entry = {"item": track}
    released, precision, title, artists, url = describe(new_entry)
    print(f"Track: {artists} — {title}")
    print(f"Track URL: {url}")
    print(f"Album release date: {released} ({precision})")
    print(f"Playlist: {target.get('name') or playlist}")
    print(f"Playlist URL: https://open.spotify.com/playlist/{playlist}")
    items = list(playlist_items(playlist, token))
    if any(matches_track(entry, identifiers) for entry in items):
        print("Track already exists in this playlist. Nothing changed.")
        return
    position, conflicts, uncertain = chronological_position(items, new_entry)
    print(f"Position: {position} (playlist item {position + 1})")
    for label, index in (("Above", position - 1), ("Below", position)):
        if 0 <= index < len(items):
            other_date, _, other_title, other_artists, _ = describe(items[index])
            print(f"{label}: {other_date} | {other_artists} — {other_title}")
    if uncertain:
        print(f"Note: {uncertain} existing item(s) have unknown or overlapping release dates.")
    if conflicts:
        print(f"Warning: no exact chronological position exists without reordering; "
              f"the best position still has {conflicts} conflicting release date(s).")
    if dry_run:
        print("Dry run: nothing changed.")
        return
    try:
        answer = input("Insert this track at the displayed position? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Cancelled. Nothing changed.")
        return
    # Spotify interprets position as a zero-based index. Do not retry POST
    # automatically: a timeout can occur after the server has committed it.
    endpoint = f"{API}/playlists/{playlist}/items"
    try:
        response = request_json(endpoint, token=token,
                                payload={"uris": [uri], "position": position})
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeError(f"Add not confirmed: {exc} Inspect the playlist before retrying.") from None
    print(f"Spotify accepted the addition (snapshot: {response.get('snapshot_id', 'unknown')}).")
    try:
        found = request_json(endpoint + f"?limit=1&offset={position}", token=token)["items"]
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        raise RuntimeError(f"Addition accepted but verification failed: {exc}. Check Spotify.") from None
    if not found or not matches_track(found[0], identifiers):
        raise RuntimeError("Addition accepted but inserted item did not match. Check Spotify; do not retry blindly.")
    print(f"Verified: the track is at position {position} (playlist item {position + 1}).")


def release_order(items):
    """Desired permutation of original positions, newest known release first.

    Unknown-date items stay in their original slots. Date intervals are
    compared only when definitely disjoint. Pick the earliest original
    eligible item to keep equal and overlapping dates stable where possible.
    """
    intervals = {index: release_interval(entry) for index, entry in enumerate(items)}
    slots = [index for index, interval in intervals.items() if interval is not None]
    remaining = slots.copy()
    result = list(range(len(items)))
    for slot in slots:
        newest_lower_bound = max(intervals[index][0] for index in remaining)
        chosen = next(index for index in remaining
                      if intervals[index][1] >= newest_lower_bound)
        result[slot] = chosen
        remaining.remove(chosen)
    return result


def reorder_moves(desired):
    """Generate backward moves of contiguous blocks in Spotify's coordinates.

    Values are ORIGINAL positions rather than URIs, so duplicate tracks are
    distinct occurrences. Simulate every move to keep subsequent indices valid.
    """
    current = list(range(len(desired)))
    if sorted(desired) != current:
        raise ValueError("Expected a permutation of all playlist positions.")
    moves = []
    position = 0
    while position < len(current):
        if current[position] == desired[position]:
            position += 1
            continue
        start = current.index(desired[position], position + 1)
        length = 1
        while (start + length < len(current)
               and current[start + length] == desired[position + length]):
            length += 1
        moves.append((start, position, length))
        block = current[start:start + length]
        del current[start:start + length]
        current[position:position] = block
        position += length
    return moves


def item_identity(entry):
    """Stable identifiers and addition metadata for post-reorder verification."""
    track = entry.get("item", entry.get("track")) or {}
    return (track.get("uri") or track.get("id"), track.get("type"),
            entry.get("added_at"), (entry.get("added_by") or {}).get("id"),
            entry.get("is_local", track.get("is_local")))


def playlist_snapshot(playlist, token):
    result = request_json(f"{API}/playlists/{playlist}?fields=name,snapshot_id", token=token)
    if not result.get("snapshot_id"):
        raise RuntimeError("Spotify did not return a playlist snapshot ID.")
    return result


def verify_reorder(playlist, token, returned, expected, *, method="PUT"):
    """Verify every acknowledged move against the complete item sequence.

    Playlist metadata may expose an older snapshot for a while after PUT.
    Never use a stale GET snapshot in place of the most recent acknowledged
    PUT snapshot. Require the exact expected item order and a stable read
    snapshot (even if it still differs from the acknowledged write ID).
    """
    delays = (0, 1, 2, 4, 8, 15, 20)
    last_difference = "snapshot changed during the read"
    for delay in delays:
        if delay:
            print(f"Waiting {delay}s for Spotify's playlist read to catch up...", flush=True)
            time.sleep(delay)
        before = playlist_snapshot(playlist, token)["snapshot_id"]
        actual = list(playlist_items(playlist, token))
        after = playlist_snapshot(playlist, token)["snapshot_id"]
        identities = [item_identity(entry) for entry in actual]
        if before == after and identities == expected:
            if after != returned:
                print(f"Verified item order despite differing metadata snapshot; using {method} snapshot.")
            return actual
        if before != after:
            last_difference = "snapshot changed during the read"
        elif len(identities) != len(expected):
            last_difference = f"expected {len(expected)} items, read {len(identities)}"
        else:
            index = next(i for i, (a, b) in enumerate(zip(identities, expected)) if a != b)
            last_difference = f"item order or addition metadata differs at position {index + 1}"
    raise RuntimeError(f"Spotify did not expose the expected post-reorder item order ({last_difference}); "
                       "the last acknowledged move may already be applied.")


def sort_playlist(playlist, token, *, apply=False):
    target = playlist_snapshot(playlist, token)
    snapshot = target["snapshot_id"]
    print(f"Playlist: {target.get('name') or playlist}")
    print(f"Playlist URL: https://open.spotify.com/playlist/{playlist}")
    items = list(playlist_items(playlist, token))
    if playlist_snapshot(playlist, token)["snapshot_id"] != snapshot:
        raise RuntimeError("Playlist changed during reading. Run the check again.")

    desired = release_order(items)
    moves = reorder_moves(desired)
    unknown = sum(release_interval(entry) is None for entry in items)
    partial = sum(1 for entry in items if (interval := release_interval(entry))
                  and interval[0] != interval[1])
    print(f"Total items: {len(items)}")
    if unknown:
        print(f"Unknown dates: {unknown} (kept in original positions).")
    if partial:
        print(f"Partial dates: {partial} (overlapping ranges are not strictly ordered).")
    if not moves:
        print("Already sorted (newest known releases first). No changes needed.")
        return

    changed = sum(index != original for index, original in enumerate(desired))
    print(f"Out of order: {changed} item(s) would change position; {len(moves)} reorder request(s).")
    print("Proposed position changes (original -> new):")
    shown = 0
    for new, old in enumerate(desired):
        if new == old:
            continue
        if shown == 15:
            print(f"... {changed - shown} more position changes.")
            break
        released, _, title, artists, _ = describe(items[old])
        print(f"  {old + 1:4} -> {new + 1:4} | {released} | {artists} — {title}")
        shown += 1

    if not apply:
        print("Check only: nothing changed.")
        return

    try:
        answer = input("Apply this sort without removing any items? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Cancelled. Nothing changed.")
        return

    endpoint = f"{API}/playlists/{playlist}/items"
    completed = 0
    current = [item_identity(entry) for entry in items]
    try:
        # Before the first write, check the version the user just reviewed.
        # Subsequent writes use the latest acknowledged snapshot and a full,
        # immediately preceding readback of the expected positions.
        if playlist_snapshot(playlist, token)["snapshot_id"] != snapshot:
            raise RuntimeError("Playlist changed outside this operation.")
        for start, before, length in moves:
            response = request_json(endpoint, token=token, method="PUT", payload={
                "range_start": start,
                "insert_before": before,
                "range_length": length,
                "snapshot_id": snapshot,
            })
            returned = response["snapshot_id"]
            if not returned:
                raise RuntimeError("Spotify did not return the new snapshot ID.")
            completed += 1
            block = current[start:start + length]
            del current[start:start + length]
            current[before:before] = block
            actual = verify_reorder(playlist, token, returned, current)
            snapshot = returned
            print(f"Reordered and verified block {completed}/{len(moves)}.", flush=True)
        expected = [item_identity(items[index]) for index in desired]
        observed = [item_identity(entry) for entry in actual]
        if Counter(expected) != Counter(observed):
            raise RuntimeError("Final item count or item identities differ from the original playlist.")
        if expected != observed or release_order(actual) != list(range(len(actual))):
            raise RuntimeError("Final order does not match the proposed release order.")
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        raise RuntimeError(f"Sort not fully verified ({completed}/{len(moves)} moves acknowledged): "
                           f"{exc} Run --check-order before trying again.") from None
    print(f"Verified: all {len(items)} items retained, in newest-known-release order.")


def archive_track_uri(entry):
    """Return a Spotify catalog track URI that can be copied, or None."""
    item = entry.get("item", entry.get("track")) or {}
    if item.get("type") != "track" or item.get("is_local") or entry.get("is_local"):
        return None
    original = item.get("linked_from") or {}
    for uri in (original.get("uri"), item.get("uri")):
        if isinstance(uri, str) and re.fullmatch(r"spotify:track:[A-Za-z0-9]{22}", uri):
            return uri
    identifier = original.get("id") or item.get("id")
    if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9]{22}", identifier):
        return f"spotify:track:{identifier}"
    return None


def archive_candidates(items, year):
    """Select all known releases of a year, retaining duplicate occurrences."""
    selected, blocked, unknown = [], [], []
    for entry in items:
        interval = release_interval(entry)
        if interval is None:
            unknown.append(entry)
        elif interval[0].year == year and interval[1].year == year:
            if archive_track_uri(entry) is None:
                blocked.append(entry)
            else:
                selected.append(entry)
    # The source normally is sorted already; keep equal-date order stable.
    selected = [selected[index] for index in release_order(selected)]
    return selected, blocked, unknown


def same_archive_order(actual, expected):
    if len(actual) != len(expected):
        return False
    return all(matches_track(entry, track_identifiers(source.get("item", source.get("track")) or {})
                             | {archive_track_uri(source)})
               for entry, source in zip(actual, expected))


def verify_archive_items(archive, token, expected):
    """Only retry reads, never an ambiguous creation or add request."""
    for delay in (0, 1, 2, 4, 8, 15, 20):
        if delay:
            print(f"Waiting {delay}s for the archive read to catch up...", flush=True)
            time.sleep(delay)
        try:
            actual = list(playlist_items(archive, token))
        except SpotifyHTTPError as exc:
            if exc.status != 404:
                raise
            continue
        if same_archive_order(actual, expected):
            return
    raise RuntimeError("Archive contents do not match the expected track occurrences and order.")


def archive_year(playlist, year, token, *, apply=False):
    if not 1 <= year <= 9999:
        raise ValueError("Invalid archive year.")
    source = playlist_snapshot(playlist, token)
    items = list(playlist_items(playlist, token))
    if playlist_snapshot(playlist, token)["snapshot_id"] != source["snapshot_id"]:
        raise RuntimeError("Source playlist changed while reading. Run the preview again.")
    expected_source = [item_identity(entry) for entry in items]
    selected, blocked, unknown = archive_candidates(items, year)
    title = f"Premieres {year}"
    print(f"Source: {source.get('name') or playlist}")
    print(f"Source URL: https://open.spotify.com/playlist/{playlist}")
    print(f"Source total: {len(items)}")
    print(f"Destination: {title} (new private playlist)")
    print(f"Selected {year} tracks: {len(selected)} (including duplicate occurrences)")
    for i, entry in enumerate(selected, 1):
        released, precision, name, artists, url = describe(entry)
        print(f"  {i:3} | {released} ({precision}) | {artists} — {name} | {url}")
    print(f"Unknown release dates or non-track items: {len(unknown)} (not selected).")
    for entry in unknown:
        _, _, name, artists, url = describe(entry)
        print(f"  Unknown | {artists} — {name} | {url}")
    if blocked:
        print(f"Cannot copy {len(blocked)} known {year} track(s) without usable catalog URIs:")
        for entry in blocked:
            released, _, name, artists, url = describe(entry)
            print(f"  {released} | {artists} — {name} | {url}")
    print("Selection is based on album release year, not date added or original premiere.")
    print("The source will remain unchanged; copied tracks receive new date-added timestamps.")
    if not selected or blocked:
        print("No archive created: no copyable tracks or blocked candidates. Review the report.")
        return
    matches = [p for p in current_user_playlists(token)
               if p and p.get("name", "").strip().casefold() == title.casefold()]
    if matches:
        print("An existing playlist with this name was found; it will not be overwritten:")
        for match in matches:
            print(f"  https://open.spotify.com/playlist/{match.get('id', '')}")
        return
    if not apply:
        print("Dry run: nothing changed.")
        return
    try:
        answer = input(f"Create {title} and copy {len(selected)} track occurrence(s)? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Cancelled. Nothing changed.")
        return

    # Recheck source contents and the name before creating the destination.
    if playlist_snapshot(playlist, token)["snapshot_id"] != source["snapshot_id"]:
        raise RuntimeError("Source changed since preview. Run the archive preview again.")
    if [item_identity(entry) for entry in playlist_items(playlist, token)] != expected_source:
        raise RuntimeError("Source contents changed since preview. Run the archive preview again.")
    if any(p and p.get("name", "").strip().casefold() == title.casefold()
           for p in current_user_playlists(token)):
        raise RuntimeError("A playlist with the destination name now exists. Nothing created.")
    try:
        created = request_json(f"{API}/me/playlists", token=token, payload={
            "name": title, "public": False,
            "description": f"Premieres from {year}, archived by album release date.",
        })
        destination = playlist_id(created["id"])
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        raise RuntimeError(f"Creation not confirmed: {exc} Check Spotify for {title} before retrying.") from None
    if destination == playlist:
        raise RuntimeError("Spotify returned the source playlist ID; refusing to write.")
    print(f"Created: https://open.spotify.com/playlist/{destination}", flush=True)

    copied = 0
    try:
        # A newly created playlist should be empty; guard against unexpected contents.
        verify_archive_items(destination, token, [])
        for start in range(0, len(selected), 100):
            batch = selected[start:start + 100]
            response = request_json(f"{API}/playlists/{destination}/items", token=token,
                                    payload={"uris": [archive_track_uri(entry) for entry in batch]})
            if not response.get("snapshot_id"):
                raise RuntimeError("Spotify did not return an addition snapshot ID.")
            copied += len(batch)
            verify_archive_items(destination, token, selected[:copied])
            print(f"Copied and verified {copied}/{len(selected)}.", flush=True)
        if [item_identity(entry) for entry in playlist_items(playlist, token)] != expected_source:
            raise RuntimeError("Source contents no longer match the original read (possible external edit).")
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        raise RuntimeError(f"Archive not fully verified ({copied} copied items acknowledged): {exc} "
                           f"Inspect https://open.spotify.com/playlist/{destination} before retrying. "
                           "No source write was attempted.") from None
    print(f"Verified archive: {len(selected)} track occurrence(s), in release-date order.")
    print(f"Verified source: all {len(items)} original items retained, in original order.")


def removal_uri(entry):
    """Use only the exact, unambiguous source catalog URI for deletion."""
    track = entry.get("item", entry.get("track")) or {}
    uri = track.get("uri")
    if archive_track_uri(entry) != uri or not uri:
        return None
    original = track.get("linked_from") or {}
    if original.get("uri") and original["uri"] != uri:
        return None
    if original.get("id") and original["id"] != uri.rsplit(":", 1)[-1]:
        return None
    return uri


def archive_contains_candidates(archive, selected):
    """Verify an ordered subsequence, for explicitly resumed cleanup only."""
    index = 0
    for entry in archive:
        if index < len(selected) and same_archive_order([entry], [selected[index]]):
            index += 1
    return index == len(selected)


def split_plan(items, archived, year, *, resume=False):
    selected, blocked, _unknown = archive_candidates(items, year)
    if blocked:
        raise RuntimeError("Some selected tracks cannot be copied or safely removed.")
    if not archived or any((interval := release_interval(entry)) is None
                           or interval[0].year != year or interval[1].year != year
                           for entry in archived):
        raise RuntimeError("The destination is empty or contains items outside the archive year.")
    if release_order(archived) != list(range(len(archived))):
        raise RuntimeError("The destination archive is not in release-date order.")
    verified = (archive_contains_candidates(archived, selected) if resume
                else same_archive_order(archived, selected))
    if not verified:
        raise RuntimeError("Archive does not match the selected source occurrences. No removal allowed.")
    uris = [removal_uri(entry) for entry in selected]
    if None in uris or len(set(uris)) != len(uris):
        raise RuntimeError("Selected URIs are ambiguous or duplicated; refusing URI-based removal.")
    source_ids = {id(entry) for entry in selected}
    retained = [entry for entry in items if id(entry) not in source_ids]
    aliases = set().union(*(track_identifiers(entry.get("item", entry.get("track")) or {})
                            for entry in selected))
    if any(matches_track(entry, aliases) for entry in retained):
        raise RuntimeError("A retained item shares a removal identifier. No removal allowed.")
    return selected, retained, uris


def check_rename_name(playlist, token, name):
    if any(p and p.get("id") != playlist
           and p.get("name", "").strip().casefold() == name.strip().casefold()
           for p in current_user_playlists(token)):
        raise RuntimeError("Another playlist already has the requested new source name.")


def split_year(playlist, archive, year, token, *, apply=False, rename_to=None, resume=False):
    if playlist == archive:
        raise ValueError("Source and archive must be different playlists.")
    source = playlist_snapshot(playlist, token)
    archive_info = playlist_snapshot(archive, token)
    if archive_info.get("name") != f"Premieres {year}":
        raise RuntimeError(f"Destination must be named Premieres {year}. No changes made.")
    items = list(playlist_items(playlist, token))
    archived = list(playlist_items(archive, token))
    if (playlist_snapshot(playlist, token)["snapshot_id"] != source["snapshot_id"]
            or playlist_snapshot(archive, token)["snapshot_id"] != archive_info["snapshot_id"]):
        raise RuntimeError("A playlist changed during reading. Run the preview again.")
    selected, retained, uris = split_plan(items, archived, year, resume=resume)
    original_identities = [item_identity(entry) for entry in items]
    archive_identities = [item_identity(entry) for entry in archived]

    retained_years = Counter(str(interval[0].year) if (interval := release_interval(entry)) else "Unknown"
                             for entry in retained)
    if rename_to:
        match = re.fullmatch(r"Premieres ([0-9]{4})", rename_to.strip(), re.IGNORECASE)
        if match and retained_years and set(retained_years) != {match.group(1)}:
            raise RuntimeError(f"The retained release years {dict(retained_years)} do not match {rename_to}.")
        check_rename_name(playlist, token, rename_to)
    print(f"Source: {source.get('name') or playlist} ({len(items)} items)")
    print(f"Source URL: https://open.spotify.com/playlist/{playlist}")
    print(f"Verified archive: {archive_info['name']} ({len(archived)} items)")
    print(f"Archive URL: https://open.spotify.com/playlist/{archive}")
    print(f"Remove from source: {len(uris)} archived {year} tracks.")
    print(f"Retain in source: {len(retained)} items in their original order.")
    for retained_year, count in sorted(retained_years.items()):
        print(f"  Retained {retained_year}: {count}")
    print("Archive remains untouched. Removing source occurrences loses their original date-added timestamps.")
    if resume:
        print("Resume mode: archive contains every remaining selected occurrence in order.")
    if rename_to:
        print(f"Rename source only, after verification: {rename_to}")
    for i, entry in enumerate(selected, 1):
        released, _, title, artists, _ = describe(entry)
        print(f"  {i:3} | {released} | {artists} — {title}")
    if not apply:
        print("Dry run: nothing changed.")
        return
    if not uris and not rename_to:
        print("Nothing to remove or rename.")
        return
    confirmation = f"REMOVE {len(uris)}" if uris else "RENAME"
    try:
        answer = input(f"Type {confirmation} to confirm the displayed changes: ")
    except EOFError:
        answer = ""
    if answer.strip() != confirmation:
        print("Cancelled. Nothing changed.")
        return

    if playlist_snapshot(playlist, token)["snapshot_id"] != source["snapshot_id"]:
        raise RuntimeError("Source changed since preview. No removal attempted.")
    if [item_identity(entry) for entry in playlist_items(playlist, token)] != original_identities:
        raise RuntimeError("Source contents changed since preview. No removal attempted.")
    if rename_to:
        check_rename_name(playlist, token, rename_to)
    snapshot = source["snapshot_id"]
    remaining = items.copy()
    removed = 0
    try:
        for i in range(0, len(uris), 100):
            if [item_identity(entry) for entry in playlist_items(archive, token)] != archive_identities:
                raise RuntimeError("Archive contents changed. Stopping before the next removal.")
            batch = uris[i:i + 100]
            batch_set = set(batch)
            planned_remaining = [entry for entry in remaining if removal_uri(entry) not in batch_set]
            if len(remaining) - len(planned_remaining) != len(batch):
                raise RuntimeError("Removal plan no longer matches the expected occurrence count.")
            result = request_json(f"{API}/playlists/{playlist}/items", token=token, method="DELETE",
                                  payload={"items": [{"uri": uri} for uri in batch],
                                           "snapshot_id": snapshot})
            snapshot = result["snapshot_id"]
            if not snapshot:
                raise RuntimeError("Spotify did not return a removal snapshot.")
            removed += len(batch)
            verify_reorder(playlist, token, snapshot, [item_identity(entry) for entry in planned_remaining],
                           method="DELETE")
            remaining = planned_remaining
            print(f"Removed and verified {removed}/{len(uris)} source items.", flush=True)
        if [item_identity(entry) for entry in playlist_items(playlist, token)] != [
            item_identity(entry) for entry in retained
        ]:
            raise RuntimeError("Final source contents do not match the expected retained items.")
        if [item_identity(entry) for entry in playlist_items(archive, token)] != archive_identities:
            raise RuntimeError("Archive contents changed during cleanup.")
        print(f"Verified source: {len(retained)} items retained in original order.")
        print(f"Verified archive: all {len(archived)} items unchanged.")
        if rename_to:
            check_rename_name(playlist, token, rename_to)
            request_json(f"{API}/playlists/{playlist}", token=token, method="PUT",
                         payload={"name": rename_to})
            for delay in (0, 1, 2, 4, 8, 15, 20):
                if delay:
                    time.sleep(delay)
                if playlist_snapshot(playlist, token).get("name") == rename_to:
                    print(f"Verified source name: {rename_to}")
                    break
            else:
                raise RuntimeError("Rename acknowledged but not yet visible.")
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        raise RuntimeError(f"Split not fully verified ({removed}/{len(uris)} removals acknowledged): {exc} "
                           "Inspect both playlists before retrying. No archive write attempted.") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("playlist", help="Playlist URL, URI or ID")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--insert", "--prepend", dest="insert", metavar="TRACK",
                        help="Track URL, URI or ID to insert by release date (newest first)")
    operation.add_argument("--check-order", action="store_true", help="Verify newest-first release order (read only)")
    operation.add_argument("--sort", action="store_true", help="Sort by release date after confirmation")
    operation.add_argument("--archive-year", type=int, metavar="YEAR", help="Copy a year into a new private playlist")
    operation.add_argument("--split-year", type=int, metavar="YEAR", help="Remove only verified archived tracks")
    parser.add_argument("--archive-playlist", metavar="PLAYLIST", help="Existing verified archive (required for --split-year)")
    parser.add_argument("--rename-to", metavar="NAME", help="Rename source after verified split")
    parser.add_argument("--resume", action="store_true", help="Resume a partial split with a complete archive")
    parser.add_argument("--dry-run", action="store_true", help="Preview insertion, sort, archive or split with read-only permissions")
    parser.add_argument("--reauthorize", action="store_true",
                        help="Ignore the cached authorization and sign in again")
    args = parser.parse_args(argv)
    if args.dry_run and not (args.insert or args.sort or args.archive_year is not None or args.split_year is not None):
        parser.error("--dry-run requires a modifying operation")
    for year in (args.archive_year, args.split_year):
        if year is not None and not 1 <= year <= 9999:
            parser.error("Year must be between 1 and 9999")
    if args.split_year is not None and not args.archive_playlist:
        parser.error("--split-year requires --archive-playlist")
    if args.split_year is None and (args.archive_playlist or args.rename_to is not None or args.resume):
        parser.error("--archive-playlist, --rename-to and --resume require --split-year")
    if args.rename_to is not None and not args.rename_to.strip():
        parser.error("--rename-to requires a nonempty name")
    try:
        identifier = playlist_id(args.playlist)
        selected_track = track_id(args.insert) if args.insert else None
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        if not client_id:
            raise ValueError("Set SPOTIFY_CLIENT_ID in your terminal first.")
        scope = WRITE_SCOPE if (selected_track or args.sort or args.archive_year is not None or args.split_year is not None) and not args.dry_run else READ_SCOPE
        token = get_access_token(client_id, scope, reauthorize=args.reauthorize)
        if selected_track:
            insert_track(identifier, selected_track, token, dry_run=args.dry_run)
        elif args.check_order or args.sort:
            sort_playlist(identifier, token, apply=args.sort and not args.dry_run)
        elif args.archive_year is not None:
            archive_year(identifier, args.archive_year, token, apply=not args.dry_run)
        elif args.split_year is not None:
            split_year(identifier, playlist_id(args.archive_playlist), args.split_year, token,
                       apply=not args.dry_run, rename_to=args.rename_to, resume=args.resume)
        else:
            print_report(list(playlist_items(identifier, token)))
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

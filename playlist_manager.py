"""Inspect or chronologically insert into Spotify playlists using OAuth PKCE."""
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


def request_json(url, *, token=None, form=None, payload=None):
    if form is not None and payload is not None:
        raise ValueError("Choose either form or JSON data.")
    headers = {"Accept": "application/json"}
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
        with urlopen(Request(url, data=data, headers=headers), timeout=30) as response:
            return json.load(response)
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


def playlist_items(identifier, token):
    url = f"{API}/playlists/{identifier}/items?limit=50"
    seen = set()
    while url:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "api.spotify.com":
            raise RuntimeError("Unexpected pagination URL.")
        if url in seen:
            raise RuntimeError("Repeated pagination URL.")
        seen.add(url)
        page = request_json(url, token=token)
        yield from page["items"]
        url = page.get("next")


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("playlist", help="Playlist URL, URI or ID")
    parser.add_argument("--insert", "--prepend", dest="insert", metavar="TRACK",
                        help="Track URL, URI or ID to insert by release date (newest first)")
    parser.add_argument("--dry-run", action="store_true", help="Preview insertion with read-only permissions")
    parser.add_argument("--reauthorize", action="store_true",
                        help="Ignore the cached authorization and sign in again")
    args = parser.parse_args(argv)
    if args.dry_run and not args.insert:
        parser.error("--dry-run requires --insert")
    try:
        identifier = playlist_id(args.playlist)
        selected_track = track_id(args.insert) if args.insert else None
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        if not client_id:
            raise ValueError("Set SPOTIFY_CLIENT_ID in your terminal first.")
        scope = WRITE_SCOPE if selected_track and not args.dry_run else READ_SCOPE
        token = get_access_token(client_id, scope, reauthorize=args.reauthorize)
        if selected_track:
            insert_track(identifier, selected_track, token, dry_run=args.dry_run)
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

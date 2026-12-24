"""Inspect or prepend to Spotify playlists using OAuth PKCE."""
import argparse
import base64
from collections import Counter
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import secrets
import sys
import time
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
        raise RuntimeError(f"Spotify returned HTTP {exc.code}.{hint}") from None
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
    return response["access_token"]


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


def prepend(playlist, identifier, token, *, dry_run=False):
    uri = f"spotify:track:{identifier}"
    track = request_json(f"{API}/tracks/{identifier}", token=token)
    target = request_json(f"{API}/playlists/{playlist}", token=token)
    identifiers = track_identifiers(track) | {identifier, uri}
    _, _, title, artists, url = describe({"item": track})
    print(f"Track: {artists} — {title}")
    print(f"Track URL: {url}")
    print(f"Playlist: {target.get('name') or playlist}")
    print(f"Playlist URL: https://open.spotify.com/playlist/{playlist}")
    print("Position: 0 (top)")
    if any(matches_track(entry, identifiers) for entry in playlist_items(playlist, token)):
        print("Track already exists in this playlist. Nothing changed.")
        return
    if dry_run:
        print("Dry run: nothing changed.")
        return
    try:
        answer = input("Add this track at the top? [y/N] ")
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
                                payload={"uris": [uri], "position": 0})
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeError(f"Add not confirmed: {exc} Inspect the playlist before retrying.") from None
    print(f"Spotify accepted the addition (snapshot: {response.get('snapshot_id', 'unknown')}).")
    try:
        first = request_json(endpoint + "?limit=1", token=token)["items"]
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        raise RuntimeError(f"Addition accepted but verification failed: {exc}. Check Spotify.") from None
    if not first or not matches_track(first[0], identifiers):
        raise RuntimeError("Addition accepted but first item did not match. Check Spotify; do not retry blindly.")
    print("Verified: the track is now at the top.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("playlist", help="Playlist URL, URI or ID")
    parser.add_argument("--prepend", metavar="TRACK", help="Track URL, URI or ID to insert at the top")
    parser.add_argument("--dry-run", action="store_true", help="Preview prepend with read-only permissions")
    args = parser.parse_args(argv)
    if args.dry_run and not args.prepend:
        parser.error("--dry-run requires --prepend")
    try:
        identifier = playlist_id(args.playlist)
        selected_track = track_id(args.prepend) if args.prepend else None
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        if not client_id:
            raise ValueError("Set SPOTIFY_CLIENT_ID in your terminal first.")
        scope = WRITE_SCOPE if selected_track and not args.dry_run else READ_SCOPE
        token = authorize(client_id, scope)
        if selected_track:
            prepend(identifier, selected_track, token, dry_run=args.dry_run)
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

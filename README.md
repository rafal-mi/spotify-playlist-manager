# Spotify Playlist Manager

A personal Python command-line tool for playlist management using the Spotify Web API.

## Milestone 1 — read-only inspection

List playlist items in their existing order, showing the album release date, its precision, title, artists, Spotify link and counts by year. The inspection command does not add, delete, reorder or rename anything. No access or refresh token is saved to disk.

### Setup (Ubuntu, Python 3.10+)

1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard).
2. Create or select an app called **Playlist Manager** (Personal tier; Spotify Premium required).
3. Register the redirect URI exactly as shown:

   `http://127.0.0.1:8888/callback`

4. Copy the app's Client ID, then set it in your terminal:

   ```bash
   export SPOTIFY_CLIENT_ID='YOUR_CLIENT_ID'
   ```

No client secret or third-party Python package is required. The script uses the standard library and OAuth Authorization Code with PKCE.

### Run

```bash
python3 playlist_manager.py 'YOUR_SPOTIFY_PLAYLIST_URL'
```

A browser opens for read-only authorization. Approve access and return to the terminal. Use a playlist that you own. A playlist URI or bare ID also works. If the browser does not open, paste the authorization URL printed in your terminal. Port 8888 must be free.

Run unit tests:

```bash
python3 -m unittest discover -s tests -v
```

Album release dates are not necessarily original track premiere dates (especially for reissues). Missing or unavailable items are reported under Unknown. The original playlist order is preserved.

## Milestone 2 — prepend a track

Copy the song's Spotify link (Share → Copy song link). Preview the change first:

```bash
python3 playlist_manager.py PLAYLIST_URL --prepend TRACK_URL --dry-run
```

This still requests only read access. When ready, run without the preview flag:

```bash
python3 playlist_manager.py PLAYLIST_URL --prepend TRACK_URL
```

Spotify will request playlist modification permissions (public and private) in addition to read access. The script displays the track, playlist and insertion position, checks for an existing matching track ID or URI, and asks for explicit confirmation. It then sends a single JSON POST with `position: 0` and verifies the first item. This is insertion at the top of the playlist's custom order, not sorting by release date.

Duplicate detection uses Spotify identifiers, not title similarity; separate editions may have different IDs. Avoid simultaneous playlist edits while running the command. If the add request fails ambiguously or verification fails, inspect the playlist before trying again.

## Roadmap

- Preview annual archive candidates and review ambiguous dates.
- Copy selected tracks to an annual archive and verify them before any separately approved removal from the source.

## API references

- [PKCE authorization](https://developer.spotify.com/personal/documentation/web-api/concepts/authorization-code-pkce-flow)
- [Read playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/get-playlists-items)
- [Add playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/add-items-to-playlist)

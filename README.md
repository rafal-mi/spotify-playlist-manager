# Spotify Playlist Manager

A personal Python command-line tool for playlist management using the Spotify Web API.

## Milestone 1 — read-only inspection

List playlist items in their existing order, showing the album release date, its precision, title, artists, Spotify link and counts by year. The inspection command does not add, delete, reorder or rename anything. OAuth tokens are cached privately outside the repository.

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

On the first invocation a browser opens for read-only authorization. Approve access and return to the terminal. Use a playlist that you own. A playlist URI or bare ID also works. If the browser does not open, paste the authorization URL printed in your terminal. Port 8888 must be free.

### Authorization cache

The first command for each permission set requires browser consent. Later executions reuse a valid access token or refresh it automatically (PKCE; no client secret). Read-only and modification authorizations are cached separately, per Client ID. The cache is stored at:

```text
~/.config/spotify-playlist-manager/tokens.json
```

The application directory uses mode 0700 and the cache file uses mode 0600. It is not encrypted at rest: do not copy it, commit it, or share its contents. Refresh-token rotation is handled automatically. If Spotify rejects a refresh token as invalid, the program asks for authorization again. To switch Spotify accounts, force authorization for each permission set with `--reauthorize`, or remove the local token cache first. Do not run multiple instances simultaneously.

Run unit tests:

```bash
python3 -m unittest discover -s tests -v
```

Album release dates are not necessarily original track premiere dates (especially for reissues). Missing or unavailable items are reported under Unknown. The original playlist order is preserved.

## Milestone 2 — insert a track chronologically

Copy the song's Spotify link (Share → Copy song link). Preview the change first:

```bash
python3 playlist_manager.py PLAYLIST_URL --insert TRACK_URL --dry-run
```

This still requests only read access. When ready, run without the preview flag:

```bash
python3 playlist_manager.py PLAYLIST_URL --insert TRACK_URL
```

The previous option `--prepend` remains an alias for chronological insertion. The script displays the release date, playlist, zero-based position and nearby songs; checks duplicate IDs; and prompts before sending one JSON POST. It verifies the track at that exact position. Modification permissions are requested only for the actual insertion.

The desired order is newest release first. Existing tracks are never reordered. For a known complete date, insert after newer tracks and before older tracks, with new additions before same-date items when possible. Partial dates are treated as ranges, not as invented exact dates. Unknown and overlapping dates are reported. If existing tracks are out of order relative to the new track, the script chooses the earliest position with the fewest wrong-side dates and warns before confirmation; no single insertion can repair an unsorted playlist.

Spotify exposes album release dates; reissues can differ from original premieres. Duplicate detection uses Spotify identifiers, not title similarity. Avoid simultaneous playlist edits. If the add request fails ambiguously or verification fails, inspect the playlist before trying again.

## Milestone 3 — check and repair release order

Inspect the playlist without modification permissions:

```bash
python3 playlist_manager.py PLAYLIST_URL --check-order
```

This reports whether the existing order satisfies newest-known-release first. It previews position changes and the number of reorder requests needed if the playlist is not sorted. An equivalent read-only preview is `--sort --dry-run`.

To apply the proposed sort:

```bash
python3 playlist_manager.py PLAYLIST_URL --sort
```

Review the report and confirm. If no changes are needed, the command does not write anything.

The sort uses album release dates, not date added. Tracks with equal dates keep their relative order; partial dates are compared as intervals, and entries with unknown dates stay at their original indices. Reissues may have dates different from the original song premiere.

The program plans movements of existing item occurrences (including duplicate songs) and uses Spotify's reorder-only PUT requests, carrying the snapshot ID after each request. It never uses the replace, add or delete operations to sort. It compares the final sequence of visible item identifiers and addition metadata with the intended order. Entries without identifiable metadata cannot be individually distinguished, but still count toward the total. Do not edit the playlist concurrently: snapshots cannot provide an exclusive lock. The program checks the original snapshot before the first move and verifies the complete expected item sequence after every acknowledged reorder, allowing time for delayed reads. Even when Spotify's GET metadata snapshot remains stale, the next request uses the snapshot returned by the latest PUT, and proceeds only after reading the exact expected item order against a stable read snapshot. If the item view has not caught up, it retries reads (not writes) for up to about 50 seconds of waiting per move. A network error, persistent snapshot discrepancy or rate limit can leave a partly sorted playlist; run `--check-order` again before continuing.

## Milestone 4 — annual premiere archive (copy only)

Preview the selected year's candidates:

```bash
python3 playlist_manager.py PLAYLIST_URL --archive-year 2025 --dry-run
```

The report lists each candidate, the release date and precision, and excluded unknown-date items. Selection uses Spotify album release year, not date added or original premiere. Reissues may therefore need manual review. Local tracks without a copyable catalog URI block the creation rather than being silently lost.

After reviewing the report, create the archive:

```bash
python3 playlist_manager.py PLAYLIST_URL --archive-year 2025
```

The command creates a new private playlist named `Premieres 2025` after confirmation, then copies the selected tracks in newest-first order (including duplicate occurrences). If a playlist with that name already exists, it will not be overwritten. Tracks are appended in batches of at most 100; the full destination sequence is verified after each batch, and the original source order and item identities are checked at the end. New playlist items have new date-added timestamps; the original playlist retains its old addition metadata.

The archive command never modifies the source playlist. If creation or copying fails, inspect the archive URL before retrying; the script never retries ambiguous writes and will not automatically fill or overwrite an existing destination.

## Milestone 5 — separate a verified annual archive

Only after a year archive has been created and verified, preview the separate cleanup:

```bash
python3 playlist_manager.py SOURCE_URL --split-year 2025 \
    --archive-playlist ARCHIVE_URL --rename-to "Premieres 2026" --dry-run
```

The archive must be named `Premieres 2025` and contain the exact selected track occurrences in release-date order. The report lists each candidate and the counts for the retained yearly releases. If the proposed annual name does not match the retained years, the operation refuses to proceed. No changes are made during this preview.

To apply the split, repeat without `--dry-run` and type the displayed confirmation (for example `REMOVE 124`). The existing archive is never modified. The source removal uses Spotify's URI-based DELETE endpoint in batches of no more than 100, with source snapshots and independent readback after each batch. Duplicate or ambiguous selected URI identifiers and any overlap with retained identifiers are rejected rather than risking unintended removal. The optional `--rename-to` changes the source name only after the remaining items and unchanged archive have been verified.

**Removing a source occurrence loses its original date-added timestamp.** Its copied archive occurrence retains the date on which the archive was created. Avoid concurrent playlist edits. A partial failure is possible; inspect both playlists, repeat the preview using `--resume` (which requires every remaining candidate to occur in the complete archive in order), and explicitly approve any further removal. Writes are never retried automatically.

## Roadmap

- Monitor selected artists for new releases.

## API references

- [Refresh tokens](https://developer.spotify.com/personal/documentation/web-api/concepts/refresh-tokens)
- [PKCE authorization](https://developer.spotify.com/personal/documentation/web-api/concepts/authorization-code-pkce-flow)
- [Read playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/get-playlists-items)
- [Create playlist](https://developer.spotify.com/personal/documentation/web-api/reference/create-playlist)
- [List current user's playlists](https://developer.spotify.com/personal/documentation/web-api/reference/get-a-list-of-current-users-playlists)
- [Add playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/add-items-to-playlist)
- [Reorder playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/reorder-or-replace-playlists-items)
- [Remove playlist items](https://developer.spotify.com/personal/documentation/web-api/reference/remove-items-playlist)
- [Change playlist details](https://developer.spotify.com/personal/documentation/web-api/reference/change-playlist-details)

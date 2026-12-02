"""Transfer a Spotify playlist to YouTube Music from a local machine.

Before running this file:

1. Copy the request headers from an authenticated ``music.youtube.com``
   ``/browse`` request into ``browser.json``.
2. Set ``spotify_playlist_link`` in ``setup.py``.
3. Run this file with the Python interpreter from ``.venv``.

The first run converts the pasted headers in ``browser.json`` into the
ytmusicapi authentication format. Future runs can reuse that generated JSON
until the browser session expires.

If the YouTube Music headers expire mid-transfer (common for large
playlists), the script stops and asks for a fresh set of headers. Paste
them into ``browser.json``, SAVE the file, and run the script again; the
partial progress stored in ``transfer_progress.json`` is detected on
startup and the transfer resumes where it stopped. Setting a different
playlist link in ``setup.py`` discards the saved progress and starts a
new transfer instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from logging_config import configure_logging, logger

configure_logging()

import ytmusicapi
from spotapi import PublicPlaylist
from ytmusicapi import YTMusic
from setup import spotify_playlist_link


BASE_DIR = Path(__file__).resolve().parent
BROWSER_AUTH_PATH = BASE_DIR / "browser.json"
PROGRESS_PATH = BASE_DIR / "transfer_progress.json"
_PROGRESS_VERSION = 1
_PLAYLIST_ID_PATTERN = re.compile(r"^[A-Za-z0-9]{22}$")
_PLACEHOLDER_SPOTIFY_LINK = "https://open.spotify.com/playlist/2nncn5UUUVQdQaRb6lKwB0 "
_PROGRESS_BAR_WIDTH = 24
_AUTH_ERROR_MARKERS = ("HTTP 401", "HTTP 403", "UNAUTHENTICATED", "unauthorized")


class AuthExpiredError(RuntimeError):
    """YouTube Music rejected the stored headers as expired or invalid."""

    def __init__(self, message: str, tracks_done: int, tracks_total: int):
        super().__init__(message)
        self.tracks_done = tracks_done
        self.tracks_total = tracks_total


def _is_auth_error(error: Exception) -> bool:
    """Return whether an exception looks like expired YouTube Music auth."""

    message = str(error)
    return any(marker in message for marker in _AUTH_ERROR_MARKERS)


def _load_progress() -> dict[str, object] | None:
    """Load saved transfer progress, or None when there is nothing to resume."""

    if not PROGRESS_PATH.is_file():
        return None

    try:
        progress = json.loads(PROGRESS_PATH.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError):
        logger.warning("Could not read saved transfer progress; starting fresh",
                       exc_info=True)
        print(f"Could not read {PROGRESS_PATH.name}; starting a new transfer")
        return None

    if (
        not isinstance(progress, dict)
        or progress.get("version") != _PROGRESS_VERSION
        or not isinstance(progress.get("playlist_id"), str)
        or not isinstance(progress.get("tracks"), list)
    ):
        logger.warning("Saved transfer progress has an unsupported format")
        print(f"Ignoring unrecognized {PROGRESS_PATH.name}; starting a new transfer")
        return None

    return progress


def _save_progress(progress: dict[str, object]) -> None:
    """Persist transfer progress atomically so an interrupted write is safe."""

    tmp_path = PROGRESS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(progress, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, PROGRESS_PATH)


def _clear_progress() -> None:
    """Remove the progress file once a transfer is complete or discarded."""

    try:
        PROGRESS_PATH.unlink()
    except FileNotFoundError:
        pass


def extract_spotify_playlist_id(playlist_link: str) -> str:
    """Validate a Spotify playlist URL and return its playlist ID."""

    if not isinstance(playlist_link, str):
        raise ValueError("spotify_playlist_link must be a Spotify playlist URL")

    value = playlist_link.strip()
    parsed = urlparse(value)
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError("spotify_playlist_link is not a valid URL") from error

    if (
        parsed.scheme.lower() not in {"http", "https"}
        or hostname not in {"open.spotify.com", "www.open.spotify.com"}
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(
            "spotify_playlist_link must use an open.spotify.com playlist URL"
        )

    path_parts = [part for part in parsed.path.split("/") if part]
    if len(path_parts) != 2 or path_parts[0].lower() != "playlist":
        raise ValueError(
            "spotify_playlist_link must have the form "
            "https://open.spotify.com/playlist/<playlist-id>"
        )

    playlist_id = path_parts[1]
    if not _PLAYLIST_ID_PATTERN.fullmatch(playlist_id):
        raise ValueError("spotify_playlist_link contains an invalid Spotify playlist ID")

    return playlist_id


def _validate_setup() -> str:
    """Validate the editable setup values and return the Spotify playlist ID."""

    if (
        not isinstance(spotify_playlist_link, str)
        or not spotify_playlist_link.strip()
        or spotify_playlist_link.strip() == _PLACEHOLDER_SPOTIFY_LINK
    ):
        raise ValueError("Edit spotify_playlist_link before running the script")

    return extract_spotify_playlist_id(spotify_playlist_link)


def _write_progress(
    prefix: str,
    current: int,
    total: int,
    detail: str,
    previous_status_length: int,
    terminal_width: int,
) -> int:
    """Rewrite one width-safe progress line and return its rendered length."""

    safe_total = max(1, total)
    completed_width = min(
        _PROGRESS_BAR_WIDTH,
        int(_PROGRESS_BAR_WIDTH * current / safe_total),
    )
    progress_bar = "=" * completed_width
    progress_bar += "-" * (_PROGRESS_BAR_WIDTH - completed_width)

    status_prefix = f"{prefix} [{progress_bar}] {current}/{total}: "
    available_detail_width = max(1, terminal_width - len(status_prefix) - 1)
    if len(detail) > available_detail_width:
        detail = detail[: max(1, available_detail_width - 3)] + "..."

    status = status_prefix + detail
    padding = max(0, previous_status_length - len(status))
    sys.stdout.write(f"\r\033[2K{status}{' ' * padding}")
    sys.stdout.flush()
    return max(previous_status_length, len(status))


def get_spotify_playlist_name(playlist_link: str) -> str:
    """Fetch the playlist name from a Spotify playlist link with SpotAPI."""

    playlist_id = extract_spotify_playlist_id(playlist_link)
    logger.info("Fetching Spotify playlist metadata (id=%s)", playlist_id)
    terminal_width = shutil.get_terminal_size(fallback=(120, 24)).columns
    previous_status_length = _write_progress(
        "Fetching Spotify",
        0,
        1,
        "playlist metadata",
        0,
        terminal_width,
    )

    try:
        playlist = PublicPlaylist(playlist_id)
        response = playlist.get_playlist_info(limit=1)
        previous_status_length = _write_progress(
            "Fetching Spotify",
            1,
            1,
            "playlist metadata",
            previous_status_length,
            terminal_width,
        )
    finally:
        sys.stdout.write("\n")
        sys.stdout.flush()

    response_data = response.get("data")
    playlist_data = (
        response_data.get("playlistV2", {})
        if isinstance(response_data, Mapping)
        else {}
    )
    if not isinstance(playlist_data, Mapping):
        raise RuntimeError("SpotAPI returned an unexpected playlist response")

    name = playlist_data.get("name")
    if not isinstance(name, str):
        attributes = playlist_data.get("attributes")
        name = attributes.get("name") if isinstance(attributes, Mapping) else None

    if not isinstance(name, str) or not name.strip():
        name = f'Spotify playlist "{playlist_id}"'

    if not isinstance(name, str) or not name.strip():
        raise RuntimeError("SpotAPI could not get a playlist name")

    logger.info("Spotify playlist: '%s' (id=%s)", name.strip(), playlist_id)
    return name.strip()


def _is_auth_config(value: object) -> bool:
    """Return whether a JSON object looks like a ytmusicapi auth config."""

    if not isinstance(value, Mapping):
        return False

    keys = {str(key).lower() for key in value}
    return {"authorization", "cookie"}.issubset(keys)


def _header_object_to_raw_headers(value: object) -> str | None:
    """Convert a JSON/JavaScript-style header object to raw header lines."""

    if not isinstance(value, Mapping):
        return None

    # Some browser tools copy a complete request object with headers nested
    # under a ``headers`` property. Only the header mapping is relevant here.
    header_object = value.get("headers", value)
    if not isinstance(header_object, Mapping):
        return None

    lines = []
    for key, header_value in header_object.items():
        if not isinstance(key, str) or not isinstance(header_value, (str, int, float)):
            continue
        lines.append(f"{key}: {header_value}")

    return "\n".join(lines) if lines else None


def parse_browser_headers(raw_headers: str) -> dict[str, object]:
    """Parse pasted headers into the JSON object expected by ``YTMusic``.

    Plain request headers are intentionally allowed in ``browser.json``; the
    file does not need to be valid JSON when the user pastes them. ytmusicapi's
    setup parser also adds the derived browser-auth headers required by YTMusic.
    """

    try:
        parsed_headers = json.loads(raw_headers)
    except json.JSONDecodeError:
        parsed_headers = None

    if parsed_headers is not None:
        if _is_auth_config(parsed_headers):
            return dict(parsed_headers)

        raw_from_object = _header_object_to_raw_headers(parsed_headers)
        if raw_from_object is None:
            raise ValueError(
                "browser.json contains JSON, but not browser request headers "
                "or a ytmusicapi auth object"
            )
        raw_headers = raw_from_object

    try:
        normalized_json = ytmusicapi.setup(headers_raw=raw_headers)
        normalized_headers = json.loads(normalized_json)
    except Exception as error:
        raise ValueError(
            "Could not parse browser.json as YouTube Music request headers"
        ) from error

    if not _is_auth_config(normalized_headers):
        raise ValueError("Parsed browser headers do not contain YouTube Music auth data")
    return dict(normalized_headers)


def load_ytmusic(auth_path: Path = BROWSER_AUTH_PATH) -> YTMusic:
    """Load YTMusic auth from pasted headers or an existing auth JSON file.

    ytmusicapi.setup() writes the normalized credentials back to ``auth_path``
    when the file contains raw browser request headers. A JSON auth file is
    reused directly, so rerunning the script does not try to parse JSON as
    plain-text headers.
    """

    if not auth_path.is_file():
        raise FileNotFoundError(
            f"Could not find {auth_path.name}; create it and paste your "
            "authenticated YouTube Music request headers into it"
        )

    raw_headers = auth_path.read_text(encoding="utf-8-sig")
    if not raw_headers.strip():
        raise ValueError(
            f"{auth_path.name} is empty; paste authenticated YouTube Music request headers into it"
        )

    auth_config = parse_browser_headers(raw_headers)

    # Persist the normalized object so browser.json becomes valid JSON after
    # the first run, while still accepting raw pasted headers as input.
    auth_path.write_text(
        json.dumps(auth_config, ensure_ascii=True, indent=4, sort_keys=True),
        encoding="utf-8",
    )
    return YTMusic(auth_config)


def _unwrap_spotify_track(item: object) -> Mapping[str, object] | None:
    """Extract the track data from the current SpotAPI GraphQL wrapper."""

    if not isinstance(item, Mapping):
        return None

    # SpotAPI currently returns itemV2.data. The fallbacks keep this script
    # readable if SpotAPI returns one of its older or simpler representations.
    candidate: object = item
    for key in ("itemV2", "item", "track"):
        if isinstance(candidate, Mapping) and isinstance(candidate.get(key), Mapping):
            candidate = candidate[key]
            break

    if isinstance(candidate, Mapping) and isinstance(candidate.get("data"), Mapping):
        candidate = candidate["data"]

    return candidate if isinstance(candidate, Mapping) else None


def _artist_names(track: Mapping[str, object]) -> list[str]:
    artists = track.get("artists")
    if isinstance(artists, Mapping):
        artists = artists.get("items")
    if not isinstance(artists, list):
        return []

    names = []
    for artist in artists:
        if not isinstance(artist, Mapping):
            continue
        profile = artist.get("profile")
        name = artist.get("name")
        if not isinstance(name, str) and isinstance(profile, Mapping):
            name = profile.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def get_spotify_tracks(
    playlist_id: str,
    on_page=None,
) -> tuple[list[dict[str, object]], int]:
    """Fetch all playlist pages with SpotAPI and normalize playable tracks.

    `on_page`, when given, is called as ``on_page(fetched_items,
    total_items)`` after each page. It lets callers observe progress or
    abort the fetch by raising; ``None`` (the CLI default) keeps the
    original behavior.
    """

    tracks: list[dict[str, object]] = []
    skipped_tracks = 0
    fetched_items = 0
    total_items = 0
    terminal_width = shutil.get_terminal_size(fallback=(120, 24)).columns
    previous_status_length = _write_progress(
        "Fetching Spotify",
        0,
        1,
        "playlist tracks",
        0,
        terminal_width,
    )

    try:
        playlist = PublicPlaylist(playlist_id)
        for page in playlist.paginate_playlist():
            if not isinstance(page, Mapping) or not isinstance(page.get("items"), list):
                raise RuntimeError("SpotAPI returned an unexpected playlist response")

            page_items = page["items"]
            fetched_items += len(page_items)
            page_total = page.get("totalCount")
            if isinstance(page_total, int) and page_total >= fetched_items:
                total_items = page_total
            elif total_items == 0:
                total_items = fetched_items

            previous_status_length = _write_progress(
                "Fetching Spotify",
                fetched_items,
                total_items,
                "playlist tracks",
                previous_status_length,
                terminal_width,
            )

            if on_page is not None:
                on_page(fetched_items, total_items)

            logger.info("Spotify page: fetched %d/%d items",
                        fetched_items, total_items)
            for item in page_items:
                track = _unwrap_spotify_track(item)
                if track is None:
                    skipped_tracks += 1
                    continue

                name = track.get("name")
                artists = _artist_names(track)
                if not isinstance(name, str) or not name.strip() or not artists:
                    # Removed, local, or otherwise unavailable Spotify items do not
                    # contain enough metadata to search YouTube Music reliably.
                    skipped_tracks += 1
                    continue

                tracks.append({"name": name.strip(), "artists": artists})
    finally:
        sys.stdout.write("\n")
        sys.stdout.flush()

    if not tracks:
        raise RuntimeError("The Spotify playlist contains no playable tracks")

    return tracks, skipped_tracks


def get_video_ids(
    ytmusic: YTMusic,
    tracks: list[dict[str, object]],
    progress: dict[str, object],
) -> tuple[list[str], list[str]]:
    """Search YouTube Music for each Spotify track, preserving playlist order.

    Every completed track updates ``progress`` and is written to
    ``transfer_progress.json`` immediately, so an auth expiry, crash, or
    Ctrl+C never loses more than the single track being searched. Resuming
    starts after the last track recorded in ``progress``.
    """

    video_ids: list[str] = list(progress.get("video_ids") or [])
    missed_tracks: list[str] = list(progress.get("missed_tracks") or [])
    start_index = int(progress.get("searched") or 0)
    if not 0 <= start_index <= len(tracks):
        start_index = 0

    started_at = time.monotonic()
    terminal_width = shutil.get_terminal_size(fallback=(120, 24)).columns
    previous_status_length = 0

    if start_index:
        print(
            f"Resuming search from track {start_index + 1} of {len(tracks)} "
            f"({len(video_ids)} already found, {len(missed_tracks)} not on YouTube Music)"
        )
        logger.info("Resuming YouTube Music search from track %d of %d",
                    start_index + 1, len(tracks))
    else:
        print(f"Searching for {len(tracks)} songs on YouTube Music")
        logger.info("Searching YouTube Music for %d tracks", len(tracks))

    for index in range(start_index, len(tracks)):
        track = tracks[index]
        name = str(track["name"])
        artists = track.get("artists")
        artist_names = artists if isinstance(artists, list) else []
        search_string = " ".join([name, *[str(artist) for artist in artist_names]])
        label = f"{name} - {', '.join(str(artist) for artist in artist_names)}"
        previous_status_length = _write_progress(
            "Searching",
            index + 1,
            len(tracks),
            label,
            previous_status_length,
            terminal_width,
        )

        try:
            results = ytmusic.search(search_string, filter="songs")
            video_id = next(
                (
                    result.get("videoId")
                    for result in results
                    if isinstance(result, Mapping)
                    and isinstance(result.get("videoId"), str)
                    and result["videoId"]
                ),
                None,
            )
        except Exception as error:
            if _is_auth_error(error):
                logger.exception(
                    "YouTube Music authentication failed at [%d/%d] '%s'",
                    index + 1, len(tracks), label)
                raise AuthExpiredError(
                    "your YouTube Music headers have expired or are no longer valid",
                    index,
                    len(tracks),
                ) from error
            logger.exception(
                "YouTube Music search failed at [%d/%d] '%s'; treating as not found",
                index + 1, len(tracks), label)
            video_id = None

        if video_id is None:
            missed_tracks.append(label)
            logger.info("[%d/%d] YTM NOT FOUND: '%s'",
                        index + 1, len(tracks), label)
        else:
            video_ids.append(video_id)
            logger.info("[%d/%d] YTM FOUND: '%s' -> %s",
                        index + 1, len(tracks), label, video_id)

        # Persist immediately so restarting never repeats finished searches.
        progress["video_ids"] = video_ids
        progress["missed_tracks"] = missed_tracks
        progress["searched"] = index + 1
        _save_progress(progress)

    sys.stdout.write("\n")
    sys.stdout.flush()
    elapsed = time.monotonic() - started_at
    print(
        f"Found {len(video_ids)}/{len(tracks)} songs on YouTube Music in "
        f"{elapsed:.2f} seconds. {len(missed_tracks)} songs not found."
    )
    logger.info("YouTube Music search complete: found %d/%d in %.2fs; missed %d",
                len(video_ids), len(tracks), elapsed, len(missed_tracks))
    for missed_label in missed_tracks:
        logger.info("YTM missed: '%s'", missed_label)

    if not video_ids:
        raise RuntimeError("No Spotify tracks were found on YouTube Music")

    return video_ids, missed_tracks


def _create_playlist_with_auth_check(
    ytmusic: YTMusic,
    playlist_name: str,
    video_ids: list[str],
) -> str:
    """Create the YouTube Music playlist, raising AuthExpiredError on bad auth."""

    logger.info("Creating YouTube Music playlist '%s' with %d tracks",
                playlist_name, len(video_ids))
    try:
        created_playlist_id = ytmusic.create_playlist(
            playlist_name,
            "",
            "PRIVATE",
            video_ids,
        )
    except Exception as error:
        if _is_auth_error(error):
            raise AuthExpiredError(
                "your YouTube Music headers have expired or are no longer valid",
                len(video_ids),
                len(video_ids),
            ) from error
        raise
    if not isinstance(created_playlist_id, str) or not created_playlist_id:
        raise RuntimeError("YouTube Music did not return a playlist ID")

    logger.info("Created YouTube Music playlist '%s' -> %s",
                playlist_name, created_playlist_id)
    return created_playlist_id


def transfer_playlist() -> tuple[str, list[str], str]:
    """Run the complete local Spotify-to-YouTube Music transfer."""

    playlist_id = _validate_setup()
    logger.info("===== Transfer started | playlist_id=%s =====", playlist_id)

    # A leftover progress file for the same playlist means a previous run was
    # interrupted (e.g. the YouTube Music headers expired). A file for a
    # different playlist means the user moved on, so it is discarded.
    progress = _load_progress()
    if progress is not None and progress.get("playlist_id") != playlist_id:
        logger.info("Found progress for a different playlist; starting fresh")
        print(
            "Found incomplete transfer progress for a different playlist "
            f"({progress.get('playlist_name') or progress.get('playlist_id')}); "
            "starting a new transfer for the current playlist"
        )
        _clear_progress()
        progress = None

    resuming = progress is not None
    if resuming:
        playlist_name = str(progress["playlist_name"])
        tracks = list(progress["tracks"])
        skipped_tracks = int(progress.get("skipped_tracks") or 0)
        logger.info("===== Transfer started: '%s' (id=%s, resuming %d/%d already searched) =====",
                    playlist_name, playlist_id,
                    progress.get("searched") or 0, len(tracks))
        print(
            f"Resuming incomplete transfer of '{playlist_name}' "
            f"({progress.get('searched') or 0}/{len(tracks)} tracks already searched)"
        )
    else:
        logger.info("Fetching Spotify playlist (id=%s)", playlist_id)
        playlist_name = get_spotify_playlist_name(spotify_playlist_link)
        logger.info("===== Transfer started: '%s' (id=%s) =====",
                    playlist_name, playlist_id)
        tracks, skipped_tracks = get_spotify_tracks(playlist_id)
        logger.info("Fetched %d tracks for '%s'; skipped %d unavailable items",
                    len(tracks), playlist_name, skipped_tracks)
        progress = {
            "version": _PROGRESS_VERSION,
            "playlist_id": playlist_id,
            "playlist_link": spotify_playlist_link,
            "playlist_name": playlist_name,
            "tracks": tracks,
            "skipped_tracks": skipped_tracks,
            "video_ids": [],
            "missed_tracks": [],
            "searched": 0,
            "search_complete": False,
        }
        _save_progress(progress)

    if skipped_tracks:
        logger.info("Skipped %d Spotify item(s) without usable metadata for '%s'",
                    skipped_tracks, playlist_name)
        print(f"Skipped {skipped_tracks} Spotify playlist item(s) without usable metadata")

    # browser.json is re-read and re-parsed on every run, so headers pasted
    # after an auth expiry are always picked up before resuming.
    logger.info("Loading YouTube Music auth for '%s'", playlist_name)
    ytmusic = load_ytmusic()
    logger.info("YouTube Music auth loaded for '%s'", playlist_name)

    logger.info("Searching YouTube Music for '%s': %d tracks", playlist_name, len(tracks))
    video_ids, missed_tracks = get_video_ids(ytmusic, tracks, progress)
    progress["search_complete"] = True
    _save_progress(progress)

    created_playlist_id = _create_playlist_with_auth_check(
        ytmusic,
        playlist_name,
        video_ids,
    )

    # The transfer succeeded; nothing left to resume.
    _clear_progress()
    logger.info("Transfer completed for '%s': found %d of %d tracks; %d not found",
                playlist_name, len(video_ids), len(tracks), len(missed_tracks))
    logger.info("===== Transfer finished: '%s' (id=%s) =====",
                playlist_name, playlist_id)
    return created_playlist_id, missed_tracks, playlist_name


def _print_auth_expired_instructions(error: AuthExpiredError) -> None:
    """Tell the user how to refresh browser.json and resume the transfer."""

    progress = _load_progress()
    search_complete = bool(progress and progress.get("search_complete"))

    print(
        "\nTransfer paused: your YouTube Music request headers have expired "
        "or are no longer valid.",
        file=sys.stderr,
    )
    if search_complete:
        print(
            f"All {error.tracks_done} tracks were already searched, only the "
            "final playlist needs to be created.",
            file=sys.stderr,
        )
    else:
        print(
            f"Progress was saved at track {error.tracks_done} of "
            f"{error.tracks_total}; nothing found so far will be lost.",
            file=sys.stderr,
        )
    print(
        "\nTo continue:\n"
        "  1. Get a fresh set of request headers from an authenticated\n"
        "     music.youtube.com /browse request (see the instructions on\n"
        "     the website or in the README).\n"
        "  2. Delete the contents of browser.json, paste the new headers\n"
        "     into it, and SAVE the file (Ctrl+S) before closing the editor.\n"
        "  3. Run this script again. It will pick up the new headers and\n"
        "     resume exactly where the transfer stopped.\n"
        "\nThere is no need to press anything here; just edit browser.json,\n"
        "save it, and start the script again when ready.",
        file=sys.stderr,
    )


def main() -> int:
    try:
        created_playlist_id, missed_tracks, playlist_name = transfer_playlist()
    except AuthExpiredError as error:
        logger.exception("Transfer paused because YouTube Music authentication failed")
        logger.info("===== Transfer paused (auth expired) =====")
        _print_auth_expired_instructions(error)
        return 1
    except Exception as error:
        logger.exception("Transfer failed")
        logger.info("===== Transfer failed =====")
        print(f"Transfer failed: {error}", file=sys.stderr)
        return 1

    print(f"Created private YouTube Music playlist: {playlist_name}")
    print(f"Playlist ID: {created_playlist_id}")
    if missed_tracks:
        print("Tracks not added:")
        for track in missed_tracks:
            print(f"- {track}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Moonfin Discord Rich Presence — Cross-Platform Companion App.

Polls a Jellyfin server's /Sessions endpoint for a configured user and sends
official local-IPC Rich Presence ("Watching Moonfin") to Discord Desktop,
with a system tray icon, remote Play/Pause media control, and Settings UI.
"""

from __future__ import annotations

import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

TICKS_PER_SECOND = 10_000_000
PIPE_COUNT = 10
SEEK_DRIFT_THRESHOLD_SEC = 5
APP_VERSION = "1.0.8"
DEFAULT_DISCORD_CLIENT_ID = "1575742747124699228"
DEFAULT_SMALL_IMAGE_KEY = "moonfin"
IS_WINDOWS = sys.platform == "win32"

log = logging.getLogger("MoonfinDiscordRPC")


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    handler = RotatingFileHandler(
        log_path, maxBytes=256 * 1024, backupCount=1, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    log.addHandler(handler)


def open_log_file(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not log_path.exists():
        log_path.touch()
    try:
        if IS_WINDOWS:
            os.startfile(str(log_path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(log_path)])
        else:
            subprocess.Popen(["xdg-open", str(log_path)])
    except OSError as exc:
        log.warning("Failed to open log file %s: %s", log_path, exc)

ENV_KEYS = (
    "DISCORD_CLIENT_ID",
    "JELLYFIN_URL",
    "JELLYFIN_API_KEY",
    "JELLYFIN_USERNAME",
    "JELLYFIN_CLIENT_FILTER",
    "DISCORD_SMALL_IMAGE_KEY",
    "POLL_INTERVAL_SECONDS",
    "PAUSE_TIMEOUT_SECONDS",
    "MDBLIST_API_KEY",
    "UPLOAD_ARTWORK",
)

MDBLIST_API_BASE = "https://api.mdblist.com"
TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
METAHUB_POSTER_URL = "https://images.metahub.space/poster/medium/{imdb_id}/img"
LITTERBOX_API_URL = "https://litterbox.catbox.moe/resources/internals/api.php"
UGUU_API_URL = "https://uguu.se/upload"
PUBLIC_ARTWORK_CACHE_TTL_SEC = 24 * 3600
LITTERBOX_CACHE_TTL_SEC = 10 * 3600  # Refresh before 12h expiry
UGUU_CACHE_TTL_SEC = int(2.5 * 3600)  # Refresh before 3h expiry
UPLOAD_RETRY_BACKOFF_SEC = 60
NETWORK_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    TimeoutError,
    OSError,
)


def _safe_int(value: str | None, default: int, name: str) -> int:
    if not value or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        log.warning("Invalid %s=%r in config; using default %d", name, value, default)
        return default


def get_asset_dir() -> Path:
    """Locate bundled icon assets whether running from source or PyInstaller."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "assets"  # type: ignore[attr-defined]
        if candidate.exists():
            return candidate
    here = Path(__file__).resolve().parent
    if (here / "assets").exists():
        return here / "assets"
    return here


def get_config_path() -> Path:
    """Return .env path: local .env if present (portable/dev), else OS user config dir."""
    if not getattr(sys, "frozen", False):
        local_env = Path(__file__).resolve().parent / ".env"
        if local_env.exists():
            return local_env

    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))

    cfg_dir = base / "MoonfinDiscordRPC"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir / "config.env"


def load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k.strip()] = v
    return env


def save_dotenv(path: Path, cfg: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{k}={cfg.get(k, '').strip()}" for k in ENV_KEYS]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(path, 0o600)


def build_config(raw_cfg: dict[str, str]) -> dict[str, str]:
    return {
        "DISCORD_CLIENT_ID": (
            raw_cfg.get("DISCORD_CLIENT_ID")
            or os.environ.get("DISCORD_CLIENT_ID")
            or DEFAULT_DISCORD_CLIENT_ID
        ).strip(),
        "JELLYFIN_URL": (
            raw_cfg.get("JELLYFIN_URL") or os.environ.get("JELLYFIN_URL", "")
        ).strip(),
        "JELLYFIN_API_KEY": (
            raw_cfg.get("JELLYFIN_API_KEY") or os.environ.get("JELLYFIN_API_KEY", "")
        ).strip(),
        "JELLYFIN_USERNAME": (
            raw_cfg.get("JELLYFIN_USERNAME") or os.environ.get("JELLYFIN_USERNAME", "")
        ).strip(),
        "JELLYFIN_CLIENT_FILTER": raw_cfg.get("JELLYFIN_CLIENT_FILTER", "").strip(),
        "DISCORD_SMALL_IMAGE_KEY": (
            raw_cfg.get("DISCORD_SMALL_IMAGE_KEY") or DEFAULT_SMALL_IMAGE_KEY
        ).strip(),
        "POLL_INTERVAL_SECONDS": (
            raw_cfg.get("POLL_INTERVAL_SECONDS") or "10"
        ).strip(),
        "PAUSE_TIMEOUT_SECONDS": (
            raw_cfg.get("PAUSE_TIMEOUT_SECONDS") or "0"
        ).strip(),
        "MDBLIST_API_KEY": (
            raw_cfg.get("MDBLIST_API_KEY") or os.environ.get("MDBLIST_API_KEY", "")
        ).strip(),
        "UPLOAD_ARTWORK": (
            "true"
            if (raw_cfg.get("UPLOAD_ARTWORK") or "").strip().lower()
            in ("1", "true", "yes", "on")
            else "false"
        ),
    }


def is_config_complete(cfg: dict[str, str]) -> bool:
    return all(
        cfg.get(k, "").strip()
        for k in (
            "DISCORD_CLIENT_ID",
            "JELLYFIN_URL",
            "JELLYFIN_API_KEY",
            "JELLYFIN_USERNAME",
        )
    )


def _unix_ipc_candidates() -> list[str]:
    """Candidate directories for Discord's local IPC socket on macOS/Linux."""
    roots: list[str] = []
    for var in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP"):
        val = os.environ.get(var)
        if val:
            roots.append(val.rstrip("/"))
    if "/tmp" not in roots:
        roots.append("/tmp")

    subdirs = (
        "",
        "app/com.discordapp.Discord",
        "snap.discord",
        "app/com.discordapp.DiscordCanary",
        "app/com.discordapp.DiscordPTB",
    )
    paths: list[str] = []
    seen: set[str] = set()
    for root in roots:
        for sub in subdirs:
            base = f"{root}/{sub}" if sub else root
            for i in range(PIPE_COUNT):
                p = f"{base}/discord-ipc-{i}"
                if p not in seen:
                    seen.add(p)
                    paths.append(p)
    return paths


class DiscordIPC:
    """Cross-platform Discord local IPC client (Windows named pipe / POSIX Unix socket)."""

    def __init__(self, client_id: str) -> None:
        self.client_id = client_id
        self._pipe: Any = None
        self._sock: socket.socket | None = None

    def connect(self) -> bool:
        if self._pipe is not None or self._sock is not None:
            return True

        if IS_WINDOWS:
            for i in range(PIPE_COUNT):
                pipe_path = rf"\\.\pipe\discord-ipc-{i}"
                try:
                    self._pipe = open(pipe_path, "r+b", buffering=0)
                    self._send(0, {"v": 1, "client_id": self.client_id})
                    self._recv()
                    return True
                except OSError:
                    self.close()
            return False

        if not hasattr(socket, "AF_UNIX"):
            return False
        for path in _unix_ipc_candidates():
            if not os.path.exists(path):
                continue
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(5)
                sock.connect(path)
                self._sock = sock
                self._send(0, {"v": 1, "client_id": self.client_id})
                self._recv()
                return True
            except OSError:
                self.close()
        return False

    def close(self) -> None:
        if self._pipe is not None:
            try:
                self._pipe.close()
            except OSError:
                pass
            self._pipe = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _write_exact(self, data: bytes) -> None:
        if self._pipe is not None:
            self._pipe.write(data)
        elif self._sock is not None:
            self._sock.sendall(data)
        else:
            raise OSError("Discord IPC not connected")

    def _read_exact(self, n: int) -> bytes:
        if self._pipe is not None:
            chunk = self._pipe.read(n)
            if not chunk or len(chunk) < n:
                raise OSError("Discord IPC pipe closed")
            return chunk
        if self._sock is not None:
            buf = bytearray()
            while len(buf) < n:
                part = self._sock.recv(n - len(buf))
                if not part:
                    raise OSError("Discord IPC socket closed")
                buf.extend(part)
            return bytes(buf)
        raise OSError("Discord IPC not connected")

    def _send(self, opcode: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        header = struct.pack("<II", opcode, len(data))
        self._write_exact(header + data)

    def _recv(self) -> tuple[int, dict[str, Any]]:
        header = self._read_exact(8)
        opcode, length = struct.unpack("<II", header)
        body = self._read_exact(length)
        return opcode, json.loads(body.decode("utf-8"))

    def set_activity(self, activity: dict[str, Any] | None) -> bool:
        if not self.connect():
            return False
        args: dict[str, Any] = {"pid": os.getpid()}
        if activity is not None:
            args["activity"] = activity
        try:
            self._send(
                1,
                {
                    "cmd": "SET_ACTIVITY",
                    "args": args,
                    "nonce": str(uuid.uuid4()),
                },
            )
            _, resp = self._recv()
            if resp.get("evt") == "ERROR":
                log.warning("Discord SET_ACTIVITY error: %s", resp.get("data"))
            return True
        except OSError as exc:
            log.warning("Discord IPC send failed: %s", exc)
            self.close()
            return False


def fetch_sessions(jellyfin_url: str, api_key: str) -> list[dict[str, Any]]:
    url = f"{jellyfin_url.rstrip('/')}/Sessions"
    req = urllib.request.Request(
        url,
        headers={
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_playstate_command(
    jellyfin_url: str, api_key: str, session_id: str, command: str
) -> bool:
    """Send a Jellyfin remote playstate command (Pause, Unpause, PlayPause)."""
    url = f"{jellyfin_url.rstrip('/')}/Sessions/{session_id}/Playing/{command}"
    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}"',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            return True
    except NETWORK_ERRORS as exc:
        log.warning("Remote playstate command %s failed: %s", command, exc)
        return False


def _build_multipart(
    file_field: str,
    filename: str,
    data: bytes,
    extra_fields: tuple[tuple[str, str], ...] = (),
) -> tuple[bytes, str]:
    boundary = "----MoonfinBoundary" + uuid.uuid4().hex
    parts = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n"
        ).encode("utf-8")
        for name, val in extra_fields
    ]
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; '
            f'name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: image/jpeg\r\n\r\n"
        ).encode("utf-8")
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _upload_to_uguu(img_bytes: bytes, image_id: str) -> tuple[str, int] | None:
    body, content_type = _build_multipart("files[]", "poster.jpg", img_bytes)
    req = urllib.request.Request(
        UGUU_API_URL,
        data=body,
        headers={
            "Content-Type": content_type,
            "User-Agent": f"MoonfinDiscordRPC/{APP_VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        files = payload.get("files") or []
        pub_url = (files[0].get("url") or "").strip() if files else ""
        if pub_url.startswith("https://"):
            log.info("uguu.se uploaded %s -> %s (%d bytes)", image_id, pub_url, len(img_bytes))
            return pub_url, UGUU_CACHE_TTL_SEC
        log.warning("uguu.se unexpected response for %s: %r", image_id, payload)
        return None
    except (*NETWORK_ERRORS, json.JSONDecodeError) as exc:
        log.warning("uguu.se upload failed for %s: %s", image_id, exc)
        return None


def _upload_to_litterbox(img_bytes: bytes, image_id: str) -> tuple[str, int] | None:
    body, content_type = _build_multipart(
        "fileToUpload",
        "poster.jpg",
        img_bytes,
        extra_fields=(("reqtype", "fileupload"), ("time", "12h")),
    )
    req = urllib.request.Request(
        LITTERBOX_API_URL,
        data=body,
        headers={
            "Content-Type": content_type,
            "User-Agent": f"MoonfinDiscordRPC/{APP_VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            pub_url = resp.read().decode("utf-8").strip()
        if pub_url.startswith("https://"):
            log.info(
                "Litterbox uploaded %s -> %s (%d bytes)", image_id, pub_url, len(img_bytes)
            )
            return pub_url, LITTERBOX_CACHE_TTL_SEC
        log.warning("Litterbox unexpected response for %s: %r", image_id, pub_url[:120])
        return None
    except NETWORK_ERRORS as exc:
        log.warning("Litterbox upload failed for %s: %s", image_id, exc)
        return None


def fetch_item_provider_ids(
    jellyfin_url: str, api_key: str, item_id: str
) -> dict[str, str]:
    """Fetch Jellyfin ProviderIds (Imdb, Tmdb, etc.) for a Movie or Series."""
    url = f"{jellyfin_url.rstrip('/')}/Items?Ids={item_id}&Fields=ProviderIds"
    req = urllib.request.Request(
        url,
        headers={
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            items = json.loads(resp.read().decode("utf-8")).get("Items") or []
        return dict((items[0].get("ProviderIds") or {})) if items else {}
    except (*NETWORK_ERRORS, json.JSONDecodeError) as exc:
        log.warning("Failed to fetch ProviderIds for %s: %s", item_id, exc)
        return {}


def _fetch_mdblist_poster(
    api_key: str,
    item_type: str,
    provider_ids: dict[str, str],
    image_id: str,
    season_number: int | None = None,
) -> tuple[str, int] | None:
    """Resolve a season poster (if available) or show/movie poster from MDBList."""
    tmdb_id = (provider_ids.get("Tmdb") or "").strip()
    imdb_id = (provider_ids.get("Imdb") or "").strip()
    if tmdb_id and item_type in ("Movie", "Episode", "Series"):
        media = "movie" if item_type == "Movie" else "show"
        url = f"{MDBLIST_API_BASE}/tmdb/{media}/{tmdb_id}/?apikey={api_key}"
    elif imdb_id:
        url = f"{MDBLIST_API_BASE}/imdb/{imdb_id}/?apikey={api_key}"
    else:
        return None

    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"MoonfinDiscordRPC/{APP_VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if season_number is not None:
            for season in payload.get("seasons") or []:
                if season.get("season_number") == season_number:
                    spath = (season.get("poster_path") or "").strip()
                    if spath.startswith("/"):
                        poster = f"{TMDB_POSTER_BASE}{spath}"
                        log.info(
                            "MDBList S%d poster resolved for %s -> %s",
                            season_number,
                            image_id,
                            poster,
                        )
                        return poster, PUBLIC_ARTWORK_CACHE_TTL_SEC
                    break
        poster = (payload.get("poster") or "").strip()
        if poster.startswith("https://"):
            log.info("MDBList poster resolved for %s -> %s", image_id, poster)
            return poster, PUBLIC_ARTWORK_CACHE_TTL_SEC
        log.warning("MDBList returned no poster for %s", image_id)
        return None
    except (*NETWORK_ERRORS, json.JSONDecodeError) as exc:
        log.warning("MDBList lookup failed for %s: %s", image_id, exc)
        return None


def _fetch_metahub_poster(
    provider_ids: dict[str, str], image_id: str
) -> tuple[str, int] | None:
    """Verify public IMDb poster on Metahub CDN (no API key, no upload)."""
    imdb_id = (provider_ids.get("Imdb") or "").strip()
    if not imdb_id:
        return None
    url = METAHUB_POSTER_URL.format(imdb_id=imdb_id)
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": f"MoonfinDiscordRPC/{APP_VERSION}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=6):
            log.info("Metahub IMDb poster resolved for %s -> %s", image_id, url)
            return url, PUBLIC_ARTWORK_CACHE_TTL_SEC
    except NETWORK_ERRORS as exc:
        log.warning("Metahub poster check failed for %s (%s): %s", image_id, imdb_id, exc)
        return None


def resolve_artwork_url(
    jellyfin_url: str,
    api_key: str,
    image_id: str,
    item_type: str,
    mdblist_api_key: str = "",
    upload_artwork: bool = False,
    season_number: int | None = None,
) -> tuple[str, int] | None:
    """Resolve public poster URL: MDBList -> Metahub IMDb -> temp host (if enabled)."""
    if item_type in ("Movie", "Episode", "Series"):
        pids = fetch_item_provider_ids(jellyfin_url, api_key, image_id)
        if mdblist_api_key:
            res = _fetch_mdblist_poster(
                mdblist_api_key,
                item_type,
                pids,
                image_id,
                season_number=season_number,
            )
            if res:
                return res
        res = _fetch_metahub_poster(pids, image_id)
        if res:
            return res

    if upload_artwork:
        return upload_poster_to_host(jellyfin_url, api_key, image_id)
    return None


def upload_poster_to_host(
    jellyfin_url: str, api_key: str, image_id: str
) -> tuple[str, int] | None:
    """Download a Jellyfin thumbnail locally and upload to an ephemeral host (uguu.se -> Litterbox)."""
    img_url = (
        f"{jellyfin_url.rstrip('/')}/Items/{image_id}/Images/Primary"
        "?maxWidth=512&format=jpg&quality=85"
    )
    try:
        req = urllib.request.Request(
            img_url,
            headers={
                "X-Emby-Token": api_key,
                "Authorization": f'MediaBrowser Token="{api_key}"',
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            img_bytes = resp.read()
    except NETWORK_ERRORS as exc:
        log.warning("Failed to download Jellyfin poster for %s: %s", image_id, exc)
        return None
    if not img_bytes:
        return None

    return _upload_to_uguu(img_bytes, image_id) or _upload_to_litterbox(
        img_bytes, image_id
    )


def pick_user_session(
    sessions: list[dict[str, Any]],
    username: str,
    client_filter: str = "",
) -> dict[str, Any] | None:
    target = username.strip().lower()
    cf = client_filter.strip().lower()
    candidates: list[dict[str, Any]] = []
    for s in sessions:
        if not s.get("NowPlayingItem"):
            continue
        if (s.get("UserName") or "").strip().lower() != target:
            continue
        if cf and cf not in (s.get("Client") or "").lower():
            continue
        candidates.append(s)
    if not candidates:
        return None
    candidates.sort(key=lambda s: bool((s.get("PlayState") or {}).get("IsPaused")))
    return candidates[0]


def _clamp(text: str, limit: int = 128) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_activity(
    session: dict[str, Any],
    jellyfin_url: str,
    small_image_key: str = DEFAULT_SMALL_IMAGE_KEY,
    now: float | None = None,
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """Build Discord activity dict and a comparison fingerprint."""
    now = time.time() if now is None else now
    item = session["NowPlayingItem"]
    play_state = session.get("PlayState") or {}
    is_paused = bool(play_state.get("IsPaused"))
    item_type = item.get("Type") or ""
    item_id = item.get("Id") or ""
    name = item.get("Name") or "Unknown"
    base_url = jellyfin_url.rstrip("/")

    activity_type = 3  # Watching
    details = name
    state = ""
    image_id = item_id
    large_text = name

    if item_type == "Episode":
        series = item.get("SeriesName") or ""
        season = item.get("ParentIndexNumber")
        ep = item.get("IndexNumber")
        ep_code = ""
        if season is not None and ep is not None:
            ep_code = f"S{season}E{ep}"
        elif ep is not None:
            ep_code = f"E{ep}"
        state = " • ".join(p for p in (series, ep_code) if p) or "TV Show"
        large_text = series or name
        # Prefer the Series poster over per-episode thumbnails to avoid spoilers
        # and reuse one cached artwork upload across all episodes of a show.
        if item.get("SeriesId"):
            image_id = item["SeriesId"]
    elif item_type == "Movie":
        year = item.get("ProductionYear")
        details = f"{name} ({year})" if year else name
        genres = item.get("Genres") or []
        state = " • ".join(genres[:2]) if genres else "Movie"
    elif item_type == "Audio":
        activity_type = 2  # Listening
        artists = item.get("Artists") or []
        album = item.get("Album") or ""
        artist_str = ", ".join(artists[:2])
        state = " • ".join(p for p in (artist_str, album) if p) or "Music"
        large_text = album or name
        if not (item.get("ImageTags") or {}).get("Primary") and item.get("AlbumId"):
            image_id = item["AlbumId"]
    else:
        channel = item.get("ChannelName") or ""
        state = channel or item_type or "Watching"

    details = _clamp(details)
    if len(details) < 2:
        details = details.ljust(2)
    state = _clamp(state)
    if state and len(state) < 2:
        state = state.ljust(2)

    assets: dict[str, str] = {
        "large_image": f"{base_url}/Items/{image_id}/Images/Primary?maxWidth=512",
        "large_text": _clamp(large_text),
        "small_image": small_image_key,
        "small_text": "Paused • Moonfin" if is_paused else "Moonfin",
    }

    activity: dict[str, Any] = {
        "type": activity_type,
        "details": details,
        "assets": assets,
    }
    if state:
        activity["state"] = state

    pos_ticks = play_state.get("PositionTicks") or 0
    runtime_ticks = item.get("RunTimeTicks") or 0
    start_ts: int | None = None
    if not is_paused and runtime_ticks > 0:
        pos_sec = pos_ticks / TICKS_PER_SECOND
        runtime_sec = runtime_ticks / TICKS_PER_SECOND
        start_ts = int(now - pos_sec)
        end_ts = int(start_ts + runtime_sec)
        activity["timestamps"] = {"start": start_ts, "end": end_ts}

    fingerprint = (item_id, is_paused, details, state, image_id)
    return activity, (fingerprint, start_ts)


def needs_update(
    prev_meta: tuple[Any, ...] | None,
    curr_meta: tuple[Any, ...],
) -> bool:
    if prev_meta is None:
        return True
    prev_fp, prev_start = prev_meta
    curr_fp, curr_start = curr_meta
    if prev_fp != curr_fp:
        return True
    if (prev_start is None) != (curr_start is None):
        return True
    if prev_start is not None and curr_start is not None:
        return abs(prev_start - curr_start) > SEEK_DRIFT_THRESHOLD_SEC
    return False


class RPCService:
    """Background polling service with live config reload & playback control."""

    def __init__(self, cfg: dict[str, str], on_status: Any = None) -> None:
        self._lock = threading.Lock()
        self._cfg = dict(cfg)
        self._config_dirty = False
        self._on_status = on_status

        self._paused = False
        self._status = "Idle" if is_config_complete(cfg) else "Not configured"
        self._session_id: str | None = None
        self._media_paused = False
        self._can_remote_control = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

    def get_config(self) -> dict[str, str]:
        with self._lock:
            return dict(self._cfg)

    def reload_config(self, cfg: dict[str, str]) -> None:
        with self._lock:
            self._cfg = dict(cfg)
            self._config_dirty = True
        self._set_status("Idle" if is_config_complete(cfg) else "Not configured")
        self._wake_event.set()

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def media_control_state(self) -> tuple[bool, bool]:
        """Return (can_control, is_media_paused)."""
        with self._lock:
            return (
                bool(self._session_id and self._can_remote_control),
                self._media_paused,
            )

    def _set_media_state(
        self, session_id: str | None, media_paused: bool, can_control: bool
    ) -> None:
        with self._lock:
            self._session_id = session_id
            self._media_paused = media_paused
            self._can_remote_control = can_control

    def toggle_media_playback(self) -> None:
        with self._lock:
            sid = self._session_id
            can_ctrl = self._can_remote_control
            was_paused = self._media_paused
            jf_url = self._cfg.get("JELLYFIN_URL", "")
            api_key = self._cfg.get("JELLYFIN_API_KEY", "")
        if not sid or not can_ctrl or not jf_url or not api_key:
            return
        cmd = "Unpause" if was_paused else "Pause"

        def _worker() -> None:
            if send_playstate_command(jf_url, api_key, sid, cmd):
                self._set_media_state(sid, not was_paused, True)
                if self._on_status is not None:
                    self._on_status()
                for delay in (0.8, 1.7):
                    if self._stop_event.wait(delay):
                        return
                    self._wake_event.set()

        threading.Thread(target=_worker, daemon=True).start()

    def _set_status(self, text: str) -> None:
        changed = False
        with self._lock:
            if self._status != text:
                self._status = text
                changed = True
        if changed and self._on_status is not None:
            self._on_status()

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        with self._lock:
            self._paused = False
            ready = is_config_complete(self._cfg)
        self._set_status("Idle" if ready else "Not configured")
        self._wake_event.set()

    def pause(self) -> None:
        with self._lock:
            self._paused = True
        self._set_status("RPC Disabled")
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        cfg = self.get_config()
        rpc = DiscordIPC(cfg["DISCORD_CLIENT_ID"])
        last_meta: tuple[Any, ...] | None = None
        paused_since: float | None = None
        active_on_discord = False
        artwork_cache: dict[str, tuple[str, float]] = {}
        upload_backoff: dict[str, float] = {}
        last_poll_err: str | None = None

        def clear_discord() -> None:
            nonlocal active_on_discord, last_meta
            if active_on_discord:
                rpc.set_activity(None)
                active_on_discord = False
                last_meta = None

        try:
            while not self._stop_event.is_set():
                self._wake_event.clear()

                with self._lock:
                    dirty = self._config_dirty
                    if dirty:
                        cfg = dict(self._cfg)
                        self._config_dirty = False
                if dirty:
                    artwork_cache.clear()
                    upload_backoff.clear()
                    clear_discord()
                    if rpc.client_id != cfg["DISCORD_CLIENT_ID"]:
                        rpc.close()
                        rpc = DiscordIPC(cfg["DISCORD_CLIENT_ID"])

                poll_sec = min(
                    60,
                    max(2, _safe_int(cfg.get("POLL_INTERVAL_SECONDS"), 10, "POLL_INTERVAL_SECONDS")),
                )
                pause_timeout = _safe_int(
                    cfg.get("PAUSE_TIMEOUT_SECONDS"), 0, "PAUSE_TIMEOUT_SECONDS"
                )

                if not is_config_complete(cfg):
                    self._set_media_state(None, False, False)
                    clear_discord()
                    self._set_status("Not configured")
                    self._wake_event.wait(poll_sec)
                    continue

                jf_url = cfg["JELLYFIN_URL"]
                api_key = cfg["JELLYFIN_API_KEY"]
                username = cfg["JELLYFIN_USERNAME"]
                client_filter = cfg.get("JELLYFIN_CLIENT_FILTER", "")
                small_image = cfg.get("DISCORD_SMALL_IMAGE_KEY") or DEFAULT_SMALL_IMAGE_KEY

                if self.is_paused:
                    paused_since = None
                    clear_discord()
                    try:
                        sessions = fetch_sessions(jf_url, api_key)
                        s = pick_user_session(sessions, username, client_filter)
                        if s:
                            self._set_media_state(
                                s.get("Id"),
                                bool((s.get("PlayState") or {}).get("IsPaused")),
                                bool(s.get("SupportsRemoteControl")),
                            )
                        else:
                            self._set_media_state(None, False, False)
                    except (*NETWORK_ERRORS, json.JSONDecodeError):
                        pass
                    self._wake_event.wait(poll_sec)
                    continue

                try:
                    sessions = fetch_sessions(jf_url, api_key)
                    if last_poll_err is not None:
                        log.info("Reconnected to Jellyfin server.")
                        last_poll_err = None
                    session = pick_user_session(sessions, username, client_filter)
                    now = time.time()

                    if session is None:
                        paused_since = None
                        self._set_media_state(None, False, False)
                        clear_discord()
                        self._set_status("Idle")
                    else:
                        is_paused = bool(
                            (session.get("PlayState") or {}).get("IsPaused")
                        )
                        self._set_media_state(
                            session.get("Id"),
                            is_paused,
                            bool(session.get("SupportsRemoteControl")),
                        )
                        if is_paused:
                            paused_since = paused_since or now
                            if (
                                pause_timeout >= 0
                                and (now - paused_since) >= pause_timeout
                            ):
                                clear_discord()
                                self._set_status("Idle (Playback paused)")
                                self._wake_event.wait(poll_sec)
                                continue
                        else:
                            paused_since = None

                        activity, curr_meta = build_activity(
                            session, jf_url, small_image, now=now
                        )
                        now_item = session.get("NowPlayingItem") or {}
                        item_type = now_item.get("Type") or ""
                        season_num = (
                            now_item.get("ParentIndexNumber")
                            if item_type == "Episode"
                            else None
                        )
                        image_id = curr_meta[0][4]
                        cache_key = (
                            f"{image_id}:s{season_num}"
                            if season_num is not None
                            else image_id
                        )
                        mdblist_key = cfg.get("MDBLIST_API_KEY", "")
                        upload_art = cfg.get("UPLOAD_ARTWORK") == "true"
                        if item_type in ("Movie", "Episode", "Series") or upload_art:
                            cached = artwork_cache.get(cache_key)
                            pub_url: str | None = None
                            if cached and now < cached[1]:
                                pub_url = cached[0]
                            elif now >= upload_backoff.get(cache_key, 0.0):
                                resolved = resolve_artwork_url(
                                    jf_url,
                                    api_key,
                                    image_id,
                                    item_type,
                                    mdblist_api_key=mdblist_key,
                                    upload_artwork=upload_art,
                                    season_number=season_num,
                                )
                                if resolved:
                                    pub_url, ttl_sec = resolved
                                    artwork_cache[cache_key] = (pub_url, now + ttl_sec)
                                    upload_backoff.pop(cache_key, None)
                                else:
                                    upload_backoff[cache_key] = (
                                        now + UPLOAD_RETRY_BACKOFF_SEC
                                    )
                            if pub_url:
                                activity["assets"]["large_image"] = pub_url
                        # Include resolved large_image in fingerprint so a retry
                        # after a transient host failure pushes the poster.
                        curr_meta = (
                            curr_meta[0] + (activity["assets"]["large_image"],),
                            curr_meta[1],
                        )
                        label = (
                            activity.get("state") or activity["details"]
                            if item_type == "Episode"
                            else activity["details"]
                        )
                        verb = "Listening" if activity["type"] == 2 else "Watching"
                        if not active_on_discord or needs_update(last_meta, curr_meta):
                            if rpc.set_activity(activity):
                                active_on_discord = True
                                last_meta = curr_meta
                                log.info(
                                    "Presence updated: %s: %s | image=%s",
                                    verb,
                                    label,
                                    activity["assets"]["large_image"],
                                )
                                self._set_status(f"{verb}: {label}")
                            else:
                                active_on_discord = False
                                last_meta = None
                                self._set_status("Waiting for Discord")
                        else:
                            self._set_status(f"{verb}: {label}")
                except (*NETWORK_ERRORS, json.JSONDecodeError) as exc:
                    err_str = str(exc)
                    if err_str != last_poll_err:
                        log.warning("Poll error: %s", err_str)
                        last_poll_err = err_str
                    self._set_status("Reconnecting…")

                self._wake_event.wait(poll_sec)
        finally:
            clear_discord()
            rpc.close()


# --- Settings Dialog (stdlib tkinter) ---

_settings_lock = threading.Lock()
_settings_open = False


def _run_settings_window(
    config_path: Path, asset_dir: Path, service: RPCService | None = None
) -> None:
    """Display the Settings dialog synchronously on the calling thread."""
    import tkinter as tk
    from tkinter import ttk

    cfg = (
        service.get_config()
        if service is not None
        else build_config(load_dotenv(config_path))
    )
    root = tk.Tk()
    root.title("Moonfin Discord RPC — Settings")
    root.resizable(False, False)

    if IS_WINDOWS and (asset_dir / "moonfin.ico").exists():
        try:
            root.iconbitmap(str(asset_dir / "moonfin.ico"))
        except tk.TclError:
            pass
    elif (asset_dir / "moonfin.png").exists():
        try:
            root.iconphoto(True, tk.PhotoImage(file=str(asset_dir / "moonfin.png")))
        except tk.TclError:
            pass

    frm = ttk.Frame(root, padding=14)
    frm.grid(sticky="nsew")

    url_var = tk.StringVar(value=cfg.get("JELLYFIN_URL", ""))
    key_var = tk.StringVar(value=cfg.get("JELLYFIN_API_KEY", ""))
    user_var = tk.StringVar(value=cfg.get("JELLYFIN_USERNAME", ""))
    filter_var = tk.StringVar(value=cfg.get("JELLYFIN_CLIENT_FILTER", ""))
    poll_var = tk.StringVar(value=cfg.get("POLL_INTERVAL_SECONDS", "10"))
    mdblist_var = tk.StringVar(value=cfg.get("MDBLIST_API_KEY", ""))
    upload_art_var = tk.BooleanVar(value=cfg.get("UPLOAD_ARTWORK", "false") == "true")
    keep_paused_var = tk.BooleanVar(
        value=_safe_int(cfg.get("PAUSE_TIMEOUT_SECONDS"), 0, "PAUSE_TIMEOUT_SECONDS") < 0
    )
    show_key_var = tk.BooleanVar(value=False)
    show_mdblist_var = tk.BooleanVar(value=False)
    msg_var = tk.StringVar(value="")

    rows = [
        ("Jellyfin Server URL:", url_var, False),
        ("Jellyfin API Key:", key_var, True),
        ("Jellyfin Username:", user_var, False),
        ("Client Filter (optional):", filter_var, False),
        ("Poll Interval (2–60 seconds):", poll_var, False),
        ("MDBList API Key (optional):", mdblist_var, True),
    ]
    masked_entries: dict[int, ttk.Entry] = {}
    for r, (label, var, masked) in enumerate(rows):
        ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 10))
        entry = ttk.Entry(frm, textvariable=var, width=40, show="•" if masked else "")
        entry.grid(row=r, column=1, sticky="ew", pady=4)
        if masked:
            masked_entries[r] = entry

    ttk.Checkbutton(
        frm,
        text="Show",
        variable=show_key_var,
        command=lambda: masked_entries[1].configure(
            show="" if show_key_var.get() else "•"
        ),
    ).grid(row=1, column=2, padx=(6, 0))
    ttk.Checkbutton(
        frm,
        text="Show",
        variable=show_mdblist_var,
        command=lambda: masked_entries[5].configure(
            show="" if show_mdblist_var.get() else "•"
        ),
    ).grid(row=5, column=2, padx=(6, 0))

    ttk.Label(
        frm,
        text="Client Filter: blank = all apps, or e.g. 'Moonfin' to only scrobble Moonfin.",
        foreground="#666",
    ).grid(row=len(rows), column=0, columnspan=3, sticky="w", pady=(2, 0))

    ttk.Checkbutton(
        frm,
        text="Fallback: upload artwork via temporary host (music / non-IMDb items)",
        variable=upload_art_var,
    ).grid(row=len(rows) + 1, column=0, columnspan=3, sticky="w", pady=(8, 0))

    ttk.Checkbutton(
        frm,
        text="Keep Discord status visible while paused",
        variable=keep_paused_var,
    ).grid(row=len(rows) + 2, column=0, columnspan=3, sticky="w", pady=(4, 0))

    msg_lbl = ttk.Label(frm, textvariable=msg_var, foreground="#444")
    msg_lbl.grid(row=len(rows) + 3, column=0, columnspan=3, sticky="w", pady=(8, 4))

    def on_test() -> None:
        u = url_var.get().strip()
        k = key_var.get().strip()
        if not u or not k:
            msg_lbl.configure(foreground="#b00020")
            msg_var.set("Enter Jellyfin Server URL and API Key first.")
            return
        try:
            sessions = fetch_sessions(u, k)
            msg_lbl.configure(foreground="#1b5e20")
            msg_var.set(f"Connected ({len(sessions)} active server session(s)).")
        except Exception as exc:  # noqa: BLE001
            msg_lbl.configure(foreground="#b00020")
            msg_var.set(_clamp(f"Connection failed: {exc}", 90))

    def on_save() -> None:
        try:
            raw_poll = int(poll_var.get().strip() or "10")
            if not (2 <= raw_poll <= 60):
                raise ValueError
            poll_val = str(raw_poll)
        except ValueError:
            msg_lbl.configure(foreground="#b00020")
            msg_var.set("Poll Interval must be a number between 2 and 60.")
            return

        new_cfg = build_config(
            {
                **cfg,
                "JELLYFIN_URL": url_var.get().strip(),
                "JELLYFIN_API_KEY": key_var.get().strip(),
                "JELLYFIN_USERNAME": user_var.get().strip(),
                "JELLYFIN_CLIENT_FILTER": filter_var.get().strip(),
                "POLL_INTERVAL_SECONDS": poll_val,
                "PAUSE_TIMEOUT_SECONDS": "-1" if keep_paused_var.get() else "0",
                "MDBLIST_API_KEY": mdblist_var.get().strip(),
                "UPLOAD_ARTWORK": "true" if upload_art_var.get() else "false",
            }
        )
        save_dotenv(config_path, new_cfg)
        if service is not None:
            service.reload_config(new_cfg)
        root.destroy()

    btns = ttk.Frame(frm)
    btns.grid(row=len(rows) + 4, column=0, columnspan=3, sticky="e", pady=(8, 0))
    ttk.Button(btns, text="Test Connection", command=on_test).pack(
        side="left", padx=(0, 8)
    )
    ttk.Button(btns, text="Save", command=on_save).pack(side="left", padx=(0, 6))
    ttk.Button(btns, text="Cancel", command=root.destroy).pack(side="left")

    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_width()) // 2
    y = (root.winfo_screenheight() - root.winfo_height()) // 2
    root.geometry(f"+{x}+{y}")
    root.lift()
    root.attributes("-topmost", True)
    root.after(150, lambda: root.attributes("-topmost", False))
    root.mainloop()


def open_settings_dialog(
    config_path: Path, asset_dir: Path, service: RPCService
) -> None:
    """Open the Settings window (child process on macOS so Tk runs on its main thread)."""
    global _settings_open
    with _settings_lock:
        if _settings_open:
            return
        _settings_open = True

    def _ui() -> None:
        global _settings_open
        try:
            if sys.platform == "darwin":
                cmd = (
                    [sys.executable, "--settings"]
                    if getattr(sys, "frozen", False)
                    else [sys.executable, str(Path(__file__).resolve()), "--settings"]
                )
                subprocess.run(cmd, check=False)
                service.reload_config(build_config(load_dotenv(config_path)))
            else:
                _run_settings_window(config_path, asset_dir, service)
        finally:
            with _settings_lock:
                _settings_open = False

    threading.Thread(target=_ui, daemon=True).start()


# --- Windows Native Tray (pure stdlib ctypes) ---

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    WM_APP = 0x8000
    WM_TRAYICON = WM_APP + 1
    WM_UPDATE_TRAY = WM_APP + 2
    WM_COMMAND = 0x0111
    WM_DESTROY = 0x0002
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x00000010
    LR_DEFAULTSIZE = 0x00000040

    MF_STRING = 0x00000000
    MF_GRAYED = 0x00000001
    MF_SEPARATOR = 0x00000800
    TPM_RIGHTBUTTON = 0x0002

    ID_START = 1001
    ID_PAUSE = 1002
    ID_STOP = 1003
    ID_MEDIA_PLAYPAUSE = 1004
    ID_SETTINGS = 1005
    ID_OPEN_LOG = 1006

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(
        LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    def _setup_win32():
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = LRESULT
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(NOTIFYICONDATAW),
        ]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        return user32, shell32, kernel32

    def acquire_single_instance_mutex() -> Any:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        k32.CreateMutexW.restype = wintypes.HANDLE
        handle = k32.CreateMutexW(
            None, False, "Local\\MoonfinDiscordRPC_SingleInstance"
        )
        if ctypes.get_last_error() == 183:
            return None
        return handle

    def run_windows_tray(
        cfg: dict[str, str], config_path: Path, asset_dir: Path
    ) -> int:
        mutex = acquire_single_instance_mutex()
        if mutex is None:
            return 0

        user32, shell32, kernel32 = _setup_win32()
        hinstance = kernel32.GetModuleHandleW(None)
        wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        def load_icon(filename: str) -> wintypes.HICON:
            path = asset_dir / filename
            if path.exists():
                icon = user32.LoadImageW(
                    None, str(path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
                )
                if icon:
                    return icon
            return user32.LoadImageW(
                None,
                ctypes.cast(32512, wintypes.LPCWSTR),
                IMAGE_ICON,
                0,
                0,
                LR_DEFAULTSIZE,
            )

        icon_active = load_icon("moonfin.ico")
        icon_paused = load_icon("moonfin_paused.ico") or icon_active
        hwnd_box: list[wintypes.HWND | None] = [None]

        def notify_ui() -> None:
            hwnd = hwnd_box[0]
            if hwnd:
                user32.PostMessageW(hwnd, WM_UPDATE_TRAY, 0, 0)

        service = RPCService(cfg, on_status=notify_ui)

        def make_nid(hwnd: wintypes.HWND) -> NOTIFYICONDATAW:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAYICON
            nid.hIcon = icon_paused if service.is_paused else icon_active
            nid.szTip = _clamp(f"Moonfin Discord RPC — {service.status}", 127)
            return nid

        def show_menu(hwnd: wintypes.HWND) -> None:
            menu = user32.CreatePopupMenu()
            status_label = _clamp(f"Moonfin: {service.status}", 64).replace("&", "&&")
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, status_label)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)

            can_ctrl, media_paused = service.media_control_state
            if can_ctrl:
                media_label = "Resume Media" if media_paused else "Pause Media"
                user32.AppendMenuW(menu, MF_STRING, ID_MEDIA_PLAYPAUSE, media_label)
            else:
                user32.AppendMenuW(
                    menu, MF_STRING | MF_GRAYED, ID_MEDIA_PLAYPAUSE, "Play / Pause Media"
                )

            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            start_flags = MF_STRING if service.is_paused else (MF_STRING | MF_GRAYED)
            pause_flags = (MF_STRING | MF_GRAYED) if service.is_paused else MF_STRING
            user32.AppendMenuW(menu, start_flags, ID_START, "Enable Discord RPC")
            user32.AppendMenuW(menu, pause_flags, ID_PAUSE, "Disable Discord RPC")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_SETTINGS, "Settings…")
            user32.AppendMenuW(menu, MF_STRING, ID_OPEN_LOG, "Open Log")
            user32.AppendMenuW(menu, MF_STRING, ID_STOP, "Quit")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
            user32.PostMessageW(hwnd, 0, 0, 0)
            user32.DestroyMenu(menu)

        def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_TRAYICON and lparam in (WM_RBUTTONUP, WM_LBUTTONUP):
                show_menu(hwnd)
                return 0
            if msg == WM_UPDATE_TRAY:
                nid = make_nid(hwnd)
                shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
                return 0
            if msg == wm_taskbar_created:
                nid = make_nid(hwnd)
                shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == ID_MEDIA_PLAYPAUSE:
                    service.toggle_media_playback()
                elif cmd == ID_START:
                    service.start()
                elif cmd == ID_PAUSE:
                    service.pause()
                elif cmd == ID_SETTINGS:
                    open_settings_dialog(config_path, asset_dir, service)
                elif cmd == ID_OPEN_LOG:
                    open_log_file(config_path.with_name("moonfin_rpc.log"))
                elif cmd == ID_STOP:
                    user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                nid = make_nid(hwnd)
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                service.stop()
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wnd_proc_ref = WNDPROC(wnd_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = wnd_proc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = "MoonfinDiscordRPCTrayWindow"
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0,
            wc.lpszClassName,
            "Moonfin Discord RPC",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        hwnd_box[0] = hwnd

        nid = make_nid(hwnd)
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        service.start()

        if not is_config_complete(cfg):
            open_settings_dialog(config_path, asset_dir, service)

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if icon_active:
            user32.DestroyIcon(icon_active)
        if icon_paused and icon_paused != icon_active:
            user32.DestroyIcon(icon_paused)
        return 0


# --- macOS & Linux Tray (pystray + Pillow) ---


def run_pystray(cfg: dict[str, str], config_path: Path, asset_dir: Path) -> int:
    try:
        import pystray
        from PIL import Image
    except ImportError:
        print(
            "pystray and pillow are required for the macOS/Linux tray icon. "
            "Install them with `pip install pystray pillow` or run with `--no-tray`.",
            file=sys.stderr,
        )
        return 1

    img_active = Image.open(asset_dir / "moonfin.png")
    img_paused = (
        Image.open(asset_dir / "moonfin_paused.png")
        if (asset_dir / "moonfin_paused.png").exists()
        else img_active
    )

    icon_box: list[Any] = [None]

    def notify_ui() -> None:
        ic = icon_box[0]
        if ic is not None:
            ic.icon = img_paused if service.is_paused else img_active
            ic.title = _clamp(f"Moonfin Discord RPC — {service.status}", 127)
            ic.update_menu()

    service = RPCService(cfg, on_status=notify_ui)

    def media_label(_item: Any) -> str:
        can_ctrl, media_paused = service.media_control_state
        if not can_ctrl:
            return "Play / Pause Media"
        return "Resume Media" if media_paused else "Pause Media"

    def on_quit(ic: Any, _item: Any) -> None:
        service.stop()
        ic.stop()

    menu = pystray.Menu(
        pystray.MenuItem(
            lambda _i: _clamp(f"Moonfin: {service.status}", 64), None, enabled=False
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            media_label,
            lambda _ic, _i: service.toggle_media_playback(),
            enabled=lambda _i: service.media_control_state[0],
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Enable Discord RPC",
            lambda _ic, _i: service.start(),
            enabled=lambda _i: service.is_paused,
        ),
        pystray.MenuItem(
            "Disable Discord RPC",
            lambda _ic, _i: service.pause(),
            enabled=lambda _i: not service.is_paused,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Settings…",
            lambda _ic, _i: open_settings_dialog(config_path, asset_dir, service),
        ),
        pystray.MenuItem(
            "Open Log",
            lambda _ic, _i: open_log_file(config_path.with_name("moonfin_rpc.log")),
        ),
        pystray.MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon(
        "MoonfinDiscordRPC", img_active, "Moonfin Discord RPC", menu=menu
    )
    icon_box[0] = icon

    def setup(ic: Any) -> None:
        ic.visible = True
        service.start()
        if not is_config_complete(cfg):
            open_settings_dialog(config_path, asset_dir, service)

    icon.run(setup=setup)
    return 0


def run_self_tests() -> None:
    ep_session = {
        "UserName": "Matthew",
        "Client": "Moonfin",
        "NowPlayingItem": {
            "Id": "ep123",
            "SeriesId": "ser456",
            "Type": "Episode",
            "Name": "Why Did You Have to Ruin Everything?",
            "SeriesName": "Sweetpea",
            "ParentIndexNumber": 2,
            "IndexNumber": 1,
            "RunTimeTicks": 3096 * TICKS_PER_SECOND,
            "ImageTags": {"Primary": "abc"},
        },
        "PlayState": {
            "IsPaused": False,
            "PositionTicks": 793 * TICKS_PER_SECOND,
        },
    }
    act, meta1 = build_activity(
        ep_session, "https://jellyfin.example.com", "moonfin", now=10_000.0
    )
    assert act["type"] == 3
    assert act["details"] == "Why Did You Have to Ruin Everything?"
    assert act["state"] == "Sweetpea • S2E1"
    assert act["assets"]["small_image"] == "moonfin"
    assert act["assets"]["large_image"] == (
        "https://jellyfin.example.com/Items/ser456/Images/Primary?maxWidth=512"
    )
    assert act["timestamps"] == {"start": 9207, "end": 12303}

    _, meta_same = build_activity(
        ep_session, "https://jellyfin.example.com", "moonfin", now=10_001.0
    )
    assert not needs_update(meta1, meta_same)
    _, meta_seek = build_activity(
        ep_session, "https://jellyfin.example.com", "moonfin", now=10_020.0
    )
    assert needs_update(meta1, meta_seek)

    paused_session = {
        **ep_session,
        "PlayState": {"IsPaused": True, "PositionTicks": 793 * TICKS_PER_SECOND},
    }
    act_p, _ = build_activity(
        paused_session, "https://jellyfin.example.com", "moonfin", now=10_000.0
    )
    assert "timestamps" not in act_p
    assert pick_user_session([paused_session, ep_session], "matthew") is ep_session

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.env"
        cfg = build_config(
            {
                "JELLYFIN_URL": "https://jellyfin.example.com",
                "JELLYFIN_API_KEY": "secret123",
                "JELLYFIN_USERNAME": "Alex",
            }
        )
        assert cfg["DISCORD_CLIENT_ID"] == DEFAULT_DISCORD_CLIENT_ID
        assert cfg["UPLOAD_ARTWORK"] == "false"
        assert is_config_complete(cfg)
        save_dotenv(p, cfg)
        assert build_config(load_dotenv(p)) == cfg

        cfg_up = build_config({**cfg, "UPLOAD_ARTWORK": "true"})
        assert cfg_up["UPLOAD_ARTWORK"] == "true"
        save_dotenv(p, cfg_up)
        assert build_config(load_dotenv(p)) == cfg_up

    assert len(_unix_ipc_candidates()) >= PIPE_COUNT
    assert _safe_int("10s", 10, "POLL_INTERVAL_SECONDS") == 10
    assert _safe_int("7", 10, "POLL_INTERVAL_SECONDS") == 7

    # Offline test for multipart builder and uguu.se -> Litterbox fallback.
    body, ct = _build_multipart(
        "fileToUpload", "poster.jpg", b"\xff\xd8\xff", extra_fields=(("time", "12h"),)
    )
    assert ct.startswith("multipart/form-data; boundary=")
    assert b'name="time"\r\n\r\n12h\r\n' in body and b"\xff\xd8\xff" in body

    from unittest.mock import MagicMock, patch

    fake_resp = MagicMock()
    fake_resp.__enter__.return_value.read.return_value = b"\xff\xd8\xff\xe0"
    with (
        patch("urllib.request.urlopen", return_value=fake_resp),
        patch.object(sys.modules[__name__], "_upload_to_uguu", return_value=None),
        patch.object(
            sys.modules[__name__],
            "_upload_to_litterbox",
            return_value=("https://litter.catbox.moe/fallback.jpg", LITTERBOX_CACHE_TTL_SEC),
        ),
    ):
        res = upload_poster_to_host("https://jellyfin.example.com", "key", "ser456")
        assert res == ("https://litter.catbox.moe/fallback.jpg", LITTERBOX_CACHE_TTL_SEC)

    # Offline test for artwork priority: MDBList -> Metahub IMDb -> temp host.
    mod = sys.modules[__name__]
    with (
        patch.object(mod, "fetch_item_provider_ids", return_value={"Imdb": "tt11218290", "Tmdb": "218347"}),
        patch.object(mod, "_fetch_mdblist_poster", return_value=("https://image.tmdb.org/p.jpg", PUBLIC_ARTWORK_CACHE_TTL_SEC)),
        patch.object(mod, "_fetch_metahub_poster", return_value=("https://images.metahub.space/poster/medium/tt11218290/img", PUBLIC_ARTWORK_CACHE_TTL_SEC)),
    ):
        assert resolve_artwork_url("https://jf", "k", "ser456", "Episode", mdblist_api_key="mdb123")[0] == "https://image.tmdb.org/p.jpg"
        assert resolve_artwork_url("https://jf", "k", "ser456", "Episode", mdblist_api_key="")[0] == "https://images.metahub.space/poster/medium/tt11218290/img"

    # Offline test for MDBList per-season poster vs show-poster fallback.
    mdb_payload = json.dumps(
        {
            "poster": "https://image.tmdb.org/t/p/original/show.jpg",
            "seasons": [
                {"season_number": 1, "poster_path": "/s1.jpg"},
                {"season_number": 2, "poster_path": None},
            ],
        }
    ).encode("utf-8")
    mdb_resp = MagicMock()
    mdb_resp.__enter__.return_value.read.return_value = mdb_payload
    with patch("urllib.request.urlopen", return_value=mdb_resp):
        assert _fetch_mdblist_poster("k", "Episode", {"Tmdb": "1"}, "ser1", season_number=1)[0] == f"{TMDB_POSTER_BASE}/s1.jpg"
        assert _fetch_mdblist_poster("k", "Episode", {"Tmdb": "1"}, "ser1", season_number=2)[0] == "https://image.tmdb.org/t/p/original/show.jpg"

    asset_dir = get_asset_dir()
    assert (asset_dir / "moonfin.ico").exists()
    assert (asset_dir / "moonfin.png").exists()
    print("All self-tests passed.")


def main() -> int:
    if "--test" in sys.argv:
        run_self_tests()
        return 0

    asset_dir = get_asset_dir()
    config_path = get_config_path()
    if "--settings" in sys.argv:
        _run_settings_window(config_path, asset_dir, service=None)
        return 0
    setup_logging(config_path.with_name("moonfin_rpc.log"))
    log.info("Starting Moonfin Discord RPC v%s (config=%s)", APP_VERSION, config_path)
    cfg = build_config(load_dotenv(config_path))

    if "--no-tray" in sys.argv:
        if not is_config_complete(cfg):
            print(
                f"Missing required settings in {config_path} "
                "(JELLYFIN_URL, JELLYFIN_API_KEY, JELLYFIN_USERNAME).",
                file=sys.stderr,
            )
            return 1
        svc = RPCService(cfg)
        svc.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            svc.stop()
        return 0

    if IS_WINDOWS:
        return run_windows_tray(cfg, config_path, asset_dir)
    return run_pystray(cfg, config_path, asset_dir)


if __name__ == "__main__":
    raise SystemExit(main())

"""
Listen-only log of the LINE group chat (owner, 1 Dec 2026: "start collecting data from the line group chat for a couple days ...
then we can analyse and see what we can do with the data").

Every webhook event NongTick receives -- also while the bot itself is OFF (NONGTICK_ON not 1) -- is stored here, and nothing is ever
sent back: no reply, no push. Photos / files / voice / video are downloaded at once (LINE keeps their content only for a while) into
<DB_PATH folder>/line_media/. Turn it off with LINE_LOG=0 in Railway.

Read it back (DASHBOARD_TOKEN required; refused when no token is configured):
  GET /line-log.csv?token=...                 every row, newest last
  GET /line-log/stats?token=...               counts per day / person / type
  GET /line-log/media/{row id}?token=...      one stored photo or file
"""
import csv
import io
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Query
from fastapi.responses import FileResponse, JSONResponse, Response

from app.config import settings
from app.line_client import _headers, download_message_content

logger = logging.getLogger("ticketing.line_log")
router = APIRouter()

MEDIA_TYPES = {"image": ".jpg", "video": ".mp4", "audio": ".m4a", "file": ""}
MAX_MEDIA = 25 * 1024 * 1024
_lock = threading.Lock()
_names: dict = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS line_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at  TEXT NOT NULL,            -- when we got it (UTC ISO)
    event_at     TEXT,                     -- LINE's own timestamp (UTC ISO)
    event_type   TEXT NOT NULL,            -- message, join, leave, memberJoined, memberLeft, unsend, ...
    source_type  TEXT,                     -- group, room, user
    group_id     TEXT,
    user_id      TEXT,
    display_name TEXT,
    message_type TEXT,                     -- text, image, file, sticker, location, ...
    message_id   TEXT,
    text         TEXT,
    file_name    TEXT,
    media_path   TEXT,                     -- relative to the media folder, once downloaded
    raw          TEXT NOT NULL             -- the whole event as LINE sent it
);
CREATE INDEX IF NOT EXISTS idx_line_log_received ON line_log (received_at);
"""


def enabled() -> bool:
    return os.environ.get("LINE_LOG", "1").strip() != "0"


def media_dir() -> Path:
    d = Path(settings.db_path).resolve().parent / "line_media"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _iso_ms(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _display_name(source: dict) -> str | None:
    """The sender's LINE name (group member profile, else the 1:1 profile); cached. Never raises."""
    uid = source.get("userId")
    if not uid:
        return None
    gid = source.get("groupId") or source.get("roomId")
    key = (gid, uid)
    if key in _names:
        return _names[key]
    name = None
    try:
        if source.get("groupId"):
            url = f"https://api.line.me/v2/bot/group/{source['groupId']}/member/{uid}"
        elif source.get("roomId"):
            url = f"https://api.line.me/v2/bot/room/{source['roomId']}/member/{uid}"
        else:
            url = f"https://api.line.me/v2/bot/profile/{uid}"
        r = httpx.get(url, headers=_headers(), timeout=10)
        if r.status_code == 200:
            name = r.json().get("displayName")
    except Exception:  # noqa: BLE001 -- a missing name never loses the message
        logger.exception("line_log: profile lookup failed")
    _names[key] = name
    return name


def _store_media(row_id: int, message: dict) -> str | None:
    kind = message.get("type")
    if kind not in MEDIA_TYPES or not message.get("id"):
        return None
    data = download_message_content(message["id"])
    if len(data) > MAX_MEDIA:
        logger.warning("line_log: media %s too large (%s bytes), not kept", message["id"], len(data))
        return None
    ext = MEDIA_TYPES[kind] or Path(str(message.get("fileName") or "")).suffix[:10]
    name = f"{row_id}_{message['id']}{ext}"
    (media_dir() / name).write_bytes(data)
    return name


def record(events: list[dict]) -> int:
    """Store every event; download media. Runs after the webhook has answered LINE (background task). Never raises."""
    if not enabled():
        return 0
    n = 0
    for ev in events or []:
        try:
            src = ev.get("source") or {}
            msg = ev.get("message") or {}
            with _lock:
                conn = _conn()
                try:
                    cur = conn.execute(
                        "INSERT INTO line_log (received_at, event_at, event_type, source_type, group_id, user_id, display_name, "
                        "message_type, message_id, text, file_name, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (datetime.now(timezone.utc).isoformat(), _iso_ms(ev.get("timestamp")), ev.get("type") or "?",
                         src.get("type"), src.get("groupId") or src.get("roomId"), src.get("userId"), None,
                         msg.get("type"), msg.get("id"), msg.get("text"), msg.get("fileName"),
                         json.dumps(ev, ensure_ascii=False)))
                    conn.commit()
                    row_id = cur.lastrowid
                finally:
                    conn.close()
            n += 1
            name = _display_name(src)
            path = None
            try:
                path = _store_media(row_id, msg)
            except Exception:  # noqa: BLE001
                logger.exception("line_log: media download failed for %s", msg.get("id"))
            if name or path:
                with _lock:
                    conn = _conn()
                    try:
                        conn.execute("UPDATE line_log SET display_name = ?, media_path = ? WHERE id = ?", (name, path, row_id))
                        conn.commit()
                    finally:
                        conn.close()
        except Exception:  # noqa: BLE001 -- one bad event never stops the rest
            logger.exception("line_log: could not store event")
    return n


# ------------------------------------------------------------------ reading it back
def _token_ok(token: str) -> bool:
    return bool(settings.dashboard_token) and token == settings.dashboard_token


def _forbidden() -> JSONResponse:
    return JSONResponse({"error": "forbidden"}, status_code=403)


COLS = ["id", "received_at", "event_at", "event_type", "source_type", "group_id", "user_id", "display_name", "message_type",
        "message_id", "text", "file_name", "media_path"]


@router.get("/line-log.csv")
def line_log_csv(token: str = Query(default="")):
    if not _token_ok(token):
        return _forbidden()
    conn = _conn()
    try:
        rows = conn.execute(f"SELECT {', '.join(COLS)} FROM line_log ORDER BY id").fetchall()
    finally:
        conn.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(COLS)
    for r in rows:
        w.writerow([r[c] for c in COLS])
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="line-log.csv"'})


@router.get("/line-log/stats")
def line_log_stats(token: str = Query(default="")):
    if not _token_ok(token):
        return _forbidden()
    conn = _conn()
    try:
        q = lambda sql: [dict(r) for r in conn.execute(sql).fetchall()]  # noqa: E731
        return {
            "on": enabled(),
            "total": conn.execute("SELECT COUNT(*) FROM line_log").fetchone()[0],
            "first": conn.execute("SELECT MIN(received_at) FROM line_log").fetchone()[0],
            "last": conn.execute("SELECT MAX(received_at) FROM line_log").fetchone()[0],
            "by_day": q("SELECT substr(received_at, 1, 10) AS day, COUNT(*) AS n FROM line_log GROUP BY day ORDER BY day"),
            "by_type": q("SELECT event_type, message_type, COUNT(*) AS n FROM line_log GROUP BY event_type, message_type ORDER BY n DESC"),
            "by_person": q("SELECT COALESCE(display_name, user_id) AS who, COUNT(*) AS n FROM line_log GROUP BY who ORDER BY n DESC"),
            "groups": q("SELECT group_id, source_type, COUNT(*) AS n FROM line_log GROUP BY group_id, source_type ORDER BY n DESC"),
            "media_kept": conn.execute("SELECT COUNT(*) FROM line_log WHERE media_path IS NOT NULL").fetchone()[0],
        }
    finally:
        conn.close()


@router.get("/line-log/media/{row_id}")
def line_log_media(row_id: int, token: str = Query(default="")):
    if not _token_ok(token):
        return _forbidden()
    conn = _conn()
    try:
        r = conn.execute("SELECT media_path FROM line_log WHERE id = ?", (row_id,)).fetchone()
    finally:
        conn.close()
    if not r or not r["media_path"]:
        return JSONResponse({"error": "not found"}, status_code=404)
    path = media_dir() / Path(r["media_path"]).name
    if not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, filename=path.name)

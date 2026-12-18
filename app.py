"""墨以文化活动策划助手的本地全栈数据服务。

前端使用 index.html，后端使用 Python 标准库提供 JSON API，正式数据存储在
SQLite events.db。首次启动会把旧版 data.json 迁移到数据库，之后不再依赖 JSON
文件。报名和提醒都绑定当前 event_id，不会建立跨活动人员库。
"""
from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import socket
import uuid
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import qrcode
from qrcode.image.svg import SvgPathImage

ROOT = Path(__file__).resolve().parent
DB_FILE = ROOT / "events.db"
DATA_FILE = ROOT / "data.json"
EVENT_ID = "jiang-an-non-heritage-2026-12-20"
DEFAULT_EVENT = {
    "id": EVENT_ID,
    "theme": "江岸老码头 · 非遗夜游工作坊",
    "date": "2026-12-20",
    "time": "14:00—17:00",
    "venue": "江岸区沿江文化驿站 · 2号厅",
    "capacity": 30,
    "audience": "亲子家庭（8岁以上）",
    "goal": "用一晚时间认识江岸码头记忆，完成一枚“江岸纹样”拓印带回家，让社区居民在共同创作中认识本地非遗。",
}


def lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        address = sock.getsockname()[0]
        sock.close()
        return address
    except OSError:
        return "127.0.0.1"


def connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def read_legacy_store() -> dict:
    if not DATA_FILE.exists():
        return {"event": {}, "attendees": [], "reminders": []}
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"event": {}, "attendees": [], "reminders": []}


def init_database() -> None:
    conn = connection()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            theme TEXT NOT NULL,
            date TEXT NOT NULL,
            time TEXT NOT NULL,
            venue TEXT NOT NULL,
            capacity INTEGER NOT NULL CHECK (capacity > 0),
            audience TEXT NOT NULL,
            goal TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attendees (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            registered_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_attendees_event ON attendees(event_id);
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            attendee_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_reminders_event ON reminders(event_id);
        """
    )
    attendee_columns = {row["name"] for row in conn.execute("PRAGMA table_info(attendees)")}
    if "checked_in_at" not in attendee_columns:
        conn.execute("ALTER TABLE attendees ADD COLUMN checked_in_at TEXT")
    if conn.execute("SELECT 1 FROM events WHERE id = ?", (EVENT_ID,)).fetchone() is None:
        legacy = read_legacy_store()
        event = dict(DEFAULT_EVENT)
        event.update(legacy.get("event") or {})
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            """INSERT INTO events
            (id, theme, date, time, venue, capacity, audience, goal, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (EVENT_ID, event["theme"], event["date"], event["time"], event["venue"], max(1, int(event["capacity"])), event["audience"], event["goal"], now, now),
        )
        for item in legacy.get("attendees") or []:
            name, phone = str(item.get("name", "")).strip(), str(item.get("phone", "")).strip()
            registered_at = str(item.get("at") or item.get("registered_at") or now)[:40]
            if name and re.fullmatch(r"1[3-9]\d{9}", phone):
                conn.execute("INSERT OR IGNORE INTO attendees (id, event_id, name, phone, registered_at) VALUES (?, ?, ?, ?, ?)", (str(item.get("id") or uuid.uuid4()), EVENT_ID, name, phone, registered_at))
        for item in legacy.get("reminders") or []:
            conn.execute("INSERT INTO reminders (event_id, kind, attendee_count, created_at) VALUES (?, ?, ?, ?)", (EVENT_ID, str(item.get("kind") or "1d"), int(item.get("count") or 0), str(item.get("at") or now)))
    conn.commit()
    conn.close()


def event_dict(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in ("id", "theme", "date", "time", "venue", "capacity", "audience", "goal")}


def attendee_dict(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "name": row["name"], "phone": row["phone"], "at": row["registered_at"], "event_id": row["event_id"], "checked_in": bool(row["checked_in_at"]), "checked_in_at": row["checked_in_at"]}


def event_payload(conn: sqlite3.Connection) -> dict:
    event = conn.execute("SELECT * FROM events WHERE id = ?", (EVENT_ID,)).fetchone()
    attendees = conn.execute("SELECT * FROM attendees WHERE event_id = ? ORDER BY registered_at, rowid", (EVENT_ID,)).fetchall()
    return {"event": event_dict(event), "attendees": [attendee_dict(row) for row in attendees]}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 200_000:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        path = urlparse(self.path).path
        conn = connection()
        try:
            if path == "/api/health":
                event = conn.execute("SELECT id FROM events WHERE id = ?", (EVENT_ID,)).fetchone()
                count = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
                self.send_json({"ok": bool(event), "database": "sqlite", "file": DB_FILE.name, "event_id": EVENT_ID, "attendees": count})
                return
            if path == "/api/event":
                self.send_json(event_payload(conn))
                return
            if path == "/api/summary":
                event = conn.execute("SELECT capacity FROM events WHERE id = ?", (EVENT_ID,)).fetchone()
                count = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
                capacity = int(event["capacity"])
                self.send_json({"count": count, "capacity": capacity, "rate": round(count / max(capacity, 1) * 100)})
                return
            if path == "/api/checkin/summary":
                total = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
                checked = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ? AND checked_in_at IS NOT NULL", (EVENT_ID,)).fetchone()["count"]
                self.send_json({"registered": total, "checked_in": checked, "rate": round(checked / max(total, 1) * 100)})
                return
            if path == "/api/checkin/qr":
                checkin_url = f"http://{lan_ip()}:8765/checkin.html?event={EVENT_ID}"
                qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
                qr.add_data(checkin_url)
                qr.make(fit=True)
                image = qr.make_image(image_factory=SvgPathImage)
                buffer = io.BytesIO()
                image.save(buffer)
                body = buffer.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/export":
                output = io.StringIO()
                writer = csv.writer(output)
                writer.writerow(["姓名", "联系电话", "报名时间", "用途"])
                for row in conn.execute("SELECT name, phone, registered_at FROM attendees WHERE event_id = ? ORDER BY registered_at, rowid", (EVENT_ID,)):
                    writer.writerow([row["name"], row["phone"], row["registered_at"], "本场活动"])
                body = ("\ufeff" + output.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="jiang-an-event-attendees.csv"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()
        finally:
            conn.close()

    def do_PUT(self):
        if urlparse(self.path).path != "/api/event":
            self.send_json({"error": "not found"}, 404)
            return
        try:
            incoming = self.read_json()
            conn = connection()
            current = event_dict(conn.execute("SELECT * FROM events WHERE id = ?", (EVENT_ID,)).fetchone())
            for key in ("theme", "date", "time", "venue", "capacity", "audience", "goal"):
                if key in incoming:
                    current[key] = incoming[key]
            current["capacity"] = max(1, int(current["capacity"]))
            now = datetime.now().isoformat(timespec="seconds")
            conn.execute("""UPDATE events SET theme=?, date=?, time=?, venue=?, capacity=?, audience=?, goal=?, updated_at=? WHERE id=?""", (str(current["theme"]).strip(), str(current["date"]).strip(), str(current["time"]).strip(), str(current["venue"]).strip(), current["capacity"], str(current["audience"]).strip(), str(current["goal"]).strip(), now, EVENT_ID))
            conn.commit()
            self.send_json(event_payload(conn))
            conn.close()
        except (ValueError, TypeError, json.JSONDecodeError, sqlite3.Error) as exc:
            self.send_json({"error": str(exc)}, 400)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            incoming = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        if path == "/api/registrations":
            name, phone = str(incoming.get("name", "")).strip(), str(incoming.get("phone", "")).strip()
            if not name or not re.fullmatch(r"1[3-9]\d{9}", phone):
                self.send_json({"error": "请填写有效姓名和11位手机号"}, 400)
                return
            conn = connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = conn.execute("SELECT capacity FROM events WHERE id = ?", (EVENT_ID,)).fetchone()
                count = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
                if count >= int(event["capacity"]):
                    conn.rollback()
                    self.send_json({"error": "当前活动名额已满"}, 409)
                    return
                now = datetime.now().strftime("%Y-%m-%d %H:%M")
                attendee = {"id": str(uuid.uuid4()), "name": name, "phone": phone, "at": now, "event_id": EVENT_ID}
                conn.execute("INSERT INTO attendees (id, event_id, name, phone, registered_at) VALUES (?, ?, ?, ?, ?)", (attendee["id"], EVENT_ID, name, phone, now))
                conn.execute("INSERT INTO reminders (event_id, kind, attendee_count, created_at) VALUES (?, ?, ?, ?)", (EVENT_ID, "confirmation", 1, now))
                conn.commit()
                self.send_json({"attendee": attendee, **event_payload(conn)}, 201)
            except sqlite3.Error as exc:
                conn.rollback()
                self.send_json({"error": str(exc)}, 400)
            finally:
                conn.close()
            return
        if path == "/api/reminders":
            kind = str(incoming.get("kind") or "1d")
            if kind not in {"confirmation", "1d", "2h"}:
                self.send_json({"error": "提醒类型不支持"}, 400)
                return
            conn = connection()
            count = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            cursor = conn.execute("INSERT INTO reminders (event_id, kind, attendee_count, created_at) VALUES (?, ?, ?, ?)", (EVENT_ID, kind, count, now))
            conn.commit()
            self.send_json({"id": cursor.lastrowid, "kind": kind, "at": now, "count": count, "event_id": EVENT_ID})
            conn.close()
            return
        if path == "/api/checkin":
            phone = str(incoming.get("phone", "")).strip()
            if not re.fullmatch(r"1[3-9]\d{9}", phone):
                self.send_json({"error": "请输入报名时使用的11位手机号"}, 400)
                return
            conn = connection()
            row = conn.execute("SELECT * FROM attendees WHERE event_id = ? AND phone = ? ORDER BY registered_at LIMIT 1", (EVENT_ID, phone)).fetchone()
            if row is None:
                conn.close()
                self.send_json({"error": "没有找到当前活动的报名记录"}, 404)
                return
            checked_at = datetime.now().strftime("%Y-%m-%d %H:%M")
            conn.execute("UPDATE attendees SET checked_in_at = ? WHERE id = ?", (checked_at, row["id"]))
            conn.commit()
            updated = conn.execute("SELECT * FROM attendees WHERE id = ?", (row["id"],)).fetchone()
            conn.close()
            self.send_json({"attendee": attendee_dict(updated), "message": "签到成功"})
            return
        self.send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        if urlparse(self.path).path != "/api/registrations":
            self.send_json({"error": "not found"}, 404)
            return
        conn = connection()
        deleted = conn.execute("SELECT COUNT(*) AS count FROM attendees WHERE event_id = ?", (EVENT_ID,)).fetchone()["count"]
        conn.execute("DELETE FROM attendees WHERE event_id = ?", (EVENT_ID,))
        conn.execute("DELETE FROM reminders WHERE event_id = ?", (EVENT_ID,))
        conn.commit()
        conn.close()
        self.send_json({"deleted": deleted})


if __name__ == "__main__":
    init_database()
    port = 8765
    print(f"墨以文化活动策划助手: http://localhost:{port}")
    print(f"局域网签到地址: http://{lan_ip()}:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

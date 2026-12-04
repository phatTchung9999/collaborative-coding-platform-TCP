"""Persistent shared-workspace storage for CodeSync."""

import sqlite3
import time
from pathlib import Path, PurePosixPath


MAX_FILES = 200
MAX_TOTAL_CONTENT_BYTES = 2 * 1024 * 1024
LOCK_SECONDS = 30
ACTIVITY_LIMIT = 200


class ValidationError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    def __init__(self, message, current_revision=None):
        super().__init__(message)
        self.current_revision = current_revision


class LockedError(RuntimeError):
    def __init__(self, lock):
        super().__init__(f"File is being edited by {lock['member_name']}")
        self.lock = lock


def validate_path(path):
    if not isinstance(path, str) or not path or len(path) > 240 or "\\" in path:
        raise ValidationError("Invalid path")
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValidationError("Invalid path")
    return candidate.as_posix()


class WorkspaceStore:
    def __init__(self, database_path):
        self.database_path = str(Path(database_path))
        self._initialize()

    def close(self):
        """Connections are short-lived; retained for a simple lifecycle API."""

    def _connect(self):
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self):
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS entries (
                    room TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                    path TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('file', 'folder')),
                    content TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(room, path)
                );
                CREATE TABLE IF NOT EXISTS locks (
                    room TEXT NOT NULL,
                    path TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY(room, path),
                    FOREIGN KEY(room, path) REFERENCES entries(room, path) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                    member_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    path TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS activity_room_id ON activity(room, id DESC);
                """
            )

    def _ensure_room(self, connection, room, name=None):
        if not isinstance(room, str) or not room.strip() or len(room) > 40:
            raise ValidationError("Invalid room")
        room = room.strip().upper()
        if name is not None and not isinstance(name, str):
            raise ValidationError("Invalid room name")
        display_name = (name or room).strip()
        if not display_name or len(display_name) > 80:
            raise ValidationError("Invalid room name")
        connection.execute(
            "INSERT OR IGNORE INTO rooms(code, name, created_at) VALUES (?, ?, ?)",
            (room, display_name, time.time()),
        )
        if name:
            connection.execute("UPDATE rooms SET name = ? WHERE code = ?", (display_name, room))
        return room

    def create_room(self, room, name, member_name):
        with self._connect() as connection:
            room = self._ensure_room(connection, room, name)
            self._record_activity(connection, room, member_name, "created room")
        return self.project(room)

    def _record_activity(self, connection, room, member_name, action, path=None, now=None):
        timestamp = time.time() if now is None else now
        connection.execute(
            "INSERT INTO activity(room, member_name, action, path, created_at) VALUES (?, ?, ?, ?, ?)",
            (room, member_name or "Unknown", action, path, timestamp),
        )
        connection.execute(
            """
            DELETE FROM activity
            WHERE room = ? AND id NOT IN (
                SELECT id FROM activity WHERE room = ? ORDER BY id DESC LIMIT ?
            )
            """,
            (room, room, ACTIVITY_LIMIT),
        )

    @staticmethod
    def _parent_paths(path):
        parts = path.split("/")[:-1]
        return ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]

    def project(self, room, now=None):
        room = room.strip().upper()
        now = time.time() if now is None else now
        with self._connect() as connection:
            connection.execute("DELETE FROM locks WHERE room = ? AND expires_at <= ?", (room, now))
            room_row = connection.execute("SELECT name FROM rooms WHERE code = ?", (room,)).fetchone()
            rows = connection.execute(
                "SELECT path, kind, revision FROM entries WHERE room = ? ORDER BY path", (room,)
            ).fetchall()
            locks = connection.execute(
                "SELECT path, member_id, member_name, expires_at FROM locks WHERE room = ? ORDER BY path", (room,)
            ).fetchall()
        return {
            "room": room,
            "name": room_row["name"] if room_row else room,
            "entries": [dict(row) for row in rows],
            "locks": [dict(row) for row in locks],
        }

    def delete_room(self, room):
        if not isinstance(room, str) or not room.strip():
            raise ValidationError("Invalid room")
        with self._connect() as connection:
            deleted = connection.execute("DELETE FROM rooms WHERE code = ?", (room.strip().upper(),)).rowcount
        return bool(deleted)

    def import_entries(self, room, room_name, member_name, entries):
        if not isinstance(entries, list) or not entries or len(entries) > MAX_FILES:
            raise ValidationError("Too many files")
        prepared = []
        paths = set()
        total_bytes = 0
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
                raise ValidationError("Invalid file")
            path = validate_path(entry.get("path"))
            if path in paths:
                raise ValidationError("Duplicate path")
            paths.add(path)
            total_bytes += len(entry["content"].encode("utf-8"))
            prepared.append((path, entry["content"]))
        if any(parent in paths for path in paths for parent in self._parent_paths(path)):
            raise ValidationError("A file cannot contain another file")
        if total_bytes > MAX_TOTAL_CONTENT_BYTES:
            raise ValidationError("Project is too large")

        now = time.time()
        with self._connect() as connection:
            room = self._ensure_room(connection, room, room_name)
            current_max = connection.execute(
                "SELECT MAX(revision) AS revision FROM entries WHERE room = ? AND kind = 'file'", (room,)
            ).fetchone()["revision"]
            import_revision = 0 if current_max is None else current_max + 1
            connection.execute("DELETE FROM entries WHERE room = ?", (room,))
            folders = sorted({folder for path, _ in prepared for folder in self._parent_paths(path)})
            connection.executemany(
                "INSERT INTO entries(room, path, kind, content, revision, updated_at) VALUES (?, ?, 'folder', '', 0, ?)",
                [(room, folder, now) for folder in folders],
            )
            connection.executemany(
                "INSERT INTO entries(room, path, kind, content, revision, updated_at) VALUES (?, ?, 'file', ?, ?, ?)",
                [(room, path, content, import_revision, now) for path, content in prepared],
            )
            self._record_activity(connection, room, member_name, "imported", f"{len(prepared)} files", now)
        return self.project(room)

    def create_entry(self, room, path, kind, member_name):
        path = validate_path(path)
        if kind not in ("file", "folder"):
            raise ValidationError("Invalid entry kind")
        now = time.time()
        with self._connect() as connection:
            room = self._ensure_room(connection, room)
            current_max = connection.execute(
                "SELECT MAX(revision) AS revision FROM entries WHERE room = ? AND kind = 'file'", (room,)
            ).fetchone()["revision"]
            initial_revision = 0 if current_max is None else current_max + 1
            for folder in self._parent_paths(path):
                existing = connection.execute(
                    "SELECT kind FROM entries WHERE room = ? AND path = ?", (room, folder)
                ).fetchone()
                if existing and existing["kind"] == "file":
                    raise ConflictError("A file cannot contain another entry")
                connection.execute(
                    "INSERT OR IGNORE INTO entries(room, path, kind, content, revision, updated_at) VALUES (?, ?, 'folder', '', 0, ?)",
                    (room, folder, now),
                )
            try:
                connection.execute(
                    "INSERT INTO entries(room, path, kind, content, revision, updated_at) VALUES (?, ?, ?, '', ?, ?)",
                    (room, path, kind, initial_revision if kind == "file" else 0, now),
                )
            except sqlite3.IntegrityError as error:
                raise ConflictError("Path already exists") from error
            self._record_activity(connection, room, member_name, f"created {kind}", path, now)
        return {"path": path, "kind": kind, "revision": initial_revision if kind == "file" else 0}

    def delete_file(self, room, path, member_name):
        path = validate_path(path)
        room = room.strip().upper()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            deleted = connection.execute(
                "DELETE FROM entries WHERE room = ? AND path = ? AND kind = 'file'",
                (room, path),
            ).rowcount
            if not deleted:
                raise NotFoundError("File not found")
            self._record_activity(connection, room, member_name, "deleted file", path)
        return {"deleted": path}

    def delete_folder(self, room, path, member_name):
        path = validate_path(path)
        room = room.strip().upper()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            folder = connection.execute(
                "SELECT kind FROM entries WHERE room = ? AND path = ?", (room, path)
            ).fetchone()
            if not folder or folder["kind"] != "folder":
                raise NotFoundError("Folder not found")
            # Compare a literal prefix so names containing SQL wildcards are safe.
            prefix = path + "/"
            connection.execute(
                "DELETE FROM entries WHERE room = ? AND (path = ? OR substr(path, 1, ?) = ?)",
                (room, path, len(prefix), prefix),
            )
            self._record_activity(connection, room, member_name, "deleted folder", path)
        return {"deleted": path}

    def get_file(self, room, path, now=None):
        path = validate_path(path)
        now = time.time() if now is None else now
        room = room.strip().upper()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT content, revision FROM entries WHERE room = ? AND path = ? AND kind = 'file'",
                (room, path),
            ).fetchone()
            if not row:
                raise NotFoundError("File not found")
            connection.execute("DELETE FROM locks WHERE room = ? AND path = ? AND expires_at <= ?", (room, path, now))
            lock = connection.execute(
                "SELECT member_id, member_name, expires_at FROM locks WHERE room = ? AND path = ?",
                (room, path),
            ).fetchone()
        return {"path": path, "content": row["content"], "revision": row["revision"], "lock": dict(lock) if lock else None}

    def save_file(self, room, path, content, revision, member_id, member_name, force=False, now=None):
        path = validate_path(path)
        if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_TOTAL_CONTENT_BYTES:
            raise ValidationError("Invalid content")
        if not isinstance(revision, int) or revision < 0:
            raise ValidationError("Invalid revision")
        if not isinstance(force, bool):
            raise ValidationError("Invalid force flag")
        now = time.time() if now is None else now
        room = room.strip().upper()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM entries WHERE room = ? AND path = ? AND kind = 'file'", (room, path)
            ).fetchone()
            if not row:
                raise NotFoundError("File not found")
            lock = connection.execute(
                "SELECT member_id, member_name, expires_at FROM locks WHERE room = ? AND path = ? AND expires_at > ?",
                (room, path, now),
            ).fetchone()
            if lock and lock["member_id"] != member_id:
                raise LockedError(dict(lock))
            if row["revision"] != revision and not force:
                raise ConflictError("Revision conflict", row["revision"])
            next_revision = row["revision"] + 1
            connection.execute(
                "UPDATE entries SET content = ?, revision = ?, updated_at = ? WHERE room = ? AND path = ?",
                (content, next_revision, now, room, path),
            )
            latest_edit = connection.execute(
                "SELECT id, member_name, action, path, created_at FROM activity WHERE room = ? ORDER BY id DESC LIMIT 1",
                (room,),
            ).fetchone()
            if (latest_edit and latest_edit["member_name"] == member_name and latest_edit["action"] == "edited"
                    and latest_edit["path"] == path and now - latest_edit["created_at"] < 30):
                connection.execute("UPDATE activity SET created_at = ? WHERE id = ?", (now, latest_edit["id"]))
            else:
                self._record_activity(connection, room, member_name, "edited", path, now)
        return {"path": path, "revision": next_revision}

    def update_lock(self, room, path, action, member_id, member_name, now=None):
        path = validate_path(path)
        if action not in ("acquire", "refresh", "release", "takeover"):
            raise ValidationError("Invalid lock action")
        if not isinstance(member_id, str) or not member_id or len(member_id) > 100:
            raise ValidationError("Invalid member")
        now = time.time() if now is None else now
        room = room.strip().upper()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            entry = connection.execute(
                "SELECT 1 FROM entries WHERE room = ? AND path = ? AND kind = 'file'", (room, path)
            ).fetchone()
            if not entry:
                raise NotFoundError("File not found")
            connection.execute("DELETE FROM locks WHERE room = ? AND path = ? AND expires_at <= ?", (room, path, now))
            current = connection.execute(
                "SELECT member_id, member_name, expires_at FROM locks WHERE room = ? AND path = ?", (room, path)
            ).fetchone()
            if action == "release":
                if current and current["member_id"] == member_id:
                    connection.execute("DELETE FROM locks WHERE room = ? AND path = ?", (room, path))
                return None
            if action == "refresh" and (not current or current["member_id"] != member_id):
                raise LockedError(dict(current) if current else {"member_id": "", "member_name": "another member", "expires_at": now})
            if action == "acquire" and current and current["member_id"] != member_id:
                raise LockedError(dict(current))
            expires_at = now + LOCK_SECONDS
            connection.execute(
                "INSERT OR REPLACE INTO locks(room, path, member_id, member_name, expires_at) VALUES (?, ?, ?, ?, ?)",
                (room, path, member_id, member_name, expires_at),
            )
            if action == "takeover" and current and current["member_id"] != member_id:
                self._record_activity(connection, room, member_name, "took over", path, now)
        return {"member_id": member_id, "member_name": member_name, "expires_at": expires_at}

    def activity(self, room, before=None, limit=20):
        room = room.strip().upper()
        try:
            limit = max(1, min(int(limit), ACTIVITY_LIMIT))
            before = int(before) if before is not None else None
        except (TypeError, ValueError) as error:
            raise ValidationError("Invalid activity cursor") from error
        query = "SELECT id, member_name, action, path, created_at FROM activity WHERE room = ?"
        parameters = [room]
        if before is not None:
            query += " AND id < ?"
            parameters.append(before)
        query += " ORDER BY id DESC LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(query, parameters).fetchall()]

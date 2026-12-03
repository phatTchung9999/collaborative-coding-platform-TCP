import json
import socket
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlencode

import project_server
from workspace_store import WorkspaceStore


class ProjectServerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "workspace.db"
        self.previous_store = project_server.workspace_store
        project_server.workspace_store = WorkspaceStore(self.database)

    def tearDown(self):
        project_server.workspace_store.close()
        project_server.workspace_store = self.previous_store
        self.temp_dir.cleanup()

    def request(self, method, target, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        request = (
            f"{method} {target} HTTP/1.1\r\n"
            "Host: localhost\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Content-Type: application/json\r\n"
            "\r\n"
        ).encode("ascii") + body
        client, server = socket.socketpair()
        worker = threading.Thread(
            target=project_server.handle_client,
            args=(server, ("127.0.0.1", 12345)),
        )
        try:
            worker.start()
            client.sendall(request)
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                # A fast handler may close its end after reading the complete
                # Content-Length before the test half-closes the socket.
                pass
            response = b""
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response += chunk
        finally:
            client.close()
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), "server worker did not finish")
        head, _, response_body = response.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        content_type = next(
            line.split(b":", 1)[1].strip().decode("ascii")
            for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-type:")
        )
        data = json.loads(response_body) if content_type.startswith("application/json") else response_body.decode("utf-8")
        return status, data

    def test_import_and_project_tree_survive_store_reopen(self):
        status, project = self.request(
            "POST",
            "/project/import?room=ROOM1",
            {
                "room_name": "Python Lab",
                "member_name": "Khang",
                "entries": [{"path": "src/main.py", "content": "print('hi')"}],
            },
        )
        self.assertEqual(status, HTTPStatus.CREATED)
        self.assertEqual([entry["path"] for entry in project["entries"]], ["src", "src/main.py"])

        project_server.workspace_store.close()
        project_server.workspace_store = WorkspaceStore(self.database)
        status, project = self.request("GET", "/project?room=ROOM1")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(project["name"], "Python Lab")

    def test_create_fetch_save_and_stale_revision_conflict(self):
        status, room = self.request(
            "POST", "/project?room=ROOM1", {"room_name": "Python Lab", "member_name": "Khang"}
        )
        self.assertEqual((status, room["name"]), (HTTPStatus.CREATED, "Python Lab"))
        status, created = self.request(
            "POST", "/entries?room=ROOM1", {"path": "main.py", "kind": "file", "member_name": "Khang"}
        )
        self.assertEqual(status, HTTPStatus.CREATED)
        self.assertEqual(created["revision"], 0)
        status, project = self.request("GET", "/project?room=ROOM1")
        self.assertEqual((status, project["name"]), (HTTPStatus.OK, "Python Lab"))

        status, saved = self.request(
            "POST",
            "/file?room=ROOM1&path=main.py",
            {"content": "print(1)", "revision": 0, "member_id": "one", "member_name": "Khang"},
        )
        self.assertEqual((status, saved["revision"]), (HTTPStatus.OK, 1))
        status, conflict = self.request(
            "POST",
            "/file?room=ROOM1&path=main.py",
            {"content": "print(2)", "revision": 0, "member_id": "one", "member_name": "Khang"},
        )
        self.assertEqual(status, HTTPStatus.CONFLICT)
        self.assertEqual(conflict["current_revision"], 1)

        status, fetched = self.request("GET", "/file?room=ROOM1&path=main.py")
        self.assertEqual((status, fetched["content"], fetched["revision"]), (HTTPStatus.OK, "print(1)", 1))

    def test_lock_conflict_and_takeover(self):
        self.request("POST", "/entries?room=ROOM1", {"path": "main.py", "kind": "file", "member_name": "Khang"})
        status, lock = self.request(
            "POST", "/lock?room=ROOM1&path=main.py", {"action": "acquire", "member_id": "one", "member_name": "Khang"}
        )
        self.assertEqual((status, lock["member_id"]), (HTTPStatus.OK, "one"))
        status, locked = self.request(
            "POST", "/lock?room=ROOM1&path=main.py", {"action": "acquire", "member_id": "two", "member_name": "Phat"}
        )
        self.assertEqual(status, HTTPStatus.CONFLICT)
        self.assertEqual(locked["lock"]["member_name"], "Khang")
        status, lock = self.request(
            "POST", "/lock?room=ROOM1&path=main.py", {"action": "takeover", "member_id": "two", "member_name": "Phat"}
        )
        self.assertEqual((status, lock["member_id"]), (HTTPStatus.OK, "two"))

    def test_activity_is_paginated_and_isolated_by_room(self):
        for index in range(25):
            self.request(
                "POST",
                "/entries?room=ROOM1",
                {"path": f"file-{index}.txt", "kind": "file", "member_name": "Khang"},
            )
        self.request("POST", "/entries?room=ROOM2", {"path": "other.txt", "kind": "file", "member_name": "Phat"})

        status, first = self.request("GET", "/activity?room=ROOM1&limit=20")
        self.assertEqual((status, len(first)), (HTTPStatus.OK, 20))
        status, second = self.request("GET", f"/activity?room=ROOM1&limit=20&before={first[-1]['id']}")
        self.assertEqual((status, len(second)), (HTTPStatus.OK, 5))
        self.assertTrue(all(row["member_name"] == "Khang" for row in first + second))

    def test_invalid_paths_malformed_json_and_oversized_import_return_stable_errors(self):
        status, error = self.request(
            "POST", "/entries?room=ROOM1", {"path": "../secret.txt", "kind": "file", "member_name": "Khang"}
        )
        self.assertEqual((status, error["error"]), (HTTPStatus.BAD_REQUEST, "Invalid path"))

        client, server = socket.socketpair()
        try:
            client.sendall(
                b"POST /entries?room=ROOM1 HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1\r\n\r\n{"
            )
            client.shutdown(socket.SHUT_WR)
            project_server.handle_client(server, ("127.0.0.1", 12345))
            response = client.recv(4096)
        finally:
            client.close()
        self.assertIn(b" 400 ", response.split(b"\r\n", 1)[0])

        entries = [{"path": f"file-{index}.txt", "content": "x"} for index in range(201)]
        status, error = self.request(
            "POST",
            "/project/import?room=ROOM1",
            {"room_name": "Big", "member_name": "Khang", "entries": entries},
        )
        self.assertEqual(status, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)

        status, error = self.request("GET", "/activity?room=ROOM1&before=not-a-number")
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

        self.request("POST", "/entries?room=ROOM1", {"path": "force.py", "kind": "file", "member_name": "Khang"})
        status, error = self.request("POST", "/file?room=ROOM1&path=force.py", {
            "content": "x", "revision": 99, "member_id": "one", "member_name": "Khang", "force": "false"
        })
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    def test_legacy_code_route_still_works(self):
        status, body = self.request("POST", "/code?room=legacy", {"code": "print('legacy')"})
        self.assertEqual((status, body), (HTTPStatus.OK, "Saved"))
        status, snapshot = self.request("GET", "/code?room=legacy")
        self.assertEqual((status, snapshot["code"], snapshot["revision"]), (HTTPStatus.OK, "print('legacy')", 1))

    def test_delete_project_removes_room_and_entries(self):
        self.request("POST", "/project?room=ROOM1", {"room_name": "Lab", "member_name": "Khang"})
        self.request("POST", "/entries?room=ROOM1", {"path": "main.py", "kind": "file", "member_name": "Khang"})
        status, result = self.request("DELETE", "/project?room=ROOM1")
        self.assertEqual((status, result["deleted"]), (HTTPStatus.OK, True))
        status, project = self.request("GET", "/project?room=ROOM1")
        self.assertEqual((status, project["entries"]), (HTTPStatus.OK, []))


if __name__ == "__main__":
    unittest.main()

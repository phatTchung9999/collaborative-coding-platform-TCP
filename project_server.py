"""
COMP2100 Network Programming
Multithreaded TCP Server

Why multithreading?
- The main thread keeps listening for new clients.
- Each client gets its own worker thread.
- One slow client does not block all other clients.
"""

import argparse
import json
import socket
import threading
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HOST = "0.0.0.0"       # Listen on all available network interfaces
PORT = 9999     # All clients must use the same port


MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 5
EDITOR_PATH = Path(__file__).with_name("editor.html")
PYODIDE_PATH = Path(__file__).with_name("pyodide")
PYODIDE_ASSETS = {
    "pyodide.js": "text/javascript; charset=utf-8",
    "pyodide.mjs": "text/javascript; charset=utf-8",
    "pyodide.asm.mjs": "text/javascript; charset=utf-8",
    "pyodide.asm.wasm": "application/wasm",
    "python_stdlib.zip": "application/zip",
    "pyodide-lock.json": "application/json",
}
ROOM_STATE_PATH = Path(__file__).with_name("closed_rooms.json")
closed_rooms = set(json.loads(ROOM_STATE_PATH.read_text())) if ROOM_STATE_PATH.exists() else set()
document_lock = threading.RLock()
documents = {}
members = {}
members_lock = threading.Lock()


def read_request(connection):
    """Read one HTTP request and return (method, target, body)."""
    with connection.makefile("rb") as stream:
        line = stream.readline(MAX_HEADER_BYTES + 1)
        if not line:
            return None
        remaining = MAX_HEADER_BYTES - len(line)
        if remaining < 0 or not line.endswith(b"\r\n"):
            raise ValueError("Invalid request line")
        method, target, version = line.decode("ascii").split()
        if not method or not target or version not in ("HTTP/1.0", "HTTP/1.1"):
            raise ValueError("Invalid request line")

        headers = {}
        for _ in range(100):
            line = stream.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0 or not line.endswith(b"\r\n"):
                raise ValueError("Invalid or oversized headers")
            if line == b"\r\n":
                break
            name, separator, value = line[:-2].decode("iso-8859-1").partition(":")
            if not separator or not name or any(char.isspace() for char in name):
                raise ValueError("Invalid header")
            name = name.lower()
            if name in ("content-length", "host") and name in headers:
                raise ValueError("Duplicate header")
            headers[name] = value.strip()
        else:
            raise ValueError("Too many headers")

        if version == "HTTP/1.1" and not headers.get("host"):
            raise ValueError("Missing Host header")
        if "transfer-encoding" in headers:
            raise ValueError("Transfer-Encoding is unsupported")

        length = headers.get("content-length", "0")
        if not length.isascii() or not length.isdecimal():
            raise ValueError("Invalid Content-Length")
        # Compare lengths before converting an arbitrarily large decimal string.
        length = length.lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY_BYTES)):
            raise OverflowError("Request body is too large")
        length = int(length)
        if length > MAX_BODY_BYTES:
            raise OverflowError("Request body is too large")
        body = stream.read(length)
        if len(body) != length:
            raise ValueError("Incomplete request body")

    return method, target, body


def respond(connection, status, body, content_type="text/plain; charset=utf-8"):
    """Send an HTTP response with a byte-accurate Content-Length."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = (
        f"HTTP/1.1 {status.value} {status.phrase}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n"
        "\r\n"
    )
    connection.sendall(headers.encode("ascii") + body)


def handle_client(connection, address):
    """Handle one HTTP request in this client's worker thread."""
    with connection:
        connection.settimeout(REQUEST_TIMEOUT_SECONDS)
        try:
            try:
                request = read_request(connection)
            except ValueError:
                respond(connection, HTTPStatus.BAD_REQUEST, "Invalid HTTP request")
                return
            except OverflowError:
                respond(connection, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large")
                return
            except TimeoutError:
                respond(connection, HTTPStatus.REQUEST_TIMEOUT, "Request timed out")
                return

            if request is None:
                return

            method, target, body = request
            url = urlsplit(target)
            target = url.path
            room = parse_qs(url.query).get("room", ["default"])[0].strip() or "default"
            if method == "GET" and target in ("/", "/platform"):
                respond(connection, HTTPStatus.OK, EDITOR_PATH.read_bytes(), "text/html; charset=utf-8")
            elif method == "GET" and target.startswith("/pyodide/"):
                asset = target[len("/pyodide/"):]
                if asset in PYODIDE_ASSETS and (PYODIDE_PATH / asset).is_file():
                    respond(connection, HTTPStatus.OK, (PYODIDE_PATH / asset).read_bytes(), PYODIDE_ASSETS[asset])
                else:
                    respond(connection, HTTPStatus.NOT_FOUND, "Not found")
            elif target in ("/code", "/members", "/room", "/room/close"):
                # Serialize closure with edits and presence so closed rooms stay closed.
                with document_lock:
                    if room in closed_rooms:
                        respond(connection, HTTPStatus.GONE, "Room is permanently closed")
                    elif method == "POST" and target == "/room/close":
                        close_room(connection, room)
                    elif method == "POST" and target == "/room":
                        set_room_name(connection, body, room)
                    elif method == "GET" and target == "/code":
                        snapshot = documents.get(room, {"code": "", "revision": 0, "roomName": room})
                        respond(connection, HTTPStatus.OK, json.dumps(snapshot), "application/json")
                    elif method == "POST" and target == "/members":
                        update_members(connection, body, room)
                    elif method == "POST" and target == "/code":
                        save_document(connection, body, room)
                    else:
                        respond(connection, HTTPStatus.NOT_FOUND, "Not found")
            else:
                respond(connection, HTTPStatus.NOT_FOUND, "Not found")
        except OSError as error:
            print(f"Connection with {address}: {error}")


def close_room(connection, room):
    """Persist closure before clearing this room's in-memory state."""
    updated = closed_rooms | {room}
    temporary = ROOM_STATE_PATH.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(sorted(updated)))
        temporary.replace(ROOM_STATE_PATH)
    except OSError:
        respond(connection, HTTPStatus.INTERNAL_SERVER_ERROR, "Could not close room. Try again.")
        return
    closed_rooms.add(room)
    documents.pop(room, None)
    with members_lock:
        for key in list(members):
            if key[0] == room:
                del members[key]
    respond(connection, HTTPStatus.OK, "Room closed")


def set_room_name(connection, body, room):
    try:
        payload = json.loads(body)
        name = payload.get("roomName") if isinstance(payload, dict) else None
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
            raise ValueError("Invalid room name")
    except ValueError:
        respond(connection, HTTPStatus.BAD_REQUEST, "Invalid room name")
        return
    document = documents.setdefault(room, {"code": "", "revision": 0})
    document.setdefault("roomName", name.strip())
    respond(connection, HTTPStatus.OK, json.dumps(document), "application/json")


def update_members(connection, body, room="default"):
    """Refresh a browser's presence and return members seen recently."""
    try:
        member = json.loads(body)
        if not isinstance(member, dict):
            raise ValueError("Expected member information")
        member_id, name = member.get("id"), member.get("name")
        if not isinstance(member_id, str) or not 1 <= len(member_id) <= 100:
            raise ValueError("Invalid member ID")
        if not isinstance(name, str) or len(name) > 40:
            raise ValueError("Invalid member name")
        cursor = member.get("cursor")
        if cursor is not None and (type(cursor) is not int or not 0 <= cursor <= MAX_BODY_BYTES):
            raise ValueError("Invalid cursor")
        typing = member.get("typing", False)
        if type(typing) is not bool:
            raise ValueError("Invalid typing state")
    except ValueError:
        respond(connection, HTTPStatus.BAD_REQUEST, "Invalid member information")
        return

    now = time.monotonic()
    with members_lock:
        members[(room, member_id)] = {"name": name.strip(), "seen": now, "cursor": cursor, "typing": typing}
        expired = [key for key, value in members.items() if now - value["seen"] > 10]
        for key in expired:
            del members[key]
        snapshot = [
            {"id": key[1], "name": value["name"], "cursor": value["cursor"], "typing": value["typing"]}
            for key, value in members.items() if key[0] == room and value["name"]
        ]
    respond(connection, HTTPStatus.OK, json.dumps(snapshot), "application/json")


def save_document(connection, body, room="default"):
    try:
        update = json.loads(body)
        if not isinstance(update, dict) or not isinstance(update.get("code"), str):
            raise ValueError("Expected a code string")
    except ValueError:
        respond(connection, HTTPStatus.BAD_REQUEST, "Expected JSON with a code string")
        return

    with document_lock:
        document = documents.setdefault(room, {"code": "", "revision": 0})
        document["code"] = update["code"]
        document["revision"] += 1
    respond(connection, HTTPStatus.OK, "Saved")


def start_server(port=PORT):
    """Create the TCP server and accept many clients."""

    # AF_INET = IPv4
    # SOCK_STREAM = TCP
    server_socket = socket.socket(
        socket.AF_INET,
        socket.SOCK_STREAM
    )

    # Lets us restart the server without waiting for the port.
    server_socket.setsockopt(
        socket.SOL_SOCKET,
        socket.SO_REUSEADDR,
        1
    )

    server_socket.bind((HOST, port))

    # Start listening for connection requests.
    server_socket.listen()

    print("==========================================")
    print("MULTITHREADED TCP SERVER")
    print("==========================================")
    print(f"Local editor: http://localhost:{port}/")
    print(f"Other devices: http://<this computer's IPv4 address>:{port}/")
    print("Waiting for clients...")
    print("Each client gets its own thread.")
    print("==========================================")

    try:
        while True:
            # MAIN THREAD waits for a NEW client.
            connection, address = server_socket.accept()

            print(
                f"\nMAIN THREAD: new client "
                f"{address[0]}:{address[1]}"
            )

            # Create a new thread for this client.
            client_thread = threading.Thread(
                target=handle_client,
                args=(connection, address),
                daemon=True
            )

            # Give the thread a readable name.
            client_thread.name = (
                f"ClientThread-{address[1]}"
            )

            # Start handle_client() in parallel.
            client_thread.start()

            print(
                "MAIN THREAD: worker started. "
                f"Active threads = {threading.active_count()}"
            )

            # IMPORTANT:
            # The main thread immediately loops back to accept()
            # so another client can connect.

    except KeyboardInterrupt:
        print("\nServer stopped.")

    finally:
        server_socket.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the shared editor server.")
    parser.add_argument("--port", type=int, default=PORT, help="TCP port (default: %(default)s)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    start_server(args.port)

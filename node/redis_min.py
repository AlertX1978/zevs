"""
A tiny Redis client (RESP over a socket) for the node supervisor.

The Nautilus image has no `redis` Python package and the supervisor needs nothing but
`SET key value EX ttl` (publishing the read-only node status), so this avoids a dependency.
"""

from __future__ import annotations

import socket


class RedisError(RuntimeError):
    """
    Raised on connection problems or error replies.
    """


def _encode(*parts: str) -> bytes:
    out = [f"*{len(parts)}\r\n".encode()]
    for part in parts:
        raw = part.encode()
        out.append(f"${len(raw)}\r\n".encode() + raw + b"\r\n")
    return b"".join(out)


def _read_line(sock: socket.socket) -> bytes:
    buf = b""
    while not buf.endswith(b"\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise RedisError("connection closed")
        buf += chunk
    return buf[:-2]


def command(
    host: str,
    port: int,
    password: str | None,
    *args: str,
    timeout: float = 3.0,
) -> bytes:
    """
    Run one command (after AUTH if a password is set) and return the first reply line.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if password:
                sock.sendall(_encode("AUTH", password))
                reply = _read_line(sock)
                if reply.startswith(b"-"):
                    raise RedisError("AUTH rejected")
            sock.sendall(_encode(*args))
            reply = _read_line(sock)
    except OSError as exc:
        raise RedisError(f"redis connection failed: {exc}") from None
    if reply.startswith(b"-"):
        raise RedisError(reply[1:].decode(errors="replace"))
    return reply


def set_with_ttl(
    host: str,
    port: int,
    password: str | None,
    key: str,
    value: str,
    ttl_secs: int,
) -> None:
    """
    `SET key value EX ttl`.
    """
    command(host, port, password, "SET", key, value, "EX", str(ttl_secs))


# ---- full replies (GET, SCAN, UNLINK) ---------------------------------------------------------
def _read_exact(sock: socket.socket, count: int) -> bytes:
    buf = b""
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise RedisError("connection closed")
        buf += chunk
    return buf


def _read_reply(sock: socket.socket, max_bulk: int | None = None) -> object:
    line = _read_line(sock)
    if not line:
        raise RedisError("empty reply")
    kind, rest = line[:1], line[1:]
    if kind == b"-":
        raise RedisError(rest.decode(errors="replace"))
    if kind in (b"+",):
        return rest.decode(errors="replace")
    if kind == b":":
        return int(rest)
    if kind == b"$":
        size = int(rest)
        if size < 0:
            return None
        if max_bulk is not None and size > max_bulk:
            raise RedisError(f"reply of {size} bytes exceeds the {max_bulk} byte limit")
        data = _read_exact(sock, size + 2)
        return data[:-2]
    if kind == b"*":
        size = int(rest)
        if size < 0:
            return None
        return [_read_reply(sock, max_bulk) for _ in range(size)]
    raise RedisError(f"unsupported reply type {kind!r}")


def call(
    host: str,
    port: int,
    password: str | None,
    *args: str,
    timeout: float = 3.0,
    max_bulk: int | None = None,
) -> object:
    """
    Run one command on a fresh connection and return the fully parsed reply (bytes, int, list,
    None).
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if password:
                sock.sendall(_encode("AUTH", password))
                if _read_reply(sock) != "OK":
                    raise RedisError("AUTH rejected")
            sock.sendall(_encode(*args))
            return _read_reply(sock, max_bulk)
    except OSError as exc:
        raise RedisError(f"redis connection failed: {exc}") from None


def get_text(
    host: str, port: int, password: str | None, key: str, max_bytes: int | None = None
) -> str | None:
    """
    `GET key` as text, or None when the key does not exist. A value larger than `max_bytes` raises
    `RedisError` before it is read into memory.
    """
    reply = call(host, port, password, "GET", key, max_bulk=max_bytes)
    if reply is None:
        return None
    if not isinstance(reply, (bytes, bytearray)):
        raise RedisError("unexpected reply to GET")
    return bytes(reply).decode(errors="replace")


def set_persistent(host: str, port: int, password: str | None, key: str, value: str) -> None:
    """
    `SET key value` (no expiry).
    """
    command(host, port, password, "SET", key, value)


def delete_prefix(
    host: str,
    port: int,
    password: str | None,
    prefix: str,
    *,
    max_keys: int = 200_000,
) -> int:
    """
    Delete every key that starts with the literal `prefix` (SCAN + UNLINK); returns the count.

    The prefix is escaped for the glob matcher, so it only ever matches itself.
    """
    escaped = prefix.replace("\\", "\\\\")
    for char in "*?[":
        escaped = escaped.replace(char, "\\" + char)
    pattern = escaped + "*"
    deleted = 0
    cursor = "0"
    while True:
        reply = call(host, port, password, "SCAN", cursor, "MATCH", pattern, "COUNT", "500")
        if not isinstance(reply, list) or len(reply) != 2:
            raise RedisError("unexpected reply to SCAN")
        cursor = bytes(reply[0]).decode()
        keys = [bytes(k).decode() for k in reply[1]]
        if keys:
            count = call(host, port, password, "UNLINK", *keys)
            deleted += int(count) if isinstance(count, int) else 0
        if cursor == "0" or deleted >= max_keys:
            return deleted

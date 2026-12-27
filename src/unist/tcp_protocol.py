"""한 PC의 에이전트와 Unity가 쓰는 길이 기반 JSON 프레임과 세션 파일."""

from __future__ import annotations

import asyncio
import json
import os
import struct
from pathlib import Path
from typing import Any


HOST = "127.0.0.1"
VERSION = 1
MAX_FRAME = 65536
RPC_TIMEOUT = 3.0


class ProtocolError(ValueError):
    pass


def session_path(port: int) -> Path:
    # 보호 대상인 Unity 프로젝트에는 연결 정보를 쓰지 않습니다.
    folder = Path(os.environ.get("UNIST_SESSION_DIR") or Path.home() / ".unist-twin")
    return folder / f"session-{port}.json"


def encode(data: dict[str, Any]) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(raw) <= MAX_FRAME:
        raise ProtocolError("TCP JSON 프레임 크기가 제한을 벗어났습니다.")
    return struct.pack("!I", len(raw)) + raw


async def receive(reader: asyncio.StreamReader) -> dict[str, Any]:
    size, = struct.unpack("!I", await reader.readexactly(4))
    if not 0 < size <= MAX_FRAME:
        raise ProtocolError("TCP JSON 프레임 길이가 잘못되었습니다.")
    raw = await reader.readexactly(size)
    try:
        obj = json.loads(raw.decode("utf-8"), parse_constant=_invalid)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("TCP 프레임에 올바른 UTF-8 JSON이 필요합니다.") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("TCP 메시지는 JSON 객체여야 합니다.")
    return obj


def _invalid(_: str) -> None:
    raise ProtocolError("유한한 숫자가 필요합니다.")


async def exchange(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, data: dict[str, Any],
                   timeout: float = RPC_TIMEOUT) -> dict[str, Any]:
    async with asyncio.timeout(timeout):
        writer.write(encode(data))
        await writer.drain()
        return await receive(reader)


async def local_command(port: int, op: str, **fields: Any) -> dict[str, Any]:
    token = json.loads(session_path(port).read_text(encoding="utf-8"))["token"]
    reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, port), RPC_TIMEOUT)
    try:
        return await exchange(reader, writer, {
            "v": VERSION, "role": "operator", "token": token, "op": op, **fields,
        })
    finally:
        writer.close()
        await writer.wait_closed()

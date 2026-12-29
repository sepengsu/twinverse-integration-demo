"""UNIST 수신기. 서명을 검증해 파일만 저장하며 장비에 명령을 보내지 않습니다."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer


REQUEST = "a2a.unist_task.request"
REPLY = "a2a.supervisor.reply"
ME = "unist_task"


async def receipt(message: str, file: Path) -> str:
    """현장 연동 지점입니다. 기본 구현은 수신과 장비 실행을 구분합니다."""
    return f"{file.name}을 저장했습니다. 장비는 실행하지 않았습니다."


class Receiver:
    def __init__(self, token: str, folder: Path, work=receipt, *, reply_topic: str = REPLY):
        if not token.strip():
            raise ValueError("UNIST_TOKEN을 설정하세요.")
        self.token, self.folder, self.work, self.reply_topic = token, folder, work, reply_topic
        self.active: dict[str, tuple[dict, asyncio.Task]] = {}

    def unpack(self, body: dict) -> tuple[str, str, bytes]:
        words, data = body["task"]["message"]["parts"]
        text, file = words["text"], data["data"]["file"]
        name, content = file["filename"], file["content"]
        if not isinstance(text, str) or not text.strip() or not re.fullmatch(r"[\w-][\w.-]{0,180}\.nc", name, re.I):
            raise ValueError
        signed = "\n".join([body["request_id"], text, name, content])
        expected = hmac.new(self.token.encode(), signed.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, body.get("signature") or ""):
            raise ValueError
        raw = base64.b64decode(content, validate=True)
        if not raw.strip():
            raise ValueError
        return text, name, raw

    async def receive(self, raw: bytes, send) -> None:
        try:
            body = json.loads(raw)
            ids = {key: body[key] for key in ("correlation_id", "global_task_id", "request_id")}
            if not all(isinstance(v, str) and v for v in ids.values()):
                return
        except (TypeError, KeyError, ValueError):
            return
        if (body.get("source_agent") != "supervisor" or body.get("target_agent") != ME
                or body.get("reply_topic") != self.reply_topic or body.get("schema_version") != "1.0"):
            return
        request_id = ids["request_id"]

        async def reply(**parts):
            await send(self.reply_topic, json.dumps({**ids, "source_agent": ME, **parts}, ensure_ascii=False).encode())

        async def say(state, text):
            msg = {"messageId": uuid4().hex, "role": "ROLE_AGENT", "parts": [{"text": text}]}
            await reply(task={"id": request_id, "status": {"state": "TASK_STATE_" + state, "message": msg}})

        if body.get("operation") == "ping":
            return await reply(agent={"card": {}, "health": {"status": "ok", "capabilities": ["gcode_machining"]}})
        if body.get("capability") != "gcode_machining":
            return await say("REJECTED", "이 수신기는 G-code 파일 수신만 지원합니다.")
        if body.get("operation") == "cancel":
            active = self.active.get(request_id)
            if active and active[0] == ids:
                active[1].cancel()
            return
        if body.get("operation") is not None:
            return
        try:
            text, name, data = self.unpack(body)
        except (KeyError, ValueError, TypeError):
            return await say("REJECTED", "서명이나 파일 형식을 확인할 수 없어 거절했습니다.")

        # 같은 요청은 재시작 후에도 한 번만 처리합니다. 실패한 요청도 자동으로 재실행하지 않습니다.
        directory = self.folder / hashlib.sha256(request_id.encode()).hexdigest()
        file = directory / name
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if request_id not in self.active:
                await say("REJECTED", "이미 접수한 요청입니다. 처리 결과를 확인해 주세요.")
            return
        except OSError:
            return await say("FAILED", "UNIST 저장 폴더를 만들 수 없습니다.")
        self.active[request_id] = (ids, asyncio.current_task())
        try:
            await say("WORKING", "작업 요청과 파일을 받았습니다.")
            file.write_bytes(data)
            result = await self.work(text, file)
        except asyncio.CancelledError:
            await say("CANCELED", "수신 작업을 취소했습니다. 장비 상태는 현장에서 확인해 주세요.")
            raise
        except Exception:
            await say("FAILED", "UNIST에서 파일을 처리하지 못했습니다. 현장 기록을 확인해 주세요.")
        else:
            await say("COMPLETED", result)
        finally:
            self.active.pop(request_id, None)

    async def serve(self, broker: str, topic: str = REQUEST, ready: asyncio.Event | None = None) -> None:
        consumer = AIOKafkaConsumer(topic, bootstrap_servers=broker, group_id=None, auto_offset_reset="latest",
                                    enable_auto_commit=False)
        producer = AIOKafkaProducer(bootstrap_servers=broker, enable_idempotence=True)
        try:
            await producer.start()
            await consumer.start()
            for partition in consumer.assignment():
                await consumer.position(partition)
            if ready:
                ready.set()
            print(f"UNIST 수신 전용 · {topic}", flush=True)
            async with asyncio.TaskGroup() as group:
                async for record in consumer:
                    group.create_task(self.receive(record.value, producer.send_and_wait))
        finally:
            await consumer.stop()
            await producer.stop()


if __name__ == "__main__":
    broker = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "").strip()
    token = os.getenv("UNIST_TOKEN", "")
    if not broker or not token.strip():
        raise SystemExit("KAFKA_BOOTSTRAP_SERVERS와 UNIST_TOKEN을 먼저 설정하세요.")
    try:
        asyncio.run(Receiver(token, Path(__file__).with_name("received")).serve(broker))
    except KeyboardInterrupt:
        pass

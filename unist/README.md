# UNIST A2A Guide

성균관대 Supervisor가 UNIST Agent에게 가공을 부탁하는 방법입니다. **A2A 메시지 하나에 부탁의 말과 G-code 파일을 함께 담아** Kafka로 보냅니다.

| 항목 | 값 |
| --- | --- |
| Kafka 주소와 토큰 | 따로 알려 드립니다 |
| 요청이 오는 토픽 | `a2a.unist_task.request` |
| 답을 넣을 토픽 | `a2a.supervisor.reply` |

## 1. 이렇게 보냅니다

```json
{
  "schema_version": "1.0",
  "request_id": "REQ-DIRECT-WORK-3f2a91-4",
  "global_task_id": "WORK-3f2a91-4",
  "correlation_id": "0b6d0c7e5f6c4f0c8c0e6d1f0a2b3c4d",
  "source_agent": "supervisor",
  "target_agent": "unist_task",
  "capability": "gcode_machining",
  "reply_topic": "a2a.supervisor.reply",
  "signature": "05978c075108bbb17579185dcb278511a196e07bcb7bae86abd2607b22b9b25f",
  "task": {
    "message": {
      "messageId": "8a1f5c0e2b7d4e6f9a3b1c5d7e9f0a2b",
      "role": "ROLE_USER",
      "parts": [
        {"text": "스핀들을 12,000 rpm으로 켜고, 첨부한 G-code로 가공한 뒤, 끝나면 스핀들을 꺼 주세요. 시작하기 전에 꽂힌 공구가 2 mm인지 확인해 주세요."},
        {"data": {"file": {"filename": "4003_slot3_depth1mm_tool2mm_1229-113733.nc", "content": "JQpPNDAwMyAo7Iqs66GvIDPqsJwpCg=="}}}
      ]
    }
  }
}
```

- `task.message`가 A2A 메시지입니다. `parts`의 `text`가 부탁의 말, `data.file`이 파일입니다.
- `content`는 파일 내용을 base64로 바꾼 글자입니다. 풀어서 `filename`으로 저장하면 바로 쓸 수 있는 `.nc`입니다. 예시는 짧게 줄인 것입니다.
- G-code로는 스핀들을 켜고 끌 수 없어서, 회전수와 켜고 끄는 순서를 말로 부탁합니다.
- 이름이 `-test.nc`로 끝나면 시험용입니다. 공구가 판 위 10 mm로 지나가고, 스핀들은 켜지 않습니다.
- `signature`는 성균관대 Supervisor가 보낸 것이 맞는지 확인하는 서명입니다. 아래 3번에서 설명합니다.

## 2. 이렇게 답해 주세요

`a2a.supervisor.reply`에 넣어 주세요. 위의 번호 세 개는 받은 값을 그대로 옮깁니다. `text`에 적은 글이 대화창에 UNIST의 말로 나옵니다.

```json
{
  "correlation_id": "0b6d0c7e5f6c4f0c8c0e6d1f0a2b3c4d",
  "global_task_id": "WORK-3f2a91-4",
  "request_id": "REQ-DIRECT-WORK-3f2a91-4",
  "source_agent": "unist_task",
  "task": {
    "id": "UNIST-1",
    "status": {
      "state": "TASK_STATE_COMPLETED",
      "message": {"messageId": "UNIST-1-2", "role": "ROLE_AGENT", "parts": [{"text": "가공을 마쳤고 스핀들도 껐습니다."}]}
    }
  }
}
```

| 언제 | `state` |
| --- | --- |
| 받은 즉시. 20초 안에 한 번은 꼭 보내 주세요. 하는 중에 새 글로 또 보내셔도 됩니다 | `TASK_STATE_WORKING` |
| 다 끝났을 때. 60분까지 기다립니다 | `TASK_STATE_COMPLETED` |
| 하지 않기로 했거나 하다가 실패했을 때 | `TASK_STATE_REJECTED`, `TASK_STATE_FAILED` |
| 먼저 물어볼 것이 있을 때. 사용자의 답은 새 요청으로 보냅니다 | `TASK_STATE_INPUT_REQUIRED` |

장비 상태처럼 글과 함께 보낼 것은 `task.artifacts`에 `machine_state`라는 이름으로 붙이셔도 됩니다. 대화창에는 `text`가 나옵니다.

같은 토픽으로 두 가지 짧은 연락도 옵니다. 둘 다 `task`에 메시지가 없습니다.

- `"operation": "ping"`: 켜져 있는지 묻습니다. 5초 안에 `task` 대신 `"agent": {"card": {}, "health": {"status": "ok"}}`를 넣어 답해 주세요.
- `"operation": "cancel"`: 사용자가 취소했습니다. `request_id`가 같은 일을 멈추고 `TASK_STATE_CANCELED`로 답해 주세요.

## 3. 서명을 확인해 주세요

실제 장비를 움직이는 요청이므로 서명이 맞는 것만 받아 주세요. 성균관대와 UNIST가 같은 토큰을 하나씩 가집니다. 토큰은 메시지에 싣지 않으니 다른 곳에 보내거나 적지 말아 주세요.

- 서명할 글은 `request_id`, `text`, `filename`, `content` 네 값을 이 순서로 줄바꿈(`\n`) 하나씩을 사이에 두고 이은 것입니다.
- `signature`는 토큰을 열쇠로 그 글을 HMAC-SHA256으로 계산해 16진수 소문자로 적은 것입니다. 글과 토큰은 모두 UTF-8입니다. 1번 예시의 서명은 토큰이 `example`일 때의 값이니 맞춰 보실 수 있습니다.
- 서명이 없거나 다르면 하지 말고 `TASK_STATE_REJECTED`로 답해 주세요.
- 같은 `request_id`가 두 번 와도 가공은 한 번만 해 주세요.

`ping`과 `cancel`에는 서명이 없습니다.

## 4. 바로 돌려 볼 수 있는 예제

아래를 `receive.py`로 저장하고 실행합니다. 서명을 확인한 뒤 받은 파일을 `received` 폴더에 저장하고 답까지 보냅니다. **`work` 안에 UNIST Agent를 부르는 코드를 넣으면 됩니다.**

```powershell
python -m pip install aiokafka
$env:UNIST_TOKEN = "<토큰>"
python receive.py <Kafka 주소>:<포트>
```

```python
import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import uuid
from pathlib import Path

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

TOPIC, ME, FOLDER = "a2a.unist_task.request", "unist_task", Path("received")
TOKEN, done = os.environ.get("UNIST_TOKEN", ""), set()


async def work(message: str, file: Path) -> str:
    """여기에 UNIST Agent를 연결합니다. 돌려준 글이 대화창에 UNIST의 답으로 나옵니다."""
    print(message, file.resolve(), sep="\n", flush=True)
    return f"{file.name}을 받았습니다."


def from_supervisor(body: dict, message: str, file: dict) -> bool:
    """서명이 맞으면 성균관대 Supervisor가 보낸 것이고, 도중에 바뀌지도 않았습니다."""
    signed = "\n".join([body["request_id"], message, file["filename"], file["content"]])
    right = hmac.new(TOKEN.encode(), signed.encode(), hashlib.sha256).hexdigest()
    return bool(TOKEN) and hmac.compare_digest(right.encode(), str(body.get("signature")).encode())


async def receive(raw: bytes, send) -> None:
    body = json.loads(raw)
    if body.get("target_agent") != ME:
        return

    async def reply(**content) -> None:
        numbers = {key: body[key] for key in ("correlation_id", "global_task_id", "request_id")}
        await send(body["reply_topic"], json.dumps({**numbers, "source_agent": ME, **content}).encode())

    async def say(state: str, text: str) -> None:
        words = {"messageId": uuid.uuid4().hex, "role": "ROLE_AGENT", "parts": [{"text": text}]}
        await reply(task={"id": body["request_id"], "status": {"state": state, "message": words}})

    if body.get("operation") == "ping":
        return await reply(agent={"card": {}, "health": {"status": "ok"}})
    if body.get("operation") == "cancel":
        print("사용자가 취소했습니다:", body["request_id"], flush=True)
        return await say("TASK_STATE_CANCELED", "취소하신다는 연락을 받았습니다.")
    parts = body["task"]["message"]["parts"]
    message = " ".join(part["text"] for part in parts if "text" in part)
    file = next((part["data"]["file"] for part in parts if "file" in part.get("data", {})), None)
    if file is None:
        return await say("TASK_STATE_REJECTED", "G-code 파일이 없는 요청이라 하지 않았습니다.")
    if not from_supervisor(body, message, file):
        return await say("TASK_STATE_REJECTED", "서명이 맞지 않아 하지 않았습니다. 양쪽의 토큰이 같은지 확인해 주세요.")
    if body["request_id"] in done:
        return
    done.add(body["request_id"])
    await say("TASK_STATE_WORKING", "부탁하신 내용과 파일을 받았습니다.")
    try:
        FOLDER.mkdir(exist_ok=True)
        path = FOLDER / Path(file["filename"]).name
        path.write_bytes(base64.b64decode(file["content"]))
        await say("TASK_STATE_COMPLETED", await work(message, path))
    except Exception as exc:
        await say("TASK_STATE_FAILED", f"처리하지 못했습니다. {exc}")


async def main(broker: str) -> None:
    jobs = set()
    # 켜져 있는 동안 온 요청만 읽습니다. 꺼져 있을 때 온 요청이 나중에 갑자기 실행되지 않습니다.
    async with AIOKafkaConsumer(TOPIC, bootstrap_servers=broker) as consumer, AIOKafkaProducer(bootstrap_servers=broker) as producer:
        print("기다리고 있습니다:", TOPIC, flush=True)
        async for record in consumer:
            jobs.add(job := asyncio.create_task(receive(record.value, producer.send_and_wait)))
            job.add_done_callback(jobs.discard)


if __name__ == "__main__":
    if not TOKEN:
        sys.exit("UNIST_TOKEN에 토큰을 먼저 넣어 주세요.")
    asyncio.run(main(sys.argv[1]))
```

## 5. 꼭 지켜 주세요

- 파일이 왔다고 장비가 바로 움직이면 안 됩니다. 공구, 시편, 바이스를 확인한 뒤 시작해 주세요. 언제 움직일지는 UNIST가 정합니다.
- 프로그램이 꺼져 있을 때 온 요청은 나중에 실행하지 말아 주세요.
- 같은 토픽을 듣는 프로그램은 하나만 켜 주세요. 둘이면 같은 가공을 두 번 하게 됩니다.

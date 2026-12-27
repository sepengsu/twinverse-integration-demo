"""Kafka 서버와의 연결입니다. 통신 칸(Topic) 하나를 읽고, 다른 칸에 메시지를 넣습니다.

켜져 있는 동안 온 메시지만 읽습니다. 연결이 끊기면 3초마다 다시 붙습니다.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.errors import KafkaError

from agent_shared.config import KafkaTransportConfig


class KafkaLink:
    def __init__(self, config: KafkaTransportConfig, topic: str, receive: Callable[[bytes | None], None]) -> None:
        self.options = config.client_options()
        self.topic, self.receive = topic, receive
        self.error = "접속하는 중"
        self._ready = asyncio.Event()
        self._producer: AIOKafkaProducer | None = None
        self._runner: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    async def start(self) -> None:
        self._runner = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._runner is not None:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)

    async def send(self, topic: str, key: str, body: bytes) -> None:
        """보내지 못하면 이유를 담아 ConnectionError를 냅니다."""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=10)
            await asyncio.wait_for(self._producer.send_and_wait(topic, value=body, key=key.encode("utf-8")), timeout=20)
        except asyncio.TimeoutError:
            raise ConnectionError(f"이 PC가 Kafka 서버에 연결되지 않았습니다: {self.error}") from None
        except KafkaError as exc:
            raise ConnectionError(f"Kafka 서버의 {topic} 칸에 넣지 못했습니다: {exc}") from exc

    async def _run(self) -> None:
        while True:
            # enable_idempotence: 다시 보내도 같은 메시지가 두 번 들어가지 않습니다.
            producer = AIOKafkaProducer(**self.options, enable_idempotence=True)
            consumer = AIOKafkaConsumer(self.topic, **self.options, group_id=None, auto_offset_reset="latest")
            try:
                await producer.start()
                await consumer.start()
                for partition in consumer.assignment():
                    await consumer.position(partition)  # 읽기 시작할 자리를 먼저 정해야 첫 메시지를 놓치지 않습니다.
                self._producer = producer
                self._ready.set()
                print(f"Kafka 서버에 연결됐습니다: {self.topic}", flush=True)
                async for record in consumer:
                    self.receive(record.value)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                print(f"Kafka 서버에 연결하지 못해 3초 뒤 다시 붙습니다: {self.topic} ({self.error})", flush=True)
            finally:
                self._ready.clear()
                for client in (consumer, producer):
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(client.stop(), timeout=5)
            await asyncio.sleep(3)

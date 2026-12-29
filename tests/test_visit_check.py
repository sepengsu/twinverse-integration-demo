"""공용 Kafka에 연결하지 않고 기관 연결 점검과 A2A 식별자 처리를 시험합니다."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from agent_shared.config import KafkaTransportConfig, load_config
from agent_shared.kafka_contracts import KafkaReplyEnvelope
from agent_shared.kafka_worker import KafkaAgentWorker
from super_agent.site.check import check, peer_status, topic_status
from super_agent.supervisor.executor import _check_execution_ids
from super_agent.supervisor.kafka_a2a_client import KafkaRequestReply
from super_agent.supervisor.registry import AgentRegistration


def metadata(name):
    return {"topic": name, "error_code": 0, "partitions": [
        {"partition": 0, "leader": 1, "replicas": [1], "isr": [1], "error_code": 0}
    ]}


class CheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = load_config("config/unist_visit.yaml", "site.env.example", site_mode="aws")
        self.config.kafka.bootstrap_servers = "test.invalid:9092"
        self.endpoint = AgentRegistration.from_agent_config("unist_task", self.config.agents["unist_task"]).endpoint

    async def test_missing_topic_never_created_or_pinged(self):
        with patch("super_agent.site.check.AIOKafkaAdminClient", return_value=AsyncMock()) as factory, \
             patch("super_agent.site.check.ping_agents") as ping:
            admin = factory.return_value
            admin.describe_topics.return_value = [metadata(self.endpoint.request_topic), metadata("other-project")]
            report = await check(self.config, True)
            self.assertFalse(report["topics_ready"])
            self.assertIsNone(report["round_trip"])
            self.assertNotIn("test.invalid", json.dumps(report))
            self.assertNotIn("other-project", json.dumps(report))
            admin.describe_topics.assert_awaited_once_with()
            admin.close.assert_awaited_once()
            admin.create_topics.assert_not_called()
            ping.assert_not_called()

    async def test_remote_cau_does_not_need_a_demo_backend(self):
        topics = [self.config.agents[k].request_topic(k) for k in ("cau_process", "skku_robot", "unist_task")]
        topics.append(self.config.kafka.reply_topic)
        agents = {
            "cau_process": peer_status("cau_process", {"health": {"status": "ok"}, "latency_ms": 1}),
            "skku_robot": {"online": True},
            "unist_task": {"online": True, "unity_ready": False},
        }
        with patch("super_agent.site.check.inspect_topics", return_value=[topic_status(t, metadata(t)) for t in topics]), \
             patch("super_agent.site.check.ping_agents", return_value=agents):
            for ready in (False, True):
                agents["unist_task"]["unity_ready"] = ready
                report = await check(self.config, True)
                self.assertTrue(report["round_trip"])
                self.assertIs(report["unity_ready"], ready)

    def test_skku_ping_verifies_planning_capabilities(self):
        health = {"status": "ok", "execution_mode": "plan_only", "capabilities": ["slot_milling"]}
        reply = {"latency_ms": 1, "health": health}
        self.assertFalse(peer_status("skku_robot", reply)["online"])
        health["capabilities"].append("surface_path_planning")
        self.assertTrue(peer_status("skku_robot", reply)["online"])

    def test_leader_and_isr_are_required(self):
        self.assertTrue(topic_status("a", metadata("a"))["ready"])
        for change in ({"leader": -1}, {"error_code": 5}, {"isr": []}, {"replicas": [1, 2]}):
            data = metadata("a")
            data["partitions"][0].update(change)
            self.assertFalse(topic_status("a", data)["ready"])

    def test_only_one_idle_unity_counts(self):
        unity = dict(connected=True, instances=1, transport="tcp", phase="idle", executor="unity",
                     approval="local_operator", idle_pose=dict(pending=0, paused=False, rpm=0))
        reply = dict(health=dict(status="ok", unity=unity, machine_run_allowed=False), latency_ms=10)
        self.assertTrue(peer_status("unist_task", reply)["unity_ready"])
        for change in ({"executor": "fake_unity"}, {"instances": 2}, {"phase": "running"}, {"idle_pose": None},
                       {"idle_pose": dict(pending=0, paused=False, rpm=.011)},
                       {"idle_pose": dict(pending=1, paused=False, rpm=0)}):
            reply["health"]["unity"] = {**unity, **change}
            self.assertFalse(peer_status("unist_task", reply)["unity_ready"])

    def test_foreign_reply_excluded_even_with_valid_correlation(self):
        hub = KafkaRequestReply(self.config.kafka)
        req = hub.request(self.endpoint, "r1", "g1", "task_execution")
        reply = KafkaReplyEnvelope(correlation_id=req.correlation_id, request_id="r1",
                                   global_task_id="g1", source_agent="unist_task")
        with hub.replies(req) as queue:
            for change in ({"request_id": "r2"}, {"global_task_id": "g2"}, {"source_agent": "cau_process"},
                           {"correlation_id": "other"}, {"agent": {"card": {}}}):
                hub._deliver(reply.model_copy(update=change).encode())
            self.assertTrue(queue.empty())
            hub._deliver(reply.encode())
            self.assertEqual(queue.get_nowait(), reply)

    async def test_foreign_requests_never_served(self):
        config = KafkaTransportConfig(bootstrap_servers="test.invalid:9092")
        req = KafkaRequestReply(config).request(self.endpoint, "r1", "g1", "task_execution")
        handler = MagicMock()
        worker = KafkaAgentWorker("unist_task", self.endpoint.request_topic, config, handler, MagicMock(), dict)
        for change in ({"source_agent": "wrong"}, {"target_agent": "cau_process"}, {"reply_topic": "a2a.other.reply"}):
            worker._receive(req.model_copy(update=change).encode())
        await asyncio.sleep(0)
        self.assertFalse(worker._jobs)
        handler.on_message_send.assert_not_called()

    def test_result_must_have_same_path_task_and_request(self):
        payload = dict(global_task_id="g", request_id="r", path_id="p")
        _check_execution_ids(payload, payload.copy())
        for key in payload:
            with self.assertRaisesRegex(ValueError, key):
                _check_execution_ids(payload, {**payload, key: "other"})

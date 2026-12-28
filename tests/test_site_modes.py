"""운영 브로커를 열지 않고 기본값, 오작동 방지, 역할별 전환을 확인합니다."""

import asyncio
import contextlib
import io
import os
import sys
import unittest
from unittest.mock import patch

from agent_shared.config import load_config
from super_agent.site import check, run


class SiteModeTests(unittest.TestCase):
    def setUp(self):
        old = {
            "KAFKA_BOOTSTRAP_SERVERS": "demo.invalid:9092",
            "CAU_TRANSPORT": "kafka",
            "SUPER_AGENT_AGENTS__UNIST_TASK__TRANSPORT": "kafka",
            "SUPER_AGENT_AGENTS__SKKU_ROBOT__TRANSPORT": "kafka",
            "SUPER_AGENT_KAFKA_EVENTS__ENABLED": "true",
            "CAU_BACKEND": "llm",
            "UNIST_ALLOW_MACHINE_RUN": "true",
            "UNIST_SPINDLE_ON_MACHINE": "true",
        }
        self.enterContext(patch.dict(os.environ, old, clear=True))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.options = ["--env-file", "site.env.example", "--no-browser"]

    def config(self, mode=None):
        return load_config("config/unist_visit.yaml", "site.env.example", site_mode=mode)

    def test_previous_kafka_settings_do_not_activate_local_or_demo(self):
        for flags in ([], ["--demo"], ["--practice"]):
            with patch.object(run, "topics_ready") as topics, patch.object(run, "_start_python_module", side_effect=KeyboardInterrupt) as start:
                self.assertEqual(run.main(["main", *self.options, *flags]), 0)
                topics.assert_not_called()
                with patch.dict(os.environ, start.call_args.args[2], clear=True):
                    config = self.config()
                    self.assertTrue(all(a.transport == "http" for a in config.agents.values()))
                    self.assertEqual(config.kafka.bootstrap_servers, "")
                    self.assertFalse(config.kafka_events.enabled or config.unist.allow_machine_run or config.unist.spindle_on_machine)
                    self.assertEqual(config.agents["cau_process"].backend.type, "dummy" if flags == ["--practice"] else "demo")

    def test_gcode_mode_starts_without_our_unist_program(self):
        cau, skku, reply = "a2a.cau_process.request", "a2a.skku_path.request", "a2a.supervisor.reply"
        for server, transport in (("demo.invalid:9092", "kafka"), ("", "http")):
            for command, first, topic_names in ((["main"], "cau_process", [cau, skku, reply]), (["main", "--cau-away"], "skku_robot", [cau, skku, reply]),
                                                (["cau"], "cau_process", [cau, reply])):
                if not server and command != ["main"]:
                    continue
                with self.subTest(server=server, command=command), patch.dict(os.environ, {"KAFKA_BOOTSTRAP_SERVERS": server}), \
                        patch.object(run, "topics_ready", return_value=True) as topics, \
                        patch.object(run, "_start_python_module", side_effect=KeyboardInterrupt) as start:
                    self.assertEqual(run.main([*command, "--gcode", *self.options]), 0)
                    self.assertEqual(start.call_args.args[0], first)
                    self.assertEqual(sorted(topics.call_args.args[1]) if topics.called else [], sorted(topic_names) if server else [])
                    with patch.dict(os.environ, start.call_args.args[2], clear=True):
                        config = self.config()
                self.assertEqual((sorted(config.agents), config.unist.unity_transport), (["cau_process", "skku_robot"], "gcode"))
                self.assertEqual({a.transport for a in config.agents.values()}, {transport})
                self.assertEqual((config.kafka.bootstrap_servers, config.agents["cau_process"].backend.type), (server, "dummy"))
                self.assertFalse(config.unist.allow_machine_run or config.unist.spindle_on_machine or config.kafka_events.enabled)

    def test_gcode_mode_asks_the_real_cau_agent_only_when_its_address_is_given(self):
        for target, backend in (("", "dummy"), ("http://127.0.0.1:8100", "llm")):
            with patch.dict(os.environ, {"CAU_LLM_TARGET": target} if target else {}):
                config = self.config("gcode")
                self.assertEqual(config.agents["cau_process"].backend.type, backend)
                # 처음 범위는 UNIST 판재 안이고, 0점은 왼쪽 위 모서리입니다.
                self.assertEqual((config.unist.limits.x_min_mm, config.unist.limits.x_max_mm, config.unist.limits.y_min_mm, config.unist.limits.y_max_mm), (0, 60, 0, 30))

    def test_explicit_roles_and_switch_back(self):
        for role, n in [("main", 3), ("cau", 2), ("unist", 2)]:
            with patch.object(run, "topics_ready", return_value=True) as topics, patch.object(run, "_start_python_module", side_effect=KeyboardInterrupt) as start:
                self.assertEqual(run.main([role, "--aws", *self.options]), 0)
                self.assertEqual(len(topics.call_args.args[1]), n)
                with patch.dict(os.environ, start.call_args.args[2], clear=True):
                    cfg = self.config()
                    self.assertEqual(cfg.kafka.bootstrap_servers, "demo.invalid:9092")
                    self.assertEqual([cfg.agents[k].transport for k in ("cau_process", "skku_robot", "unist_task")],
                                     ["kafka", "http", "kafka"])
                    self.assertEqual(cfg.agents["cau_process"].backend.type, "demo")
                    self.assertEqual(cfg.unist.unity_transport, "tcp")
                    self.assertFalse(cfg.unist.allow_machine_run or cfg.unist.spindle_on_machine or cfg.kafka_events.enabled)
            self.assertNotIn("TWINVERSE_SITE_MODE", os.environ)
            self.assertEqual(self.config("local").kafka.bootstrap_servers, "")

    def test_no_implicit_or_abbreviated_aws(self):
        with patch.object(run, "topics_ready") as topics:
            for cmd in (["cau"], ["unist"], ["main", "--configured"], ["main", "--aw"], ["main", "--demo", "--aws"],
                        ["main", "--gcode", "--aws"], ["unist", "--gcode"], ["main", "--cau-away"]):
                with self.assertRaises(SystemExit):
                    run.main([*cmd, *self.options])
            topics.assert_not_called()
        with patch.object(sys, "argv", ["check", "--ping"]), self.assertRaises(SystemExit):
            check.main()

    def test_preflight_refuses_local_before_opening_admin(self):
        with patch.object(check, "AIOKafkaAdminClient") as admin:
            self.assertEqual(asyncio.run(check.check(self.config("local"), True))["error"], "KafkaDisabled")
            admin.assert_not_called()

    def test_missing_broker_stops_before_start(self):
        os.environ["KAFKA_BOOTSTRAP_SERVERS"] = ""
        with patch.object(run, "AIOKafkaAdminClient") as admin, patch.object(run, "_start_python_module") as start:
            self.assertEqual(run.main(["main", "--aws", *self.options]), 1)
            admin.assert_not_called()
            start.assert_not_called()

    def test_external_http_target_refused(self):
        os.environ["CAU_AGENT_URL"] = "http://outside.invalid:9002"
        with self.assertRaisesRegex(ValueError, "127.0.0.1"):
            self.config("local")

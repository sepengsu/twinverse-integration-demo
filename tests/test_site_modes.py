"""메인 PC에서는 SKKU와 Supervisor만 시작하며 Kafka는 명시적으로 선택합니다."""

import contextlib
import io
import os
import unittest
from unittest.mock import patch

from agent_shared.config import load_config
from super_agent.site import run
from super_agent.supervisor import run_stack


class SiteModeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "KAFKA_BOOTSTRAP_SERVERS": "broker.invalid:9092",
            "CAU_TRANSPORT": "http", "UNIST_TRANSPORT": "http",
            "SUPER_AGENT_KAFKA_EVENTS__ENABLED": "true",
            "UNIST_ALLOW_MACHINE_RUN": "true",
        }, clear=True))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def test_only_main_processes_and_explicit_transport(self):
        for argv, mode in [([], "local"), (["--aws"], "aws")]:
            with self.subTest(mode=mode), patch.object(run, "check", return_value={"topics_ready": True}) as check, \
                    patch.object(run_stack, "_wait_http_ok"), patch.object(run_stack, "_stop_processes"), \
                    patch.object(run_stack, "_start_python_module") as start:
                start.return_value.process.poll.side_effect = KeyboardInterrupt
                self.assertEqual(run.main(["main", "--no-browser", *argv]), 0)
                modules = [] if mode == "aws" else ["super_agent.site.local_skku"]
                self.assertEqual([c.args[1] for c in start.call_args_list], [*modules, "super_agent.supervisor.app"])
                self.assertEqual(check.await_count, int(mode == "aws"))
                child = start.call_args
                with patch.dict(os.environ, child.args[2], clear=True):
                    cfg = load_config(**child.kwargs)
                self.assertFalse(cfg.kafka_events.enabled or cfg.unist.allow_machine_run)
                if mode == "aws":
                    self.assertEqual(cfg.kafka.bootstrap_servers, "broker.invalid:9092")
                    for key in ("cau_process", "skku_robot", "unist_task"):
                        self.assertEqual(cfg.agents[key].transport, "kafka")
                else:
                    self.assertEqual(set(cfg.agents), {"skku_robot"})
                    self.assertEqual(cfg.agents["skku_robot"].transport, "http")
                    self.assertEqual(cfg.kafka.bootstrap_servers, "")

    def test_missing_broker_or_topics_prevents_start(self):
        with patch.object(run_stack, "main") as start, patch.object(run, "check", return_value={"topics_ready": False}) as check:
            args = ["main", "--aws", "--env-file", "site.env.example"]
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(run.main(args), 1)
                check.assert_not_called()
            self.assertEqual(run.main(args), 1)
            check.assert_awaited_once()
            start.assert_not_called()

    def test_remote_workers_cannot_be_launched_here(self):
        for args in (["cau", "--aws"], ["unist", "--aws"], ["main", "--aw"], ["main", "--practice"]):
            with self.assertRaises(SystemExit):
                run.main(args)

    def test_external_http_target_refused(self):
        with patch.dict(os.environ, {"SKKU_AGENT_URL": "http://external.invalid:9001"}), self.assertRaises(ValueError):
            load_config("config/unist_visit.yaml", "site.env.example", site_mode="aws")

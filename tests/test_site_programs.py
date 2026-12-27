"""README에 적힌 명령으로 프로그램을 켜서 끝까지 실행하는 시험."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib import request as urlrequest

import yaml

from agent_shared.config import PROJECT_ROOT, AppConfig, load_config
from super_agent.supervisor.send_workflow import main as send_workflow
from tests.site_support import free_port


BOOTSTRAP = os.environ.get("KAFKA_TEST_BOOTSTRAP", "")
CLEAN = {key: value for key, value in os.environ.items() if not key.startswith(("KAFKA_", "CAU_", "SKKU_", "UNIST_", "SUPER_AGENT_"))}
CHILD = {**CLEAN, "PYTHONUTF8": "1", "PYTHONPATH": os.pathsep.join([str(PROJECT_ROOT / "src"), str(PROJECT_ROOT)])}
CAU_FUNCTION = "def run(thread_id, message):\n    return {'messages': ['추천합니다.'], 'metadata': {}, 'table': [{'spindle (rpm)': 5000, 'feed (mm/min)': 420}]}\n"


def python(*arguments: Any) -> list[str]:
    return [sys.executable, "-X", "utf8", *map(str, arguments)]


class ExampleFileTests(unittest.TestCase):
    def test_example_is_valid_and_safe(self) -> None:
        lines = (PROJECT_ROOT / "site.env.example").read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, CLEAN, clear=True):
            config = load_config("config/unist_visit.yaml", "site.env.example")
            # 주석을 모두 풀어도 설정으로 읽혀야 합니다.
            everything = Path(name) / "site.env"
            everything.write_text("\n".join(
                line[2:] if line.startswith("# ") and "=" in line and line[2:].split("=")[0].isupper() else line
                for line in lines
            ), encoding="utf-8")
            full = load_config("config/unist_visit.yaml", everything)
        names = ("cau_process", "skku_robot", "unist_task")
        self.assertEqual([config.agents[item].transport for item in names], ["http", "http", "http"])
        self.assertEqual([full.agents[item].transport for item in names], ["http", "http", "http"])
        self.assertEqual(full.agents["cau_process"].backend.type, "demo")
        self.assertFalse(config.unist.allow_machine_run or config.unist.spindle_on_machine)
        with self.assertRaisesRegex(ValueError, "서버 주소가 없습니다"):
            config.kafka.client_options()


class StartTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.log = (self.folder / "log.txt").open("wb")
        self.addCleanup(self.log.close)
        # 방문 설정에서 포트와 기록 폴더, 통신 칸 이름만 바꿉니다.
        data = yaml.safe_load((PROJECT_ROOT / "config/unist_visit.yaml").read_text(encoding="utf-8"))
        data["unist"]["unity_tcp_port"] = free_port()
        data["supervisor"].update(port=free_port(), record_dir=str(self.folder / "runs"))
        prefix = f"a2a.test-{uuid.uuid4().hex[:10]}"
        for name, agent in data["agents"].items():
            port = free_port()
            agent["a2a"].update(port=port, base_url=f"http://127.0.0.1:{port}")
            agent["kafka_request_topic"] = f"{prefix}.{name}.request"
        data["agents"]["cau_process"]["llm"]["target"] = f"http://127.0.0.1:{free_port()}"
        data["kafka"].update(reply_topic=f"{prefix}.supervisor.reply", first_reply_timeout_seconds=3)
        self.options = ["--config", self.folder / "config.yaml", "--env-file", self.folder / "site.env"]
        (self.folder / "config.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        (self.folder / "site.env").write_text(f"KAFKA_BOOTSTRAP_SERVERS={BOOTSTRAP}\n", encoding="utf-8")
        self.config = AppConfig.model_validate(data)

    def start(self, *arguments: Any, answer: str = "") -> subprocess.Popen[bytes]:
        process = subprocess.Popen(python(*arguments), cwd=PROJECT_ROOT, env=CHILD, stdin=subprocess.PIPE, stdout=self.log, stderr=subprocess.STDOUT,
                                   start_new_session=os.name != "nt")
        process.stdin.write(answer.encode())
        process.stdin.close()
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(process: subprocess.Popen[bytes]) -> None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
        elif process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        process.wait(10)

    def wait_until_ready(self) -> None:
        """대시보드에서 세 기관과 Unity가 모두 켜진 것으로 보일 때까지 기다립니다."""
        url, deadline = f"http://127.0.0.1:{self.config.supervisor.port}/dashboard/api/agents", time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                with urlrequest.build_opener(urlrequest.ProxyHandler({})).open(url, timeout=30) as response:
                    rows = json.loads(response.read())["agents"]
                if all(row["status"] == "online" for row in rows) and rows[3]["health"]["unity"]["connected"]:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        self.fail((self.folder / "log.txt").read_text(encoding="utf-8", errors="replace")[-3000:])

    def order(self, task_id: str) -> tuple[str, dict[str, Any]]:
        """대시보드의 '작업 실행'과 같은 요청을 보내고, 화면 출력과 저장된 기록을 돌려줍니다."""
        region = {"x_min_mm": -4, "x_max_mm": 4, "y_min_mm": 0, "y_max_mm": 5}
        with redirect_stdout(io.StringIO()) as output:
            send_workflow(["--url", f"http://127.0.0.1:{self.config.supervisor.port}/workflow", "--workflow-mode", "process_path_execution",
                           "--part-id", "specimen_01", "--global-task-id", task_id, "--input-json", json.dumps({"region": region})])
        return output.getvalue(), json.loads((self.folder / "runs" / f"{task_id}.json").read_text(encoding="utf-8"))["workflow"]

    def test_practice_runs_to_the_end_on_one_pc(self) -> None:
        self.start("-m", "super_agent.site.run", "main", "--practice", "--no-browser", *self.options)
        self.start("-m", "unist.fake_tcp", "--auto-approve", "--speed", "20", "--port", self.config.unist.unity_tcp_port)
        self.wait_until_ready()
        output, record = self.order("TASK-RUN")
        self.assertIn("task_result: completed (fake_unity)", output)
        self.assertEqual(record["state"]["artifacts"]["machining_conditions"]["source"], "연습용 숫자 (중앙대 답 아님)")

    def test_demo_cli_selects_a_candidate_and_simulates(self) -> None:
        self.start("-m", "super_agent.site.run", "main", "--no-browser", *self.options)
        self.start("-m", "unist.fake_tcp", "--auto-approve", "--speed", "20", "--port", self.config.unist.unity_tcp_port)
        self.wait_until_ready()
        output, record = self.order("TASK-DEMO")
        self.assertIn("task_result: completed (fake_unity)", output)
        artifacts = record["state"]["artifacts"]
        report = artifacts["process_plan"]["cau_report"]
        self.assertEqual(report["metadata"]["selected"], "B")
        self.assertEqual(artifacts["surface_path"]["feed_rate_mm_min"], 480)
        self.assertEqual(artifacts["task_result"]["machine_motion"], "none")

    @unittest.skipUnless(BOOTSTRAP, "KAFKA_TEST_BOOTSTRAP이 없습니다.")
    def test_two_pcs_meet_only_at_the_server(self) -> None:
        """메인 PC와 중앙대 PC의 프로그램이 서로의 주소를 모른 채 AWS 서버(여기서는 시험용 Kafka)로만 이어집니다."""
        self.options.extend(["--aws", "--configured"])
        with (self.folder / "site.env").open("a", encoding="utf-8") as env:
            env.write("CAU_TRANSPORT=kafka\nCAU_BACKEND=llm\nUNIST_UNITY_TRANSPORT=http\n")
        refused = subprocess.run(python("-m", "super_agent.site.run", "cau", *self.options), cwd=PROJECT_ROOT, env=CHILD, input="n\n".encode(), capture_output=True)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("통신 칸이 없습니다", refused.stdout.decode("utf-8"))
        (self.folder / "fake_cau.py").write_text(CAU_FUNCTION, encoding="utf-8")
        port = self.config.agents["cau_process"].llm.target.rsplit(":", 1)[1]
        cau = self.start("-m", "super_agent.site.run", "cau", *self.options, answer="y\n")
        agent = self.start("src/cau/cau_http_server.py", "fake_cau:run", "--folder", self.folder, "--port", port)
        time.sleep(3)  # 칸을 만드는 일은 한쪽에서만 합니다.
        self.start("-m", "super_agent.site.run", "main", "--no-browser", *self.options, answer="y\n")
        self.start("-m", "unist.fake_unity", "--auto-approve", "--speed", "20", "--url", self.config.agents["unist_task"].a2a.base_url_string())
        self.wait_until_ready()
        output, record = self.order("TASK-TOGETHER")
        self.assertIn("task_result: completed (fake_unity)", output)
        conditions = record["state"]["artifacts"]["machining_conditions"]
        self.assertEqual((conditions["source"], conditions["spindle_speed_rpm"], conditions["feed_rate_mm_min"]), ("중앙대 LLM Agent", 5000, 420))
        # 중앙대 Agent가 꺼졌을 때와, 중앙대 PC의 프로그램이 통째로 꺼졌을 때 모두 첫 단계에서 멈춥니다.
        for process, reason in ((agent, "중앙대 Agent가 켜져 있지 않습니다"), (cau, "중앙대 PC에서 3초 안에 답이 없습니다")):
            self.stop(process)
            _, record = self.order(f"TASK-{process.pid}")
            self.assertEqual([node["status"] for node in record["state"]["tasks"].values()], ["failed", "blocked", "blocked"])
            self.assertIn(reason, record["state"]["errors"][0]["error"])


if __name__ == "__main__":
    unittest.main()

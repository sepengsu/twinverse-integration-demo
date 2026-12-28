"""클라이언트에서 입력 하나당 하나의 실제 Supervisor 작업만 만드는지 검증합니다."""

import asyncio
import unittest

import httpx

from agent_shared.config import load_config
from agent_shared.task_contracts import TaskExecutionRequest
from skku.surface_path import SurfacePathPlanner, SurfacePathRequest
from super_agent.supervisor.a2a_client import A2AArtifact, A2ATaskResult
from super_agent.supervisor.app import create_supervisor_app


class TestClientSession(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = load_config("config/unist_visit.yaml", "site.env.example", site_mode="local")
        config.supervisor.mode = "scenario"
        config.supervisor.record_dir = None
        app = create_supervisor_app(config)
        self.dashboard = app.state.dashboard
        self.dashboard.executor.a2a_client_factory = self.agent
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://testserver", transport=httpx.ASGITransport(app=app),
        ))
        self.addAsyncCleanup(self.dashboard.close)
        self.calls = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.next_result = "completed"
        self.session = (await self.client.post("/client/api/sessions")).json()
        self.url = "/client/api/sessions/" + self.session["id"]

    def agent(self, endpoint):
        self.current_agent = endpoint.agent_id
        return self

    async def send_structured_message(self, payload):
        agent = self.current_agent
        self.calls.append((agent, payload))
        await self.gate.wait()
        task = payload["global_task_id"]
        if self.next_result != "completed":
            return A2ATaskResult(task_id=task, state=self.next_result)
        if agent == "cau_process":
            data = {
                "global_task_id": task, "request_id": payload["request_id"],
                "machine_id": "unist_gantry_5axis", "part_id": payload["part_id"], "plan_id": "P-" + task,
                "operations": [{
                    "operation_id": "O", "name": "machining", "sequence": 1, "part_id": payload["part_id"],
                    "resource_id": "R", "estimated_duration_seconds": 1,
                    "parameters": {"feed_rate_mm_min": 400 + len(self.calls), "spindle_speed_rpm": 12000},
                }],
            }
            name = "process_plan"
        elif agent == "skku_robot":
            path = await SurfacePathPlanner().plan(SurfacePathRequest.model_validate(payload))
            data, name = path.model_dump(mode="json"), "surface_path"
        else:
            job = TaskExecutionRequest.model_validate(payload)
            data = {
                "request_id": job.request_id, "global_task_id": task, "path_id": job.path_id,
                "status": "completed", "execution_mode": job.execution_mode, "simulation_completed": True,
                "feed_rate_mm_min": job.feed_rate_mm_min, "spindle_speed_rpm": job.spindle_speed_rpm,
                "path_length_mm": job.path_length_mm(), "planned_seconds": job.estimated_seconds(),
                "executor": "fake_unity", "operator_approved": True,
            }
            name = "task_result"
        return A2ATaskResult(task_id=task, state="completed", artifacts=[A2AArtifact(name=name, data=data)])

    async def wait_ready(self):
        async with asyncio.timeout(2):
            while True:
                self.session = (await self.client.get(self.url)).json()
                if not self.session["busy"]:
                    return
                await asyncio.sleep(.005)

    async def send(self, text="계속", **options):
        response = await self.client.post(self.url, json={"text": text, "revision": self.session["revision"], **options})
        self.assertEqual(response.status_code, 202, response.text)
        await self.wait_ready()

    async def test_six_turns_and_latest_artifacts(self):
        self.assertTrue(self.session["configured"])
        page = await self.client.get("/client")
        self.assertIn("client.js", page.text)
        self.assertIn('id="composer"', page.text)
        self.assertIn('id="work-area"', page.text)
        self.assertIn('data-supervisor-mode="scenario"', page.text)
        self.assertNotIn('id="modes"', page.text)
        self.assertEqual((await self.client.post("/dashboard/api/work")).status_code, 404)
        for route in ("/dashboard", "/dashboard/work"):
            self.assertEqual((await self.client.get(route)).text, page.text)
        for i in range(6):
            await self.send(f"요청 {i+1}", **({"step_over_mm": 3.0} if i == 4 else {}))
            self.assertEqual(self.session["completed"], i+1, self.session["turns"][-1])
            self.assertEqual(len(self.calls), i+1)
        self.assertEqual([agent for agent, _ in self.calls], ["cau_process"]*3 + ["skku_robot"]*2 + ["unist_task"])
        first, second, third, draft, final, job = [call for _, call in self.calls]
        self.assertEqual({p["thread_id"] for p in (first, second, third)}, {self.session["id"]})
        self.assertEqual(third["constraints"]["goal"], "요청 3")
        self.assertEqual(len({p["global_task_id"] for _, p in self.calls}), 6)
        self.assertEqual(draft["input"]["feed_rate_mm_min"], 403)
        self.assertEqual(final["input"]["feed_rate_mm_min"], 403)
        self.assertEqual(final["input"]["goal"], "요청 5")
        self.assertEqual(final["input"]["step_over_mm"], 3)
        self.assertEqual(job["path_id"], "PATH-" + final["global_task_id"])
        self.assertEqual(job["notes"][-1], "요청 6")
        self.assertEqual(job["execution_mode"], "unity_simulation")
        self.assertEqual([p["position"][:2] for p in job["targets"]], self.session["turns"][4]["points"])
        snapshot = (await self.client.get("/dashboard/api/snapshot")).json()
        turns = snapshot["client_turns"]
        self.assertEqual(len(turns), 6)
        for row, turn in zip(reversed(snapshot["workflows"]), self.session["turns"], strict=True):
            self.assertEqual(row["request"]["thread_id"], self.session["id"])
            self.assertEqual(row["request"]["goal"], turn["text"])
            message = turns[row["global_task_id"]]
            self.assertEqual(message["title"], self.session["stages"][turn["step"] - 1]["title"])
            self.assertEqual(message["answer"], turn["answer"])
            self.assertEqual(message["metrics"], turn["metrics"])
            self.assertNotIn("points", message)
        self.assertEqual((await self.client.post(self.url, json={"revision": 6, "text": "더"})).status_code, 409)
        new = (await self.client.post("/client/api/sessions")).json()
        self.assertNotEqual(self.session["id"], new["id"])
        self.assertEqual(new["completed"], 0)
        self.assertEqual(len(self.calls), 6)

    async def test_chat_only_includes_retained_tasks_and_separates_retries(self):
        self.dashboard.traces.max_workflows = 2
        self.gate.clear()
        response = await self.client.post(self.url, json={"text": "첫 시도", "revision": 0})
        task_id = response.json()["turns"][0]["task_id"]
        async with asyncio.timeout(2):
            while task_id not in self.dashboard.traces.workflows:
                await asyncio.sleep(.005)
        snapshot = (await self.client.get("/dashboard/api/snapshot")).json()
        self.assertEqual(snapshot["client_turns"][task_id]["status"], "working")
        self.assertIsNone(snapshot["client_turns"][task_id]["answer"])
        await self.client.post(f"/dashboard/api/workflows/{task_id}/cancel")
        await self.wait_ready()
        self.gate.set()
        await self.send("다시 시도")
        snapshot = (await self.client.get("/dashboard/api/snapshot")).json()
        self.assertEqual(snapshot["client_turns"][task_id]["answer"], self.session["turns"][0]["answer"])
        retry_id = self.session["turns"][1]["task_id"]
        self.assertEqual(snapshot["client_turns"][retry_id]["step"], 1)
        self.assertEqual(snapshot["client_turns"][retry_id]["status"], "completed")
        await self.send("두 번째 단계")
        snapshot = (await self.client.get("/dashboard/api/snapshot")).json()
        self.assertEqual(set(snapshot["client_turns"]), {retry_id, self.session["turns"][2]["task_id"]})

    async def test_concurrent_input_cancel_and_retry(self):
        self.gate.clear()
        data = {"text": "첫 요청", "revision": 0}
        responses = await asyncio.gather(*(self.client.post(self.url, json=data) for _ in range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [202, 409])
        current = (await self.client.get(self.url)).json()
        self.assertTrue(current["busy"])
        task_id = current["turns"][-1]["task_id"]
        self.assertEqual((await self.client.post(f"/dashboard/api/workflows/{task_id}/cancel")).status_code, 202)
        await self.wait_ready()
        self.assertEqual(self.session["completed"], 0)
        self.assertFalse(self.session["busy"])
        self.assertEqual((await self.client.post(self.url, json=data)).status_code, 409)
        self.gate.set()
        self.next_result = "failed"
        await self.send()
        self.assertEqual(self.session["completed"], 0)
        self.next_result = "completed"
        await self.send()
        self.assertEqual(self.session["completed"], 1)
        self.assertEqual({agent for agent, _ in self.calls}, {"cau_process"})

    async def test_reject_invalid_input_and_bypass(self):
        data = {"text": "시작", "revision": 0}
        for changes in [{"text": "   "}, {"agent_id": "unist_task"}, {"execution_mode": "machine_dry_run"},
                        {"step_over_mm": 1}, {"revision": -1}]:
            self.assertEqual((await self.client.post(self.url, json={**data, **changes})).status_code, 422)
        other = await self.client.post(self.url, json=data, headers={"origin": "http://untrusted.example"})
        self.assertEqual(other.status_code, 403)
        self.assertEqual(self.calls, [])

"""UNIST Agent에 넘기는 G-code 시험."""

from __future__ import annotations

import contextlib
import hashlib
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agent_shared.config import AppConfig
from cau.a2a_server import create_cau_app
from skku.app import create_skku_app
from skku.backend import PathGenerationError
from skku.gcode import cross_hatch
from skku.surface_path import SurfacePathPlanner, SurfacePathRequest
from super_agent.supervisor.app import create_supervisor_app
from tests.site_support import free_port, serve
from tests.test_path_execution import visit, visit_config


@contextlib.asynccontextmanager
async def gcode_site(unist: dict[str, Any] | None = None, **changes: Any) -> AsyncIterator[httpx.AsyncClient]:
    """우리 UNIST 프로그램 없이 중앙대, 성균관대, Supervisor만 켭니다."""
    with tempfile.TemporaryDirectory() as name:
        data = visit_config(Path(name), **changes).model_dump()
        del data["agents"]["unist_task"]
        data["unist"].update(unity_transport="gcode", **(unist or {}))
        data["unist"]["limits"].update(x_min_mm=0, x_max_mm=60, y_min_mm=0, y_max_mm=30)
        config = AppConfig.model_validate(data)
        cau, skku = config.require_agent("cau_process"), config.require_agent("skku_robot")
        async with (
            serve(create_cau_app(cau, config.kafka), cau.a2a.port), serve(create_skku_app(skku, kafka=config.kafka), skku.a2a.port),
            serve(create_supervisor_app(config), config.supervisor.port),
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{config.supervisor.port}", timeout=60) as client,
        ):
            yield client


async def make(client: httpx.AsyncClient, given: dict[str, Any]) -> dict[str, Any]:
    return (await client.post("/workflow", json=visit("TASK-G", input={"execution_mode": "gcode", **given}))).json()


class GcodeTests(unittest.IsolatedAsyncioTestCase):
    def test_same_text_as_the_unist_example(self) -> None:
        text, points = cross_hatch((-30, 30), (-15, 15), 2.5, 600, 0, gantry=True)
        self.assertEqual(text.splitlines()[:8], [
            "%", "G21 G90 G94 G17", "M62", "(가로 줄 래스터)", "G01 X-30. Y-15. Z5. F600.", "G01 Z0.5 F300.", "G01 Z-0.015 F60.", "G01 X30. Y-15. F600."])
        # 받은 9003_gcodetemplate.nc 파일의 SHA-256입니다(마지막 줄바꿈 포함). 한 글자라도 달라지면 실패합니다.
        self.assertEqual(hashlib.sha256(f"{text}\n".encode()).hexdigest(), "383ab8aa82b0c49ec570e7552d4bb8bff02861a3015d17956dde6461826d4522")
        self.assertEqual(sum(line.startswith("G01") for line in text.splitlines()), len(points))
        # 로봇팔만 움직일 때는 갠트리를 켜고 끄는 두 줄만 빠집니다.
        self.assertEqual(cross_hatch((-30, 30), (-15, 15), 2.5, 600, 0)[0], text.replace("M62\n", "").replace("M63\n", ""))

    def test_lift_raises_every_point_and_size_stays_inside(self) -> None:
        for x, y, gap in (((-30, 30), (-15, 15), 2.5), ((-4, 4), (0, 5), 2), ((-7.3, 9.1), (-1, 1), 40)):
            low, high = (cross_hatch(x, y, gap, 480, lift)[1] for lift in (0, 10))
            with self.subTest(x=x, y=y, gap=gap):
                self.assertEqual([p["position"][:2] for p in low], [p["position"][:2] for p in high])
                self.assertTrue(all(abs(b["position"][2] - a["position"][2] - 10) < 1e-6 for a, b in zip(low, high)))
                self.assertGreater(min(p["position"][2] for p in high), 9.9)
                self.assertTrue(all(x[0] <= px <= x[1] and y[0] <= py <= y[1] for px, py, _ in (p["position"] for p in low)))
                self.assertEqual((low[0]["position"][2], low[-1]["position"][2]), (5, 5))

    async def test_saved_path_file_is_not_silently_ignored(self) -> None:
        request = SurfacePathRequest.model_validate({"request_id": "R", "global_task_id": "T", "input": {
            "region": {"x_min_mm": 4, "x_max_mm": 12, "y_min_mm": 0, "y_max_mm": 5}, "feed_rate_mm_min": 600, "gcode": True}})
        with self.assertRaisesRegex(PathGenerationError, "SKKU_PATH_FILE"):
            await SurfacePathPlanner(Path("lab.csv")).plan(request)
        self.assertIn("Z9.985", (await SurfacePathPlanner().plan(request)).gcode)

    async def test_job_ends_with_gcode_and_without_a_unist_program(self) -> None:
        async with gcode_site() as client:
            body = await make(client, {"step_over_mm": 2.5, "lift_mm": 0})
            agents = (await client.get("/dashboard/api/agents")).json()
            refused = await client.post("/dashboard/api/workflows/TASK-G/upload")
        self.assertEqual((body["status"], list(body["tasks"])), ("completed", ["T1", "T2"]), body["errors"])
        path = body["artifacts"]["surface_path"]
        # 연습용 숫자의 이송 800은 UNIST 상한 600으로 낮아져 예시 파일과 같아집니다.
        self.assertEqual(path["gcode"], cross_hatch((0, 60), (0, 30), 2.5, 600, 0)[0])
        self.assertEqual((path["pass_count"], agents["site"]["unity_transport"], len(agents["agents"])), (26, "gcode", 3))
        # 주소와 토큰이 없으면 버튼도 없고 올리지도 않습니다.
        self.assertEqual((agents["site"]["aarb"], refused.status_code), (False, 409))

    async def test_upload_only_when_asked_and_without_showing_the_token(self) -> None:
        stored: dict[str, bytes] = {}
        listed: list[dict[str, Any]] = []

        async def put(request: Request) -> Response:
            body = await request.body()
            if request.headers["authorization"] != "Bearer secret-word":
                return JSONResponse({"error": "토큰이 틀림"}, status_code=401)
            self.assertEqual(request.headers["x-sha256"], hashlib.sha256(body).hexdigest())
            stored[request.headers["x-sha256"]] = body
            return JSONResponse({"sha256": request.headers["x-sha256"], "size": len(body)})

        async def register(request: Request) -> Response:
            listed.append(await request.json())
            return JSONResponse({"programId": "Program_1"})

        server = Starlette(routes=[Route("/api/twin/blobs", put, methods=["POST"]), Route("/api/twin/gcode", register, methods=["POST"]),
                                   Route("/api/twin/blobs/{sha}", lambda request: Response(stored[request.path_params["sha"]]))])
        port = free_port()
        async with serve(server, port):
            address = f"http://127.0.0.1:{port}"
            async with gcode_site({"aarb_url": address, "aarb_token": "secret-word"}) as client:
                gcode = (await make(client, {}))["artifacts"]["surface_path"]["gcode"]
                foreign = await client.post("/dashboard/api/workflows/TASK-G/upload", headers={"Origin": "https://unrelated.example"})
                self.assertEqual((foreign.status_code, listed), (403, []))
                sent = await client.post("/dashboard/api/workflows/TASK-G/upload")
                shown = (await client.get("/dashboard/api/snapshot")).text + (await client.get("/dashboard/api/agents")).text
            async with gcode_site({"aarb_url": address, "aarb_token": "wrong-word"}) as client:
                await make(client, {})
                refused = await client.post("/dashboard/api/workflows/TASK-G/upload")
        self.assertEqual((sent.status_code, sent.json()["program_id"], len(listed)), (200, "Program_1", 1))
        self.assertEqual((listed[0]["station"], listed[0]["file"]["name"]), ("gantry", "TASK-G.nc"))
        # 작업 번호를 적은 주석 한 줄만 더해집니다.
        self.assertEqual(stored[sent.json()["sha256"]].decode(), gcode.replace("G17\n", "G17\n(TASK-G.nc)\n"))
        self.assertIn("Program_1", shown)
        self.assertNotIn("secret-word", shown)
        self.assertEqual(refused.status_code, 502)
        self.assertIn("401", refused.json()["message"])
        self.assertNotIn("wrong-word", refused.text)

    async def test_out_of_range_and_synthetic_conditions_make_no_gcode(self) -> None:
        off, far = ({"region": {"x_min_mm": low, "x_max_mm": high, "y_min_mm": 0, "y_max_mm": 5}} for low, high in ((-30, 30), (0, 140)))
        for given, changes, reason in ((off, {}, "시편 밖"), (far, {}, "J1 한계"), ({}, {"cau": {"backend": {"type": "demo"}}}, "합성 조건")):
            with self.subTest(reason=reason):
                async with gcode_site(**changes) as client:
                    body = await make(client, given)
                self.assertEqual(body["status"], "failed")
                self.assertIn(reason, body["errors"][0]["error"])
                self.assertNotIn("surface_path", body["artifacts"])


if __name__ == "__main__":
    unittest.main()

"""한 PC의 격리된 로컬 Kafka에서만 촬영용 모의 작업을 실행하고 기록합니다."""

from __future__ import annotations

import argparse
import asyncio
from bisect import bisect_right
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack

import httpx
import yaml
from aiokafka.admin import AIOKafkaAdminClient, NewTopic

from unist.tcp_protocol import local_command


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"


def free_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind((HOST, 0))
        return [s.getsockname()[1] for s in sockets]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


async def prepare(broker, topics):
    admin = AIOKafkaAdminClient(bootstrap_servers=broker, request_timeout_ms=5000)
    try:
        await admin.start()
        cluster = await admin.describe_cluster()
        require(all(b["host"] == HOST for b in cluster["brokers"]), "로컬 전용 브로커만 사용하세요.")
        existing = set(await admin.list_topics())
        missing = [NewTopic(t, 1, 1) for t in topics if t not in existing]
        if missing:
            result = await admin.create_topics(missing)
            require(not any(code for _, code, *_ in result.topic_errors), "시험용 토픽 생성 실패")
    finally:
        await admin.close()


def shutdown(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def launch(stack, folder, output, port):
    # 실제 site.env, Kafka 주소, 세션 파일과 분리된 리허설 전용 구성입니다.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("KAFKA_", "CAU_", "SKKU_", "UNIST_", "SUPER_AGENT_"))}
    os.environ["UNIST_SESSION_DIR"] = str(folder)
    env.update(PYTHONPATH=str(ROOT / "src"), UNIST_SESSION_DIR=str(folder), PYTHONUTF8="1", NO_PROXY="*")
    broker = f"{HOST}:{port}"
    main, tcp, *agents = free_ports(5)
    name = "a2a.rehearsal"
    data = yaml.safe_load((ROOT / "config/unist_visit.yaml").read_text(encoding="utf-8"))
    data["supervisor"].update(host=HOST, port=main, record_dir=str(output))
    data["kafka"].update(bootstrap_servers=broker, reply_topic=f"{name}.supervisor.reply")
    data["unist"].update(unity_transport="tcp", unity_tcp_port=tcp, allow_machine_run=False, spindle_on_machine=False)
    data["agents"]["cau_process"]["backend"] = {"type": "demo"}
    topics = [data["kafka"]["reply_topic"]]
    for (role, agent), p in zip(data["agents"].items(), agents, strict=True):
        agent["a2a"].update(host=HOST, port=p, base_url=f"http://{HOST}:{p}")
        agent["transport"] = "http" if role == "skku_robot" else "kafka"
        if agent["transport"] == "kafka":
            agent["kafka_request_topic"] = f"{name}.{role}.request"
            topics.append(agent["kafka_request_topic"])
    asyncio.run(prepare(broker, topics))
    config = folder / "local.yaml"
    config.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    executable = sys.executable
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # venv 실행기의 자식 프로세스가 종료 후 남지 않도록 인터프리터를 직접 관리합니다.
        executable = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    processes = []
    for module in ("cau.a2a_server", "unist.agent_adapter", "skku.app", "super_agent.supervisor.app", "unist.fake_tcp"):
        args = ["--config", str(config), "--env-file", str(folder / "empty.env")]
        if module == "unist.fake_tcp":
            args = ["--port", str(tcp), "--speed", "1"]
        log = stack.enter_context((folder / (module + ".log")).open("wb"))
        process = subprocess.Popen([executable, "-m", module, *args], cwd=ROOT, env=env,
                                   stdout=log, stderr=subprocess.STDOUT)
        stack.callback(shutdown, process)
        processes.append(process)
    url = f"http://{HOST}:{main}/dashboard"
    deadline = time.monotonic() + 75
    with httpx.Client(trust_env=False, timeout=12) as http:
        while time.monotonic() < deadline:
            for process in processes:
                if process.poll() is not None:
                    module = process.args[2]
                    detail = (folder / (module + ".log")).read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError(f"{module} 실행 실패 {detail[-900:]}")
            try:
                roles = {a["id"]: a for a in http.get(url + "/api/agents").raise_for_status().json()["agents"]}
                if all(a["status"] == "online" for a in roles.values()):
                    unity = roles["unist_task"]["health"]["unity"]
                    if unity["instances"] == 1 and unity["executor"] == "fake_unity":
                        require(roles["cau_process"]["health"]["backend"] == "demo", "중앙대 데모 확인 필요")
                        require(roles["unist_task"]["health"]["machine_run_allowed"] is False, "모의 실행 전용")
                        return url, tcp
            except httpx.HTTPError:
                pass
            time.sleep(.5)
    raise TimeoutError("에이전트 연결 실패")


async def capture(page, monitor, tcp, folder, start):
    """두 창만 녹화합니다. 작업자 세션 키나 PC 바탕 화면은 가져오지 않습니다."""
    samples = []
    while time.monotonic() - start < 30:
        tick = time.monotonic()
        state = await local_command(tcp, "status")
        require(state["instances"] == 1 and state["executor"] == "fake_unity", "모의 연결을 확인하세요.")
        if state.get("job"):
            state["job"].pop("ticket", None)
        await monitor.evaluate("data => record(data)", state)
        index = len(samples)
        await asyncio.gather(*(tab.screenshot(path=str(folder / f"{name}-{index}.jpg"), type="jpeg", quality=94,
                                             timeout=5000)
                               for tab, name in ((page, "main"), (monitor, "unist"))))
        samples.append(tick - start)
        await asyncio.sleep(max(.001, tick + .08 - time.monotonic()))
    return samples


def encode(folder, output, samples):
    # 실제 캡처 시각을 기준으로 두 화면을 같은 30 fps 타임라인에 맞춥니다.
    require(len(samples) >= 100 and samples[-1] > 29, "녹화 프레임 부족")
    for name in ("main", "unist"):
        dest = output / f"{name}.mp4"
        command = ["ffmpeg", "-loglevel", "error", "-n", "-f", "image2pipe", "-framerate", "30",
                   "-vcodec", "mjpeg", "-i", "-", "-an", "-vcodec", "libx264", "-threads", "6",
                   "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dest)]
        with subprocess.Popen(command, stdin=subprocess.PIPE) as proc:
            previous = -1
            for frame in range(900):
                index = max(0, bisect_right(samples, frame / 30) - 1)
                if index != previous:
                    jpg = (folder / f"{name}-{index}.jpg").read_bytes()
                    previous = index
                proc.stdin.write(jpg)
            proc.stdin.close()
            require(proc.wait() == 0, "영상 인코딩 실패")
    print(f"Recorded {len(samples)} synchronized pairs over 30 seconds", flush=True)


async def run(page, tcp, output, objective, action, filming=False):
    await page.click("#open-settings")
    if filming:
        await asyncio.sleep(.7)
    await page.click("#load-al6061")
    await page.select_option("#cau-objective", objective)
    require([await page.input_value("#" + key) for key in ("x-min", "x-max", "y-min", "y-max", "step-over", "approach")]
            == ["-4", "4", "0", "5", "5", "10"], "시연값이 다릅니다.")
    if filming:
        await asyncio.sleep(2.6)
    await page.click("#close-settings")
    if filming:
        await asyncio.sleep(.7)
    async with page.expect_response(lambda r: r.url.endswith("/api/workflows") and r.request.method == "POST") as sent:
        await page.click("#launch")
    task = (await (await sent.value).json())["global_task_id"]
    path = output / f"{task}.json"
    deadline = time.monotonic() + 60
    seen, approved, stopped = None, False, False
    while not path.exists() and time.monotonic() < deadline:
        state = await local_command(tcp, "status")
        require(state["executor"] == "fake_unity" and state["instances"] == 1, "모의 연결을 잃었습니다.")
        job = state.get("job")
        if job:
            require(job["global_task_id"] == task and job["request_id"] == f"REQ-EXEC-{task}", "다른 작업 감지")
            ticket = dict(ticket=job["ticket"], request_id=job["request_id"], fake_only=True)
            if job["phase"] == "waiting_approval" and not approved:
                require(job["count"] == 7 and state["pose"]["pending"] == 0 and state["pose"]["rpm"] == 0, "승인 전 상태 오류")
                require(job["feed_rate_mm_min"] == (480 if objective == "balanced" else 360), "이송속도 오류")
                if seen is None:
                    seen = time.monotonic()
                    if filming:
                        await page.locator("#cau-demo-result").evaluate("(el) => el.open = true")
                    await page.screenshot(path=str(output / f"{task}-waiting.png"))
                if time.monotonic() - seen >= (6.5 if filming else 3):
                    if filming:
                        await page.locator("#cau-demo-result").evaluate("(el) => el.open = false")
                    op = "reject" if action == "reject" else "approve"
                    require((await local_command(tcp, op, **ticket))["ok"], "모의 승인 또는 거절 실패")
                    approved = True
            if job["phase"] == "running" and action == "stop" and not stopped and state["pose"]["pending"] > 0:
                require((await local_command(tcp, "stop", **ticket))["ok"], "모의 중지 실패")
                stopped = True
        await asyncio.sleep(.08)
    require(path.exists(), "작업 기록 없음")
    await page.wait_for_selector("#launch:enabled")
    await asyncio.sleep(.4)
    await page.screenshot(path=str(output / f"{task}-final.png"))
    record = json.loads(path.read_text(encoding="utf-8"))
    artifacts = record["workflow"]["state"]["artifacts"]
    end, plan = artifacts["task_result"], artifacts["surface_path"]
    require(seen and approved and end["global_task_id"] == task and plan["path_id"] == end["path_id"], "작업 번호 불일치")
    require(end["executor"] == "fake_unity" and end["machine_motion"] == "none", "모의 실행기 확인 필요")
    require(artifacts["process_plan"]["cau_report"]["metadata"]["selected"] == ("B" if objective == "balanced" else "A"),
            "중앙대 후보가 다릅니다.")
    if action == "reject":
        require(end["status"] == "rejected_by_operator" and not end["trace"] and end["stop_confirmed"] is None,
                "거절 이후 움직임")
    else:
        require(end["stop_confirmed"] is True and end["pending_after_stop"] == 0 and abs(end["rpm_after_stop"]) <= .01,
                "정지 미확인")
        if action == "stop":
            require(stopped and end["status"] == "stopped" and not end["simulation_completed"], "중지 결과 오류")
        else:
            require(end["status"] == "completed" and end["final_error_mm"] <= .5 and end["trace"], "실행 실패")
            require("정지 판정" in await page.inner_text("#execution-facts"), "정지 판정 표시 누락")
    print(task, objective, action, end["status"], "PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=29092, help="127.0.0.1 격리 시험 Kafka의 포트")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="정상 3회, 거절, 중지, 품질 우선")
    mode.add_argument("--capture", action="store_true", help="대시보드와 모의 실행기 두 창을 30초씩 녹화합니다.")
    parser.add_argument("--browser", default="chrome", choices=["chrome", "msedge"])
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=output) as directory, ExitStack() as stack:
        url, tcp = launch(stack, Path(directory), output, args.port)
        samples = asyncio.run(record(args, output, url, tcp, Path(directory)))
        stack.close()
        if samples:
            encode(Path(directory), output, samples)


async def record(args, output, url, tcp, folder):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel=args.browser)
        page = await browser.new_page(viewport={"width": 1920, "height": 1080})
        page.on("pageerror", lambda error: print(error, flush=True))
        await page.goto(url + ("?presentation=1" if args.capture else ""))
        await page.wait_for_function("document.getElementById('load-al6061').hidden === false")
        await page.click("#visit-check")
        await page.wait_for_selector("#visit-download:enabled")
        await page.screenshot(path=str(output / "preflight.png"))
        async with page.expect_download() as download:
            await page.click("#visit-download")
        health = output / "preflight.json"
        await (await download.value).save_as(health)
        report = json.loads(health.read_text(encoding="utf-8"))
        require(report["topics_ready"] and report["round_trip"] and not report["unity_ready"]
                and report["agents"]["unist_task"]["idle"], "모의 실행기 촬영 전 점검 실패")
        await page.click("#visit-close")
        if args.capture:
            monitor = await browser.new_page(viewport={"width": 1920, "height": 1080})
            await monitor.goto(Path(__file__).with_name("visit_monitor.html").resolve().as_uri())
            await page.evaluate("""() => {
              const span = document.createElement("span");
              span.textContent="로컬 Kafka  /  TCP 모의 실행  /  자동 승인";
              span.style="color:#96570d;font-size:16px;font-weight:bold";
              document.querySelector(".film-banner").append(span);
              document.querySelector("#film-mode").hidden=true;
            }""")
            async with asyncio.TaskGroup() as group:
                recording = group.create_task(capture(page, monitor, tcp, folder, time.monotonic()))
                await asyncio.sleep(2)
                await run(page, tcp, output, "balanced", "finish", filming=True)
                require(not recording.done(), "30초 이내에 정지 결과가 도착하지 않았습니다.")
            await browser.close()
            return recording.result()
        cases = [("balanced", "finish")]
        if args.full:
            cases = cases * 3 + [("balanced", "reject"), ("balanced", "stop"), ("quality", "finish")]
        for objective, action in cases:
            await run(page, tcp, output, objective, action)
        await browser.close()


if __name__ == "__main__":
    main()

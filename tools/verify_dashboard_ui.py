"""웹 브라우저에서 단일 화면, 서버별 대화 방식, 통신 기록, 3D, 모바일을 확인합니다.

CAU 및 UNIST는 메모리에서 응답합니다. 외부 모델과 AWS를 호출하지 않습니다.
"""

import asyncio
import tempfile
from pathlib import Path

from playwright.async_api import Page, async_playwright

from agent_shared.config import load_config
from skku.app import create_skku_app
from super_agent.supervisor.app import create_supervisor_app
from tests.site_support import free_port, serve
from tests.test_kafka_transport import mixed_site
from tests.test_work import CAU
from unist.receive import Receiver


async def send(page: Page, text: str) -> None:
    await page.fill("#draft", text)
    await page.click("#send")


async def leave_dashboard(page: Page) -> None:
    # 다음 테스트 서버로 넘어가기 전에 이벤트 스트림과 진행 중인 조회 연결을 정리합니다.
    await page.evaluate("() => stream?.close()")
    await page.goto("about:blank", wait_until="networkidle")


async def verify_remote_view(page: Page, screenshots: Path | None = None) -> None:
    async with mixed_site(supervisor_mode="scenario") as client:
        url = str(client.base_url).rstrip("/")
        await page.goto(url + "/dashboard")
        await page.wait_for_selector("#site-mode[data-remote=true]", state="attached")
        assert await page.get_attribute("body", "data-supervisor-mode") == "scenario"
        assert await page.locator("#modes, [data-mode]").count() == 0
        assert (await client.post("/dashboard/api/work")).status_code == 404
        await page.wait_for_selector("#steps li.active")
        assert not await page.is_visible("#approval-note")
        assert not await page.is_visible(".compose-area > p")
        assert await page.input_value("#workflow-mode") == "process_path_execution"
        for role in ("supervisor", "cau_process", "skku_robot", "unist_task"):
            assert await page.is_visible("#agent-" + role)
        assert not await page.is_visible("#error-banner")
        assert await page.is_visible("#composer") and await page.is_visible("#topology")
        await page.click("#settings-open")
        await page.click("#direct-open")
        await page.click("#open-settings")
        await page.click("#close-settings")
        await page.click("#launch")
        await page.wait_for_function("document.getElementById('execution-status').innerText.includes('완료')")
        await page.click('[data-tab="artifacts"]')
        assert await page.inner_text("#payload")
        await page.click("#settings-open")
        await page.click("#direct-open")
        await page.click('[data-chat="history"]')
        await page.wait_for_selector("#chat-log .chat-reply:nth-child(3)")
        await page.click('[data-chat="live"]')

        # 브라우저 음성 인식 대역은 발화 내용을 채우기만 하고 전송하지 않습니다.
        await page.click("#mic")
        await page.wait_for_function("document.getElementById('draft').value === '음성 입력 확인'")
        assert await page.inner_text("#count") == "0 / 6"
        for step in range(1, 6):
            prompt = ["AL6061 가공 조건을 추천해 줘", "표면 거칠기를 조정해 줘", "최종 조건을 골라 줘",
                      "줄 간격 5 mm로 계산해 줘", "간격을 3 mm로 바꿔 줘"][step - 1]
            await send(page, prompt)
            await page.wait_for_function("count => document.getElementById('count').innerText === count",
                                         arg=f"{step} / 6")
            assert await page.locator("#messages .chat-user p").last.inner_text() == prompt
        assert await page.input_value("#spacing") == "3"
        assert await page.is_visible("#approval-note")
        if screenshots:
            await page.screenshot(path=screenshots / "scenario.png")

        await page.wait_for_function("document.getElementById('count').textContent === '5 / 6'")
        await send(page, "최종 경로를 트윈에서 실행해 줘")
        await page.wait_for_selector("#finished")
        await page.reload()
        await page.wait_for_selector("#finished")
        assert await page.locator("#messages .chat-byline strong").all_text_contents() == ["중앙대학교"]*3 + ["성균관대학교"]*2 + ["UNIST"]
        await page.locator("#messages .chat-step").nth(1).click()
        assert (await page.input_value("#run-select")).endswith("-2")
        await page.goto(url + "/dashboard/work?mode=autonomous")
        await page.wait_for_selector("#finished")
        await leave_dashboard(page)

    async with mixed_site() as client:
        url = str(client.base_url).rstrip("/")
        assert (await client.post("/client/api/sessions")).status_code == 404
        await page.goto(url + "/client?mode=scenario")
        assert await page.get_attribute("body", "data-supervisor-mode") == "autonomous"
        await page.wait_for_selector("#site-mode[data-remote=true]", state="attached")
        await page.wait_for_function("Array.from(document.images).every(img => img.complete && img.naturalWidth)")
        assert await page.locator('#topology .station img[src^="/dashboard/assets/icon/"]').count() == 4
        assert await page.locator("#modes, [data-mode]").count() == 0
        left, chat = await page.locator(".content").bounding_box(), await page.locator("#chat-panel").bounding_box()
        assert abs(left["width"] / chat["width"] - 1.5) < 0.01
        await page.evaluate("""() => {
            window.signals = [];
            new MutationObserver(changes => changes.forEach(m => {
                if (m.target.dataset.direction) window.signals.push(m.target.id + ":" + m.target.dataset.direction)
            })).observe(document.getElementById('links'), {attributes:true,subtree:true,attributeFilter:['data-direction']});
        }""")
        await page.wait_for_selector('#workspace-nav')
        assert await page.locator("#examples button").all_text_contents() == [
            "판재에 깊이 0.1 mm로 슬롯을 만들고 싶어요", "2 mm 엔드밀로 깊이 0.1 mm 슬롯 4개 만들어 줘"]
        # 진행 문구가 있는 동안에도 상태는 working입니다. 비어 있을 때만 대기 점이 보입니다.
        assert await page.evaluate("""() => {
            const reply = (text, status="working") => chatReply({agent:"unist_task", status, text});
            const blank = reply(""), progress = reply("파일을 받았습니다."), done = reply("확인했습니다.", "completed");
            return blank.querySelectorAll(".chat-wait i").length === 3 &&
                [progress, done].every(r => !r.querySelector(".chat-wait") && !r.classList.contains("chat-error")) &&
                progress.querySelector(".chat-bubble").textContent === "파일을 받았습니다.";
        }""")
        await send(page, "6 mm 엔드밀로 슬롯 3개, 깊이 1 mm")
        await page.wait_for_function("!document.getElementById('draft').disabled && document.getElementById('messages').textContent.includes('가공 경로')")
        assert not await page.is_visible("#player")
        assert not await page.locator("#messages .chat-wait").count()
        await send(page, "네, 좌우로 해 주세요")
        await page.wait_for_selector("#player")
        await page.wait_for_function("document.getElementById('review-state').innerText.includes('검토 완료')")
        assert await page.is_visible("#mill-host canvas")
        assert not await page.is_visible(".compose-area > p")
        assert await page.locator("#messages .talk").count() == 2
        assert await page.locator("#messages .talk .from-agency").count() == 2
        assert "슬롯 3개" in await page.locator("#messages .talk").last.locator(".chat-bubble").first.inner_text()
        assert "슬롯 3개" in await page.inner_text("#mill-heading")
        assert await page.get_attribute('[data-look="로봇"]', "aria-pressed") == "true"
        assert await page.is_visible("#cut-detail")
        await page.click('[data-look="전체"]')
        await page.click("#cut-detail")
        assert await page.get_attribute('[data-look="기본"]', "aria-pressed") == "true"
        assert not await page.is_visible("#cut-detail")
        await page.click('[data-look="위"]')
        await page.click('[data-look="기본"]')
        await page.click('[data-layer="sizes"]')
        assert await page.get_attribute('[data-layer="sizes"]','aria-pressed') == "true"
        await page.click('[data-layer="sizes"]')
        await page.click("#play")
        await page.locator("#seek").evaluate("(e) => { e.value=700; e.dispatchEvent(new Event('input')) }")
        assert not await page.is_visible("#reference-note")
        await page.click("#unist-reference")
        assert await page.is_visible("#reference-note")
        assert await page.input_value("#seek") == "700"
        await page.click("#unist-reference")
        assert not await page.is_visible("#reference-note")
        if screenshots:
            await page.wait_for_timeout(750)
            await page.screenshot(path=screenshots / "work.png")
        await page.wait_for_function("signals.some(s => s.startsWith('edge-skku:'))")
        await page.wait_for_function("Array.from(document.querySelectorAll('#links g')).every(el => !el.dataset.direction)")
        await page.click("#expand")
        assert not await page.is_visible("#topology")
        await page.keyboard.press("Escape")
        await page.wait_for_selector("#topology")
        await page.click('[data-view="params"]')
        assert "엔드밀" in await page.inner_text("#param-rows")
        await page.click('[data-view="code"]')
        assert "G01" in await page.inner_text("#slot-code")
        assert "Z-" not in await page.inner_text("#slot-code")
        await page.select_option("#file-kind", "real")
        assert "Z-" in await page.inner_text("#slot-code")
        assert await page.is_disabled("#send-file")
        await send(page, "두 개로 바꿔줘")
        await page.wait_for_function("document.getElementById('mill-heading').textContent.includes('슬롯 2개')")
        await page.wait_for_function("!document.getElementById('draft').disabled")
        assert await page.locator("#messages .chat-step").count() == 3
        await page.click("#messages .chat-step")
        assert await page.is_visible(".timeline-panel")
        assert await page.get_attribute("#follow-live", "aria-pressed") == "false"
        await page.click('[data-chat="history"]')
        await page.wait_for_selector("#chat-log .chat-entry:nth-child(3)")
        assert await page.locator("#chat-log .chat-user:visible").count() == 3
        await page.click("#chat-resume")
        await page.goto(url + "/dashboard/work")
        await page.wait_for_function("document.getElementById('mill-heading').textContent.includes('슬롯 2개')")
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.wait_for_selector("#chat-panel", state="hidden")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.click("#chat-toggle")
        await page.wait_for_selector("#chat-panel:modal")
        assert await page.is_visible("#composer")
        assert await page.locator("#conversation").evaluate("e => e.scrollHeight - e.clientHeight - e.scrollTop < 2")
        await page.keyboard.press("Escape")
        await page.wait_for_selector("#chat-panel", state="hidden")
        await page.set_viewport_size({"width": 1366, "height": 768})
        await page.click("#new")
        await page.click('#restart [value="reset"]')
        await page.wait_for_selector("#welcome")
        await page.goto(url + "/client")
        await page.wait_for_selector("#welcome")
        assert await page.is_visible("#workspace-nav")
        assert not await page.is_visible("#error-banner")
        await leave_dashboard(page)


async def verify_transfer(page: Page) -> None:
    def answer(**kwargs):
        return {"answer": "조건 확정", "result": CAU}

    finish = asyncio.Event()

    async def wait_for_progress(message, file):
        await asyncio.wait_for(finish.wait(), timeout=20)
        return f"{file.name}을 저장했습니다. 장비는 실행하지 않았습니다."

    with tempfile.TemporaryDirectory() as tmp:
        receiver = Receiver("ui-test", Path(tmp), work=wait_for_progress)
        async with mixed_site(cau_ask=answer, receiver=receiver, token="ui-test") as client:
            await page.goto(str(client.base_url).rstrip("/") + "/dashboard")
            await page.wait_for_selector("#workspace-nav")
            await page.locator("#examples button").first.click()
            await page.click("#send")
            await page.wait_for_function("!document.getElementById('draft').disabled && document.getElementById('messages').textContent.includes('가공 경로')")
            assert "몇 개" in await page.inner_text("#messages")
            assert not await page.locator("#messages .chat-wait").count()
            assert not await page.is_visible("#player")
            await send(page, "네, 슬롯 2개 좌우로")
            await page.wait_for_function("document.getElementById('review-state').innerText === '검토 완료'")
            assert "0.1 mm" in await page.inner_text("#mill-heading")
            assert not await page.locator("#messages .chat-wait").count()

            await send(page, "UNIST에 보내 줘")
            await page.wait_for_selector("#file-confirm[open]")
            assert "-test.nc" in await page.inner_text("#file-summary")
            assert "슬롯 2개" in await page.inner_text("#file-summary")
            assert "현장 작업자" in await page.inner_text("#file-message")
            await page.click('#file-confirm [value="cancel"]')
            await page.wait_for_function("!document.getElementById('draft').disabled")
            await page.reload()
            await page.wait_for_function("document.getElementById('review-state').innerText === '검토 완료'")
            await page.click('[data-view="code"]')
            assert not await page.is_visible("#file-confirm")
            assert not list(receiver.folder.rglob("*.nc"))
            await page.click("#send-file")
            await page.wait_for_selector("#file-confirm[open]")
            original = await page.text_content("#slot-code")
            assert not list(receiver.folder.rglob("*.nc")) and "Z-" not in original
            await page.click('#file-confirm [value="yes"]')
            progress = page.locator("#messages .chat-bubble").filter(has_text="작업 요청과 파일을 받았습니다.")
            await progress.wait_for(timeout=15000)
            assert not await progress.locator(".chat-wait").count()
            finish.set()
            await page.wait_for_function("document.getElementById('messages').textContent.includes('장비는 실행하지 않았습니다')")
            assert not await page.locator("#messages .chat-wait").count()
            file, = receiver.folder.rglob("*.nc")
            assert file.read_bytes() == original.encode()
            assert await page.is_disabled("#send-file")
            await page.select_option("#file-kind", "real")
            await page.click("#send-file")
            await page.wait_for_selector("#file-confirm[open]")
            assert "가공용" in await page.inner_text("#file-title")
            assert "6,000 rpm" in await page.inner_text("#file-message")
            await page.click('#file-confirm [value="cancel"]')
            await page.wait_for_function("!document.getElementById('draft').disabled")
            assert len(list(receiver.folder.rglob("*.nc"))) == 1
            await leave_dashboard(page)


async def verify_local_view(page: Page) -> None:
    config = load_config("config/agents.yaml", "site.env.example", site_mode="local")
    config.supervisor.record_dir = None
    skku = config.require_agent("skku_robot")
    skku.a2a.port = free_port()
    skku.a2a.base_url = f"http://127.0.0.1:{skku.a2a.port}"
    port = free_port()
    async with serve(create_skku_app(skku), skku.a2a.port), serve(create_supervisor_app(config), port):
        await page.goto(f"http://127.0.0.1:{port}/dashboard")
        await page.wait_for_function("document.querySelectorAll('#agent-health li').length === 2")
        await page.wait_for_selector("#workspace-nav")
        assert await page.is_visible("#chat-panel")
        await page.click("#examples button")
        await page.click("#send")
        await page.wait_for_selector("#player")
        for name in ("cau_process", "unist_task"):
            assert await page.is_visible("#agent-" + name)
            assert await page.is_disabled("#agent-" + name)
        assert await page.is_enabled("#agent-skku_robot")
        assert await page.is_visible("#agent-skku_robot")
        assert not await page.is_visible("#error-banner")
        await leave_dashboard(page)


async def main(screenshots: Path | None = None) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True, args=["--enable-unsafe-swiftshader"])
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 960}, locale="ko-KR")
            page = await context.new_page()
            page.set_default_timeout(30000)
            errors = []
            page.on("pageerror", errors.append)
            await page.add_init_script("""window.SpeechRecognition=class {
                start(){ this.onresult({results:[[{transcript:"음성 입력 확인"}]]}); this.onend() }
                stop(){ this.onend() }
            }""")
            await verify_remote_view(page, screenshots)
            await verify_transfer(page)
            await verify_local_view(page)
            assert not errors, errors
            print("OK: unified workspace, speech input, 6 steps, slot milling, 3D, G-code, chat, mobile, UNIST confirmation, local SKKU")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())

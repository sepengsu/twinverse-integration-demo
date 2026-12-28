"""브로커에 연결하지 않고 두 실행 모드의 대시보드와 6단계 Client를 확인합니다."""

import asyncio

from playwright.async_api import Page, async_playwright

from agent_shared.config import load_config
from skku.app import create_skku_app
from super_agent.supervisor.app import create_supervisor_app
from tests.site_support import free_port, serve
from tests.test_kafka_transport import mixed_site


async def verify_remote_view(page: Page) -> None:
    async with mixed_site() as client:
        url = str(client.base_url).rstrip("/")
        await page.goto(url + "/dashboard")
        await page.wait_for_selector("#site-mode")
        assert await page.input_value("#workflow-mode") == "process_path_execution"
        for role in ("supervisor", "cau_process", "skku_robot", "unist_task"):
            assert await page.is_visible("#agent-" + role)
        assert not await page.is_visible("#error-banner")
        await page.click("#open-settings")
        await page.click("#close-settings")
        await page.click("#launch")
        await page.wait_for_function("document.getElementById('execution-status').innerText.includes('완료')")
        await page.click('[data-tab="artifacts"]')
        assert await page.inner_text("#payload")
        assert await page.locator("#chat-log .chat-reply").count() == 3
        await page.click("#chat-resume")

        # 대시보드를 열어 둔 상태에서 다른 탭의 Client 입력을 실시간으로 확인합니다.
        chat = await page.context.new_page()
        try:
            await chat.goto(url + "/client")
            await chat.wait_for_selector("#steps li.active")
            for step in range(1, 7):
                prompt = f"작업 요청 <{step}>"
                await chat.fill("#draft", prompt)
                await chat.click("#send")
                await chat.wait_for_function("count => document.getElementById('count').innerText === count",
                                             arg=f"{step} / 6")
                await page.wait_for_function("""n => document.querySelectorAll('.chat-entry').length === n
                    && !document.querySelector('.chat-wait')""", arg=step)
                assert await page.locator(".chat-user p").last.inner_text() == prompt
                assert await page.locator(".chat-reply .chat-bubble").last.text_content() == \
                    await chat.locator(".reply").last.text_content()
            await chat.reload()
            await chat.wait_for_selector("#finished")
        finally:
            await chat.close()
        assert await page.locator(".chat-byline strong").all_text_contents() == ["중앙대"]*3 + ["성균관대"]*2 + ["UNIST"]
        assert await page.locator("#chat-select option").count() == 2
        await page.locator(".chat-step").nth(1).click()
        assert (await page.input_value("#run-select")).endswith("-2")
        assert await page.get_attribute("#follow-live", "aria-pressed") == "false"
        await page.click("#chat-resume")
        assert (await page.input_value("#run-select")).endswith("-6")
        await page.reload()
        await page.wait_for_function("document.getElementById('stat-runs').innerText === '7'")
        assert await page.locator(".chat-entry").count() == 6
        assert not await page.is_visible("#error-banner")

        await page.set_viewport_size({"width": 390, "height": 844})
        await page.wait_for_selector("#chat-panel", state="hidden")
        await page.click("#chat-toggle")
        await page.wait_for_selector("#chat-panel:modal")
        await page.select_option("#chat-select", index=1)
        assert await page.is_visible("#chat-panel") and await page.locator(".chat-reply").count() == 3
        await page.keyboard.press("Escape")
        await page.wait_for_selector("#chat-panel", state="hidden")
        await page.set_viewport_size({"width": 1440, "height": 960})
        await page.goto("about:blank")


async def verify_local_view(page: Page) -> None:
    config = load_config("config/agents.yaml", "site.env.example", site_mode="local")
    skku = config.require_agent("skku_robot")
    skku.a2a.port = free_port()
    skku.a2a.base_url = f"http://127.0.0.1:{skku.a2a.port}"
    port = free_port()
    async with serve(create_skku_app(skku), skku.a2a.port), serve(create_supervisor_app(config), port):
        await page.goto(f"http://127.0.0.1:{port}/dashboard")
        await page.wait_for_function("document.getElementById('stat-agents').innerText === '2'")
        await page.wait_for_selector("#chat-empty")
        await page.click("#chat-close")
        assert not await page.is_visible("#chat-panel")
        await page.click("#chat-toggle")
        assert await page.is_visible("#chat-empty")
        assert not await page.is_visible("#agent-cau_process")
        assert not await page.is_visible("#agent-unist_task")
        assert await page.is_visible("#agent-skku_robot")
        assert not await page.is_visible("#error-banner")
        await page.goto("about:blank")


async def main() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 960}, locale="ko-KR")
            page = await context.new_page()
            errors = []
            context.on("page", lambda tab: tab.on("pageerror", errors.append))
            page.on("pageerror", errors.append)
            await verify_remote_view(page)
            await verify_local_view(page)
            assert not errors, errors
            print("OK: dashboard, live chat, six client turns, mobile, SKKU-only mode")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())

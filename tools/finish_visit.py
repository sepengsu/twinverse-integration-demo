"""같은 모의 실행에서 동시 녹화한 main.mp4와 unist.mp4로 리허설 검토본을 만듭니다."""

import argparse
import html
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright


STYLE = """
<style>
*{box-sizing:border-box}body{margin:0;color:#f6faff;font-family:'Malgun Gothic',sans-serif}
aside{position:fixed;bottom:0;width:100%;padding:26px 68px 32px;background:#091d2c;border-top:5px solid #42debc}
aside.final{bottom:auto;top:0;padding-top:40px;border-top:none;border-bottom:5px solid #42debc}
footer{position:fixed;bottom:0;right:0;width:580px;padding:25px 73px 30px 0;text-align:right;
  font:600 26px 'Malgun Gothic';color:#77eacb;background:#091926}
div{display:flex;align-items:center;gap:26px;font:600 26px 'Malgun Gothic';color:#77eacb}
em{font:600 26px Consolas;color:#cedfeb;margin-left:auto}
h1{font-size:42px;letter-spacing:-1.2px;line-height:1.3;margin:10px 0 0}
section{height:100vh;background:linear-gradient(112deg,#091c2bfa 26%,#0b293edb);padding:275px 132px}
section div{font-size:32px;letter-spacing:.5px}section h1{font-size:90px;letter-spacing:-4px;margin:40px 0 30px}
p{font-size:37px;color:#cde4f1;margin-top:10px}b{font:600 30px Consolas;color:#a4c4d7}
i{display:block;background:#4de1bc;width:95px;height:7px;margin:80px 0 28px}
</style>
"""


def captions(folder, temp, channel):
    records = list(folder.glob("TASK-*.json"))
    if len(records) != 1:
        raise ValueError("동일한 녹화의 작업 기록 한 개가 필요합니다.")
    data = json.loads(records[0].read_text(encoding="utf-8"))["workflow"]
    a = data["state"]["artifacts"]
    r, path = a["task_result"], a["surface_path"]
    meta = a["process_plan"]["cau_report"]["metadata"]
    task = data["global_task_id"]
    if not (data["status"] == "completed" and r["global_task_id"] == task and r["path_id"] == path["path_id"]
            and r["executor"] == "fake_unity" and r["operator_approved"] and r["machine_motion"] == "none"
            and r["stop_confirmed"] is True and r["pending_after_stop"] == 0 and abs(r["rpm_after_stop"]) <= .01
            and meta["demo"] and meta["material"] == "AL6061" and meta["objective"] == "balanced"
            and r["final_error_mm"] <= .5 and len(path["targets"]) == 7):
        raise ValueError("기준 시나리오와 실행 결과를 확인하세요.")
    task, selected = html.escape(task), html.escape(meta["selected"])
    cards = [
        f"""<section><div>UNIST &nbsp; / &nbsp; 1일차 리허설</div><h1>갠트리 통합 데모</h1>
        <p>로컬 Kafka &nbsp; · &nbsp; 합성 가공 조건 &nbsp; · &nbsp; TCP 모의 실행 및 자동 승인</p>
        <i></i><b>{task}</b></section>""",
    ]
    for label, detail in [
        ("01 &nbsp; / &nbsp; 성균관대 Supervisor", "AL6061 시연값을 불러와 균형 기준으로 가공 조건을 요청합니다."),
        ("02 &nbsp; / &nbsp; 중앙대 조건 비교 &nbsp; → &nbsp; 성균관대 경로 생성",
         f"후보 {selected}를 선택해 {r['spindle_speed_rpm']:,.0f} rpm, {r['feed_rate_mm_min']:g} mm/min으로 7점 경로를 만듭니다."),
        ("04 &nbsp; / &nbsp; UNIST 응답 확인",
         f"최종 위치 오차 {r['final_error_mm']:.3f} mm &nbsp; · &nbsp; 대기점 {r['pending_after_stop']}개 &nbsp; · &nbsp; 정지 후 {r['rpm_after_stop']:g} rpm"),
    ]:
        position = ' class="final"' if label.startswith("04") else ''
        cards.append(f"<aside{position}><div>{label}<em>{task}</em></div><h1>{detail}</h1></aside>")
    cards.append("<footer>03 &nbsp; / &nbsp; UNIST 갠트리 모의 실행</footer>")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=channel)
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        for index, card in enumerate(cards):
            page.set_content(STYLE + card)
            page.screenshot(path=str(temp / f"{index}.png"), omit_background=True)
        browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--browser", choices=["chrome", "msedge"], default="chrome")
    args = parser.parse_args()
    folder = args.folder.resolve()
    with TemporaryDirectory(dir=folder) as directory:
        temp = Path(directory)
        captions(folder, temp, args.browser)
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-n", "-i", str(folder / "main.mp4"),
                   "-i", str(folder / "unist.mp4")]
        for i in range(5):
            command.extend(["-i", str(temp / f"{i}.png")])
        # 녹화 시작부터 30초를 유지합니다. 실행 중에는 UNIST의 전체 궤적을 보여 줍니다.
        graph = ("[0:v][1:v]overlay=enable='between(n,330,734)'[v0];"
                 "[v0][2:v]overlay=enable='lt(n,81)'[v1];"
                 "[v1][3:v]overlay=enable='between(n,81,200)'[v2];"
                 "[v2][4:v]overlay=enable='between(n,201,329)'[v3];"
                 "[v3][6:v]overlay=enable='between(n,330,734)'[v4];"
                 "[v4][5:v]overlay=enable='gte(n,735)',format=yuv420p[out]")
        subprocess.run([*command, "-filter_complex", graph, "-map", "[out]", "-an", "-vcodec", "libx264",
                        "-crf", "16", "-preset", "veryfast", "-threads", "6", "-movflags", "+faststart",
                        str(folder / "demo.mp4")], check=True)


if __name__ == "__main__":
    main()

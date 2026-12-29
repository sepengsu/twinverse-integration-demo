"""한국어 지시에서 슬롯 조건을 읽고, LLM 없이 다음에 할 일을 고릅니다.

LLM 키가 없거나 LLM이 답하지 않을 때 씁니다. 숫자가 적힌 문장만 알아듣습니다. LLM이 있을 때는 어떤 값을 사용자가 직접 말했는지 가리는 데만 씁니다.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from super_agent.supervisor.agent import Work


N = r"(?<![\d.+\-−])(?<!\d,)((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\d|[.,]\d)"
MM = r"\s*(?:mm|밀리미터|밀리|미리|파이)?\s*"
OF = r"(?:은|는|을|를|이|가|도|만)?\s*"
COUNTS = {"한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10}
# 단위를 생략한 숫자와 지원하지 않는 단위가 붙은 숫자를 구분합니다.
END = r"(?!\s*(?:[a-z/]|센티|인치))"
# 위에서부터 찾고, 찾은 글자는 지웁니다. "절입 깊이 0.2"를 슬롯 깊이로 읽지 않으려고 순서를 이렇게 둡니다.
PATTERNS = {
    "spindle_speed_rpm": (rf"{N}\s*(?:rpm|r/min|rev/min|회/분)(?![a-z/])", rf"(?:회전수|스핀들(?:\s*속도)?)\s*{OF}{N}{END}", rf"\bS\s?{N}"),
    "feed_rate_mm_min": (rf"{N}\s*mm\s*/\s*(?:min|분)(?![a-z/])", rf"이송(?:\s*속도)?\s*{OF}{N}{END}", rf"\bF\s?{N}"),
    "tool_diameter_mm": (rf"{N}{MM}(?:짜리\s*)?(?:평\s*)?(?:엔드밀|공구)", rf"(?:엔드밀|공구)\s*{OF}(?:직경|지름)?\s*{OF}{N}{MM}{END}", rf"(?:직경|지름|\bD|[φΦ∅])\s*{OF}{N}{MM}{END}"),
    "step_down_mm": (rf"(?:한\s*번에|절입(?:\s*깊이)?|패스당)\s*{OF}{N}{MM}(?:/\s*(?:pass|패스))?{END}",),
    "depth_mm": (rf"깊이\s*{OF}{N}{MM}", rf"{N}{MM}(?:깊이|깊게)"),
    "slot_width_mm": (rf"(?:폭|너비)\s*{OF}{N}{MM}", rf"{N}{MM}(?:폭|너비)"),
    "length_mm": (rf"길이\s*{OF}{N}{MM}", rf"{N}{MM}길이"),
    "pitch_mm": (rf"간격\s*{OF}{N}{MM}", rf"{N}{MM}간격"),
    "slot_count": (rf"(\d+|{'|'.join(COUNTS)})\s*(?:개|줄|군데)", r"슬롯\s*(?:수\s*)?(?:은|는|을|를)?\s*(\d+)"),
}
MATERIAL = re.compile(r"AL\s*-?\s*\d{4}(?:-T\d+)?|알루미늄(?:\s*\d{4})?|SUS\s*-?\s*\d{3}|스테인리스|티타늄|황동|구리|탄소강|강철|CFRP|탄소\s*섬유", re.I)
YES = re.compile(r"^\s*(?:네|넵|예|응|어|그래|좋아|ㅇㅇ|ㅇㅋ|오케이|ok|yes|그렇게|이 값으로)", re.I)
# 직전 검토를 유지할 수 있는 단독 파일 전송 요청만 받습니다. 변경·취소·조회는 제외합니다.
UPLOAD = re.compile(
    r"(?:(?:네|예|좋아(?:요)?|그래|그럼|오케이|ok|응)[.,!]*)*"
    r"(?:(?:이제|바로|먼저|지금|방금|그대로|마지막|이|그|현재|검토한|만든)|"
    r"(?:UNIST|유니스트|시스템|서버|AARB|파일|결과|G-?code|지코드|시험용|테스트용|가공용)(?:으로|로|에|을|를|도|부터|만)?)*"
    r"(?:올려|보내|넘겨|(?:업로드|전송|등록)(?:해)?)"
    r"(?:줘|줘요|주세요|주십시오|주실래요|줄래|주라|부탁해요|부탁합니다)?[.!?]*",
    re.I,
)

# 아무도 정하지 않았을 때 씁니다. 답할 때 임의로 정했다고 알립니다.
DEFAULTS = {"slot_count": 3, "depth_mm": 1.0}


def upload_kind(text: str) -> str | None:
    text = re.sub(r"\s+", "", text)
    if not UPLOAD.fullmatch(text) or re.search(r"(?:등록|업로드|전송|올려|보내|넘겨)\?+$", text):
        return None
    if "가공용" in text:
        return None if "시험용" in text or "테스트용" in text else "real"
    return "lifted"


def read_wishes(text: str) -> dict[str, Any]:
    """"6 mm 엔드밀로 슬롯 세 개, 깊이 1 mm" → {"tool_diameter_mm": 6, "slot_count": 3, "depth_mm": 1}"""
    found: dict[str, Any] = {}
    for key, patterns in PATTERNS.items():
        for pattern in patterns:
            if match := re.search(pattern, text, re.I):
                word = match.group(1)
                found[key] = COUNTS.get(word) or float(word.replace(",", ""))
                text = f"{text[:match.start()]} {text[match.end():]}"
                break
    if "slot_count" in found:
        found["slot_count"] = int(found["slot_count"])
    # "구멍 앞뒤로 하나씩"은 홈의 방향이 아니라 놓을 자리입니다.
    if way := re.search(r"(?<!구멍 )(?:(가로|좌우|옆으로)|(세로|앞뒤))(?!\S*\s+(?:\S+\s+)?\S*씩)", text):
        found["direction"] = "y" if way.group(1) else "x"
    return found


def next_step(work: Work, text: str) -> tuple[str, dict[str, Any]] | str:
    """다음에 부를 도구와 입력, 또는 사용자에게 할 말."""
    asked, made, sent = work.done.get("ask_cau"), work.done.get("make_gcode"), work.done.get("upload_gcode")
    if sent:
        return sent.get("error") or "확인 창에서 올리기를 누르면 UNIST로 갑니다."
    if not work.done and work.requested_upload:
        return "upload_gcode", {"real": work.requested_upload == "real"}
    if not work.done and work.plan and not read_wishes(text) and not MATERIAL.search(text) and "중앙대" not in text:
        offered, number = work.plan["suggestion"], re.search(N, text)
        if offered and (number or YES.match(text)):
            # "네"나 "90으로"는 방금 물어본 값에 대한 답입니다.
            work.wishes.update({key: float(number.group(1).replace(",", "")) for key in offered} if number else offered)
        else:
            return "바꿀 값을 숫자로 알려 주세요. 예: 슬롯 5개, 깊이 0.5 mm, 간격 15 mm"
    if work.has_cau and asked is None and (work.cau is None or "중앙대" in text or MATERIAL.search(text)):
        material = MATERIAL.search(text)
        return "ask_cau", {"question": text, "material": material.group() if material else None}
    if asked and "error" in asked:
        return f"중앙대 조건을 받지 못했습니다. {asked['error']}"
    if made is None:
        if work.cau and "answer" in work.cau:
            required = {"spindle_speed_rpm", "feed_rate_mm_min", "tool_diameter_mm"}
            if not required <= work.cau["values"].keys() | work.wishes.keys():
                return "중앙대의 글에서 조건을 확정하지 못했습니다. 회전수, 이송속도, 엔드밀 지름을 숫자로 알려 주세요."
        return "make_gcode", {**DEFAULTS, **work.wishes}
    if "error" in made:
        return f"G-code를 만들지 못했습니다. {made['error']}"
    if made["possible"]:
        return work.summary()
    fix = made["suggestion"]
    if not fix:
        return f"{made['message']}. 조건을 줄여 주세요."
    if any(key in work.wishes for key in fix):
        return f"{made['message']}. 이 값으로 진행할까요?"
    return "make_gcode", {**DEFAULTS, **work.wishes, **fix}

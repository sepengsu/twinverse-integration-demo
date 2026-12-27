"""모델 없이 처리할 수 있는 CAU 데모의 제약 문법과 대화 상태."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from cau.backend import CauBackendError
from cau.plan_b import LIMIT_LABELS, check_limit

# 단위가 생략되면 표에 적힌 단위를 사용합니다. NFKC는 µ/μ, ³/3 및 전각 문자를 통일합니다.
_METRICS = {
    "max_ra_um": (r"(?<![a-z])ra(?![a-z])|표면\s*(?:거칠기|조도)|거칠기", r"(?:μm|um|마이크로미터)"),
    "min_mrr_mm3_min": (r"(?<![a-z])mrr(?![a-z])|(?:재료\s*)?제거율", r"mm3\s*/\s*(?:min|분)"),
    "max_depth_mm": (r"절입(?:\s*깊이|\s*량)?|가공\s*깊이|depth\s*(?:of\s*cut)?", r"mm"),
    "max_chip_load_mm_tooth": (r"날\s*당\s*이송(?:량)?|칩\s*(?:부하|로드)|chip[\s_-]*load|fz", r"mm\s*/\s*(?:tooth|날)"),
    "max_feed_mm_min": (r"이송(?:\s*속도)?|feed(?:\s*rate)?", r"mm\s*/\s*(?:min|분)"),
    "max_spindle_rpm": (r"(?:스핀들|주축)(?:\s*회전수|\s*속도)?|회전수|spindle(?:\s*speed)?|rpm", r"rpm"),
}
_DEVICE = {"max_spindle_rpm", "max_feed_mm_min", "max_depth_mm", "max_chip_load_mm_tooth"}
_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+]?\.\d+"
_NAME = re.compile("|".join(f"(?P<{key}>{name})" for key, (name, _) in _METRICS.items()), re.I)
_VALUE = re.compile(
    r"\s*(?:은|는|이|가|을|를|의)?\s*(?P<op><=|>=|≤|≥|<|>|=|최대|최소|상한|하한)?"
    r"\s*(?:은|는|이|가|을|를|:)?\s*(?P<num>" + _NUMBER + r")", re.I,
)
_UPPER = {"<=", "≤", "상한", "최대", "이하", "이내"}
_LOWER = {">=", "≥", "하한", "최소", "이상"}
_RESET = re.compile(r"(?:조건|제약|제한)(?:들)?(?:을|를)?\s*(?:모두\s*)?(?:초기화|해제)|새\s*조건으로|reset\b", re.I)


def _tighten(bounds: dict[str, float], key: str, value: float) -> None:
    """동일한 요청 안에서는 더 엄격한 값이 우선합니다."""
    pick = max if key.startswith("min_") else min
    bounds[key] = pick(bounds.get(key, value), value)


def parse_limits(message: str) -> tuple[dict[str, float], str]:
    """수치 조건을 분리해서 'MRR 100 이상, 품질 우선'을 생산성 우선으로 오인하지 않습니다."""
    text = unicodedata.normalize("NFKC", message)
    bounds: dict[str, float] = {}
    remaining = []
    end = 0
    for name in _NAME.finditer(text):
        if name.start() < end:
            continue
        key = name.lastgroup
        unit = _METRICS[key][1]
        # "Ra(µm) 0.7 이하" 형식도 허용합니다.
        start = name.end()
        bracket = re.match(rf"\s*\(\s*{unit}\s*\)", text[start:], re.I)
        if bracket:
            start += bracket.end()
        number = _VALUE.match(text, start)
        if not number:
            if re.match(r"\s*(?:[<>≤≥=]|(?:상한|하한)\s*[:=]|\(?[a-zμ]+[)/].*?\d|nan\b|inf\b)", text[start:], re.I):
                raise CauBackendError(f"{LIMIT_LABELS[key]}의 숫자와 단위를 확인해 주세요.")
            continue
        value = check_limit(key, float(number["num"].replace(",", "")))
        tail = text[number.end():].lstrip()
        suffix = re.match(unit, tail, re.I)
        if suffix:
            tail = tail[suffix.end():].lstrip()
        if re.match(r"(?i)(?:[a-zμ/°%]|[.,]\d|[~–-]\s*\d|제곱|밀리|마이크로)", tail) and not _NAME.match(tail):
            raise CauBackendError(f"{LIMIT_LABELS[key]}의 단위와 숫자를 확인해 주세요.")
        qualifier = re.match(r"이하|이상|미만|초과|이내|보다", tail)
        prefix = re.search(r"(최대|최소)\s*$", text[end:name.start()])
        operators = [number["op"], qualifier[0] if qualifier else None, prefix[1] if prefix else None]
        accepted = _LOWER if key.startswith("min_") else _UPPER
        if any(op and op not in accepted for op in operators):
            direction = "이상" if key.startswith("min_") else "이하"
            raise CauBackendError(f"{LIMIT_LABELS[key]}에는 '{direction}' 조건을 사용해 주세요.")
        _tighten(bounds, key, value)
        remaining.append(text[end:name.start()])
        end = number.end()
    remaining.append(text[end:])
    return bounds, " ".join(remaining)


def _objective(text: str, previous: str) -> str:
    if re.search("균형|balanced", text, re.I):
        return "balanced"
    quality = re.search("품질|표면|거칠기|quality", text, re.I)
    production = re.search("생산성|제거율|productivity", text, re.I)
    if quality and production:
        return "balanced"
    if production or (not quality and re.search(r"\bmrr\b", text, re.I | re.ASCII)):
        return "productivity"
    if quality or re.search(r"\bra\b", text, re.I | re.ASCII):
        return "quality"
    return previous


@dataclass(frozen=True)
class Rules:
    objective: str
    user_limits: dict[str, float]
    equipment_limits: dict[str, float]
    limits: dict[str, float]
    inherited: list[str]

    def summary(self) -> str:
        return " · ".join(f"{label} {self.limits[k]:g}" for k, label in LIMIT_LABELS.items() if k in self.limits)


def resolve(goal: str, options: dict, previous: dict) -> Rules:
    reset = options.get("reset_constraints", False)
    if type(reset) is not bool:
        raise CauBackendError("reset_constraints는 true 또는 false여야 합니다.")
    reset = reset or bool(_RESET.search(goal))
    fresh, intent = parse_limits(goal)
    for key, value in options.items():
        if key in LIMIT_LABELS:
            _tighten(fresh, key, check_limit(key, value))
        elif key.startswith(("max_", "min_")):
            raise CauBackendError(f"데모가 지원하지 않는 제약입니다. {key}")
    user = {} if reset else dict(previous.get("user_limits", {}))
    inherited = sorted(user.keys() - fresh.keys())
    user.update(fresh)
    # 장비 한계는 사용자 요청이나 조건 초기화로 완화할 수 없습니다.
    equipment = {"max_spindle_rpm": 18000, "max_feed_mm_min": 600, **previous.get("equipment_limits", {})}
    device = options.get("equipment_limits", {})
    if not isinstance(device, dict):
        raise CauBackendError("equipment_limits에는 장비 한계를 객체로 지정하세요.")
    for key, value in device.items():
        if key not in _DEVICE:
            raise CauBackendError(f"데모가 지원하지 않는 장비 한계입니다. {key}")
        _tighten(equipment, key, check_limit(key, value))
    limits = dict(equipment)
    for key, value in user.items():
        _tighten(limits, key, value)
    default = "balanced" if reset else previous.get("objective", "balanced")
    objective = options.get("objective", _objective(intent, default))
    if not isinstance(objective, str) or objective not in ("quality", "balanced", "productivity"):
        raise CauBackendError("objective는 quality, balanced, productivity 중 하나여야 합니다.")
    return Rules(objective, user, equipment, limits, inherited)

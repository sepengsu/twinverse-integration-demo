"""슬롯 밀링 G-code 시험. 형식은 2026-12-29에 UNIST에서 실제로 깎은 G-code(O4001)와 비교합니다."""

from __future__ import annotations

import re
import unittest
from datetime import datetime
from typing import Any
from unittest.mock import patch

from skku.measure import read_moves
from skku.reach import GANTRY_RANGE, Specimen, side_margin
from skku.slots import LIFT, SlotPlan, SlotRequest, _look_again, plan_slots


KINDS = ({}, {"slot_width_mm": 10}, {"length_mm": 60}, {"direction": "x", "slot_count": 5}, {"slot_count": 1, "depth_mm": 0.1}, {"tool_diameter_mm": 2, "slot_count": 9})


def plan(**changes: Any) -> SlotPlan:
    return plan_slots(SlotRequest(request_id="R", global_task_id="T", input={
        "tool_diameter_mm": 6, "slot_count": 3, "depth_mm": 1, "feed_rate_mm_min": 600, "spindle_speed_rpm": 12000, **changes}))


def positions(gcode: str) -> list[tuple[float, float, float]]:
    """G-code가 차례로 가는 자리"""
    return [end for _, end in read_moves(gcode)[0]]


class SlotTests(unittest.TestCase):
    def test_empty_values_are_filled_and_the_gcode_cuts_what_was_asked(self) -> None:
        made = plan()
        self.assertTrue(made.possible, made.message)
        self.assertEqual((made.input.direction, made.input.length_mm, made.input.pitch_mm, made.input.slot_width_mm), ("y", 105, 12, 6))
        self.assertEqual(sorted(made.decided), ["direction", "length_mm", "pitch_mm", "step_down_mm"])
        self.assertEqual([made.measured[key] for key in ("slot_count", "length_mm", "depth_mm", "pitch_mm", "slot_width_mm")], [3, 105, 1, 12, 6])
        # 고정용 구멍, 옆 홈, 가장자리에 3 mm 넘게 남습니다.
        self.assertTrue(all(made.measured[key] >= 3 for key in ("nearest_hole_mm", "thinnest_wall_mm", "nearest_edge_mm")), made.measured)
        # 판 밖에서 내려가 반대쪽 밖까지 가로지릅니다.
        cut = [(start, end) for start, end in read_moves(made.gcode)[0] if start[2] < 0 and start[1] != end[1]]
        self.assertEqual({(start[1], end[1]) for start, end in cut}, {(-10, 115), (115, -10)})
        self.assertEqual((len(cut), min(z for (_, _, z), _ in cut)), (15, -1))

    def test_written_the_way_unist_reads_it(self) -> None:
        for changes in KINDS:
            made = plan(**changes)
            for text in (made.gcode, made.lifted_gcode):
                with self.subTest(changes=changes, trial=text == made.lifted_gcode):
                    lines = text.splitlines()
                    self.assertEqual((lines[:2], lines[-3:-1]), (["%", "(TWINVERSE GENERATED ABSOLUTE)"], [lines[-3], "M30"]))
                    moves, wrong = read_moves(text)
                    self.assertEqual(wrong, [])  # X는 갠트리(M62), Y는 로봇팔(M60)
                    self.assertTrue(all(sum(a != b for a, b in zip(start, end)) == 1 for start, end in moves[1:]))  # 한 번에 한 축
                    self.assertLess(text.index("M03"), text.index("Z-") if "Z-" in text else len(text))
                    self.assertGreater(text.index("M05"), text.rindex("G01"))
                    # 설명 안에서도 글자에 바로 붙은 숫자와 점은 명령으로 읽힙니다.
                    self.assertFalse([line for line in lines if line.startswith("(") and re.search(r"[^\W\d_][\d.]", line)])

    def test_moves_sideways_only_above_beside_or_inside_a_slot(self) -> None:
        for changes in KINDS:
            made = plan(**changes)
            half, tool = made.input.slot_width_mm / 2 + 1e-6, made.input.tool_diameter_mm / 2
            for (x0, y0, z0), (x1, y1, z1) in read_moves(made.gcode)[0][1:]:
                beside = y0 == y1 and not -tool < y0 < 105 + tool
                if (x0, y0) == (x1, y1) or z0 >= 1 or beside:
                    continue
                inside = any(min(a, c) - half <= x <= max(a, c) + half and min(b, d) - half <= y <= max(b, d) + half
                             for a, b, c, d in made.slots for x, y in [((x0 + x1) / 2, (y0 + y1) / 2)])
                self.assertTrue(z0 == z1 and inside, (changes, x0, y0, z0))

    def test_trial_file_is_the_same_path_lifted_above_the_specimen(self) -> None:
        made = plan(slot_count=5, depth_mm=2)
        real, trial = (read_moves(text)[0] for text in (made.gcode, made.lifted_gcode))
        self.assertTrue(all(a[:2] == b[:2] and abs(b[2] - a[2] - LIFT) < 1e-6 for (_, a), (_, b) in zip(real, trial, strict=True)))
        self.assertEqual(min(end[2] for _, end in trial), 8)

    def test_every_answer_stays_where_gantry_and_arm_can_go(self) -> None:
        for changes in KINDS:
            for x, y, _ in (end for _, end in read_moves(plan(**changes).gcode)[0]):
                self.assertTrue(-GANTRY_RANGE[0][1] <= x <= -GANTRY_RANGE[0][0], (changes, x))
                self.assertGreaterEqual(side_margin(Specimen(), y), 1, (changes, y))

    def test_wrong_gcode_is_noticed_by_reading_it_again(self) -> None:
        made = plan()
        self.assertEqual(_look_again(made.gcode, made.input)[1], [])
        text, last = made.gcode, made.gcode.index("(슬롯 3)")
        broken = {
            "한 슬롯만 덜 깊음": (text[:last] + text[last:].replace("Z-1 ", "Z-0.8 "), "깊이"),
            "슬롯 하나가 옆으로 밀림": (text.replace("X51.5", "X49.5"), "간격"),
            "슬롯 하나가 빠짐": (text[:last], "슬롯 수"),
            "끝까지 가지 않음": (text.replace("Y115", "Y80"), "슬롯 길이"),
            "올라오지 않고 옮겨 감": (text.replace("Y115 Z2", "Y60 Z-1"), "슬롯 폭"),
            "시편에 붙어 옮겨 감": (text.replace("Z10", "Z0.5"), "너무 붙어"),
            "너무 깊음": (text.replace("Z-1 ", "Z-11 "), "뚫고"),
            "구멍 위로 지나감": (text.replace("X63.5", "X75.5"), "구멍"),
            "로봇팔과 갠트리가 바뀜": (text.replace("M60", "M62"), "로봇팔 담당"),
        }
        for name, (changed, reason) in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertIn(reason, " ".join(_look_again(changed, made.input)[1]))
        # 다시 읽어 다르면 G-code를 내보내지 않습니다.
        with patch("skku.slots._text", return_value=broken["슬롯 하나가 빠짐"][0]):
            refused = plan()
        self.assertEqual((refused.possible, refused.gcode), (False, ""))
        self.assertIn("슬롯 수 요청 3, 실측 2", refused.message)

    def test_slots_can_be_put_where_asked(self) -> None:
        made = plan(slot_count=2, length_mm=40, center_x_mm=30, center_y_mm=40)
        self.assertEqual((made.measured["center_x_mm"], made.measured["center_y_mm"]), (30, 40))
        # O4001처럼 X 100과 112.5에 가로지르는 두 줄
        self.assertEqual([slot[0] for slot in plan(slot_count=2, pitch_mm=12.5, center_x_mm=106.25).slots], [100, 112.5])
        holes = plan(slot_count=1, center_x_mm=75)  # 가로지르면 고정용 구멍을 지나갑니다.
        self.assertEqual((holes.possible, list(holes.suggestion)), (False, ["center_x_mm"]))
        self.assertTrue(plan(slot_count=1, center_x_mm=75, length_mm=60).possible)  # 짧으면 구멍 사이에 들어갑니다.

    def test_impossible_requests_say_which_value_would_work(self) -> None:
        for changes, key in (({"length_mm": 120}, "length_mm"), ({"slot_count": 40}, "slot_count"), ({"pitch_mm": 5}, "pitch_mm"), ({"pitch_mm": 60}, "pitch_mm"),
                             ({"slot_width_mm": 4}, "slot_width_mm"), ({"depth_mm": 12}, "depth_mm"), ({"direction": "x", "length_mm": 140}, "length_mm")):
            made = plan(**changes)
            with self.subTest(changes=changes):
                self.assertEqual((made.possible, made.gcode, list(made.suggestion)), (False, "", [key]))
                self.assertTrue(plan(**{**changes, **made.suggestion}).possible)
        # 한 가지만 바꿔서는 안 되는 요청이나 닿지 않는 시편에는 제안하지 않습니다.
        for changes in ({"slot_count": 40, "length_mm": 140, "pitch_mm": 30}, {"specimen": {"y_mm": 900}}, {"specimen": {"x_mm": 1300}}):
            made = plan(**changes)
            self.assertEqual((made.possible, made.suggestion), (False, {}), made.message)

    def test_says_what_a_person_must_check(self) -> None:
        self.assertIn("2 mm", plan(tool_diameter_mm=2).notes[0])
        self.assertIn("바이스", plan().notes[1])
        self.assertEqual(len(plan(length_mm=60).notes), 1)  # 판 밖으로 나가지 않으면 바이스를 볼 필요가 없습니다.

    def test_a_file_alone_tells_what_it_is(self) -> None:
        # UNIST Agent는 올라온 파일만 봅니다. 시험용과 가공용을 헷갈리지 않고, 사람이 확인할 것도 파일에 있어야 합니다.
        made = plan()
        trial, real = (text.splitlines() for text in (made.lifted_gcode, made.gcode))
        self.assertEqual((trial[2], real[2]), ("O4002", "O4003"))
        self.assertTrue(trial[3].startswith("(시험용") and "꺼 둠" in trial[4] and real[3].startswith("(가공용") and "12000 rpm" in real[4])
        self.assertTrue(all(f"({note})" in text for note in made.notes for text in (trial, real)))
        self.assertTrue(made.names["lifted"].startswith("4002_slot3") and made.names["lifted"].endswith("-test.nc") and made.names["real"].startswith("4003_slot3"))
        with patch("skku.slots.datetime") as clock:  # 같은 조건으로 다시 만들어도 내용이 달라야 새로 올라온 파일로 칩니다.
            clock.now.return_value = datetime(2026, 1, 2, 3, 4, 5)
            self.assertNotEqual(plan().gcode, made.gcode)


if __name__ == "__main__":
    unittest.main()

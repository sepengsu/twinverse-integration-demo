"""슬롯 밀링 G-code 시험."""

from __future__ import annotations

import re
import unittest
from typing import Any
from unittest.mock import patch

from skku.reach import joint_margin
from skku.slots import LIFT, SlotPlan, SlotRequest, _look_again, plan_slots


def plan(**changes: Any) -> SlotPlan:
    return plan_slots(SlotRequest(request_id="R", global_task_id="T", input={
        "tool_diameter_mm": 6, "slot_count": 3, "depth_mm": 1, "feed_rate_mm_min": 600, "spindle_speed_rpm": 12000, **changes}))


def positions(text: str) -> list[tuple[float, float, float]]:
    """G-code를 UNIST처럼 읽습니다. 적지 않은 축은 앞의 값을 이어 씁니다."""
    at, found = {}, []
    for line in text.splitlines():
        if line.startswith("G01"):
            at.update({name: float(value) for name, value in re.findall(r"([XYZ])(-?[\d.]+)", line)})
            found.append((at["X"], at["Y"], at["Z"]))
    return found


class SlotTests(unittest.TestCase):
    def test_empty_values_are_filled_and_the_gcode_cuts_what_was_asked(self) -> None:
        made = plan()
        self.assertTrue(made.possible, made.message)
        self.assertEqual((made.input.direction, made.input.length_mm, made.input.pitch_mm, made.input.slot_width_mm), ("y", 60, 12, 6))
        self.assertEqual(sorted(made.decided), ["direction", "length_mm", "pitch_mm", "step_down_mm"])
        path = positions(made.gcode)
        self.assertEqual((made.measured["slot_count"], made.measured["length_mm"], made.measured["depth_mm"], made.measured["pitch_mm"]), (3, 60, 1, 12))
        cut = [point for point in path if point[2] < 0]
        self.assertEqual((min(z for *_, z in cut), len({x for x, *_ in cut})), (-1, 3))
        # 양 끝의 둥근 부분까지 60 mm이고, 시편 가장자리에 3 mm 넘게 남습니다.
        self.assertEqual(max(y for _, y, _ in cut) - min(y for _, y, _ in cut) + 6, 60)
        self.assertTrue(all(6 <= x <= 144 and 6 <= y <= 99 for x, y, _ in cut))

    def test_moves_sideways_only_above_the_specimen_or_inside_a_slot(self) -> None:
        for changes in ({}, {"slot_width_mm": 10}, {"slot_count": 9, "direction": "x"}, {"slot_count": 1}):
            made = plan(**changes)
            path = positions(made.gcode)
            with self.subTest(changes=changes):
                self.assertEqual((path[0], path[-1]), ((0, 0, 5), (0, 0, 5)))
                for (x0, y0, z0), (x1, y1, z1) in zip(path, path[1:]):
                    if (x0, y0) == (x1, y1):
                        continue
                    self.assertEqual(z0, z1)  # 비스듬히 내려가지 않습니다.
                    if z0 < 5:
                        half = (made.input.slot_width_mm - 6) / 2 + 1e-6
                        self.assertTrue(any(min(a, c) - half <= x <= max(a, c) + half and min(b, d) - half <= y <= max(b, d) + half
                                            for a, b, c, d in made.slots for x, y in [((x0 + x1) / 2, (y0 + y1) / 2)]))

    def test_trial_file_is_the_same_path_lifted_above_the_specimen(self) -> None:
        made = plan(slot_count=5, depth_mm=2)
        real, trial = positions(made.gcode), positions(made.lifted_gcode)
        self.assertTrue(all(a[:2] == b[:2] and abs(b[2] - a[2] - LIFT) < 1e-6 for a, b in zip(real, trial)))
        self.assertGreater(min(z for *_, z in trial), 0)
        for text in (made.gcode, made.lifted_gcode):
            self.assertNotIn("M62", text)
            self.assertFalse(re.search(r"\b(G00|M03|S\d)", text))

    def test_every_answer_stays_inside_the_reach_check(self) -> None:
        for changes in ({}, {"slot_count": 5}, {"slot_count": 6}, {"length_mm": 99}, {"direction": "x", "length_mm": 60}, {"tool_diameter_mm": 10}):
            made = plan(**changes)
            with self.subTest(changes=changes):
                self.assertTrue(made.possible, made.message)
                for text in (made.gcode, made.lifted_gcode):
                    for x, y, height in positions(text):  # UNIST가 알려 준 식: 공구 끝(TCP)은 날 끝보다 (0.5, 1.0, 5.8) mm 떨어져 있습니다.
                        margin, joint = joint_margin(768.9 + x + 0.5, -1.0 + y + 1.0, -502.247 + height + 5.8)
                        self.assertGreaterEqual(margin, 1, (x, y, height, joint))

    def test_wrong_gcode_is_noticed_by_reading_it_again(self) -> None:
        made = plan()
        lines = made.gcode.splitlines()
        self.assertEqual(_look_again(made.gcode, made.input)[1], [])
        broken = {
            "한 슬롯만 덜 깊음": ("\n".join(line for index, line in enumerate(lines) if index < 30 or line != "G01 Z-1. F60."), "깊이"),
            "슬롯 하나가 옆으로 밀림": (made.gcode.replace("X26.75", "X24.75"), "간격"),
            "슬롯 하나가 빠짐": (made.gcode.split("(슬롯 3)")[0], "슬롯 수"),
            "한 번 덜 감": (made.gcode.replace("Y79.5", "Y69.5", 1), "고르지 않습니다"),
            "올라오지 않고 옆으로 감": (made.gcode.replace("G01 Z5. F300.\n(슬롯 2)", "(슬롯 2)"), "슬롯 수"),
            "시편에 붙어 옆으로 감": (made.gcode.replace("Z5.", "Z0.5"), "너무 붙어"),
            "너무 깊음": (made.gcode.replace("Z-1.", "Z-11."), "뚫고"),
            "시편 밖": (made.gcode.replace("Y25.5", "Y1.5"), "시편 밖"),
        }
        for name, (text, reason) in broken.items():
            with self.subTest(name):
                self.assertNotEqual(text, made.gcode)
                self.assertIn(reason, " ".join(_look_again(text, made.input)[1]))
        # 다시 읽어 다르면 G-code를 내보내지 않습니다.
        with patch("skku.slots._text", return_value=broken["슬롯 하나가 빠짐"][0]):
            refused = plan()
        self.assertEqual((refused.possible, refused.gcode), (False, ""))
        self.assertIn("슬롯 수 요청 3, 실측 2", refused.message)

    def test_slots_can_be_put_where_asked(self) -> None:
        made = plan(slot_count=2, center_x_mm=20, center_y_mm=40)
        self.assertEqual((made.measured["center_x_mm"], made.measured["center_y_mm"]), (20, 40))
        middle = plan(center_x_mm=75, center_y_mm=52.5)  # 시편 한가운데는 로봇팔이 닿지 않습니다.
        self.assertEqual((middle.possible, list(middle.suggestion)), (False, ["center_x_mm"]))

    def test_impossible_requests_say_which_value_would_work(self) -> None:
        for changes, key in (({"length_mm": 120}, "length_mm"), ({"slot_count": 40}, "slot_count"), ({"pitch_mm": 5}, "pitch_mm"), ({"pitch_mm": 80}, "pitch_mm"),
                             ({"slot_width_mm": 4}, "slot_width_mm"), ({"depth_mm": 12}, "depth_mm"), ({"direction": "x", "length_mm": 80}, "length_mm"),
                             ({"direction": "x", "slot_count": 6, "pitch_mm": 14, "length_mm": 120}, "length_mm"), ({"slot_count": 8, "length_mm": 60}, "length_mm")):
            made = plan(**changes)
            with self.subTest(changes=changes):
                self.assertEqual((made.possible, made.gcode, list(made.suggestion)), (False, "", [key]))
                self.assertTrue(plan(**{**changes, **made.suggestion}).possible)
        # 한 가지만 바꿔서는 안 되는 요청이나 닿지 않는 시편에는 제안하지 않습니다.
        for changes in ({"slot_count": 40, "length_mm": 140, "pitch_mm": 30}, {"specimen": {"x_mm": 1300}}):
            made = plan(**changes)
            self.assertEqual((made.possible, made.suggestion), (False, {}), made.message)

    def test_other_end_mill_is_pointed_out(self) -> None:
        self.assertEqual(plan().notes, [])
        self.assertIn("10 mm", plan(tool_diameter_mm=10).notes[0])


if __name__ == "__main__":
    unittest.main()

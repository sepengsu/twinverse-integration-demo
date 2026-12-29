"""시편 사전검증 시험. 관절 각도는 UNIST Unity 프로젝트의 EvaluateRobotTarget이 답한 값과 비교합니다."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from skku import reach
from skku.reach import Specimen, arm_range, check_specimen, joint_angles, joint_margin


# 공구 기울기(도), 공구 끝의 로봇 좌표(mm), 그때 Unity가 답한 J1~J5(도)
UNITY = [
    (0, (629.4, -160.0, -546.447), (18.022, -10.670, -22.326, 4.094, -9.861)),
    (0, (669.4, -40.0, -496.447), (17.239, -2.244, -5.472, 0.214, -2.234)),
    (0, (689.4, 60.0, -546.447), (12.466, -8.817, 8.198, -1.267, -8.727)),
    (0, (729.4, -160.0, -496.447), (1.438, -0.017, -22.426, 0.006, -0.015)),
    (0, (749.4, -100.0, -496.447), (1.372, -0.015, -13.794, 0.003, -0.014)),
    (0, (769.4, -40.0, -496.447), (-0.332, -0.001, -5.473, 0.000, -0.001)),
    (0, (789.4, 80.0, -446.447), (-5.366, 7.449, 10.971, 1.425, 7.312)),
    (0, (829.4, 60.0, -446.447), (-11.678, 6.577, 8.210, 0.943, 6.509)),
    (10, (649.4, -120.0, -556.447), (15.152, -10.564, -20.429, 13.126, -6.234)),
    (10, (689.4, -60.0, -476.447), (12.267, 2.184, -12.444, 9.319, 4.248)),
    (10, (729.4, -120.0, -496.447), (2.154, 0.722, -21.003, 9.097, 4.233)),
    (10, (749.4, 80.0, -516.447), (2.779, -3.836, 7.240, 9.473, -5.005)),
    (10, (789.4, 20.0, -556.447), (-4.402, -9.487, -0.754, 10.257, -9.208)),
    (10, (829.4, 100.0, -476.447), (-11.571, 1.102, 9.791, 10.041, -0.623)),
]
SMALL = (0, 60, 0, 30)
HERE = (0.0, 0.0, 0.0)


class ReachTests(unittest.TestCase):
    def test_same_joint_angles_as_unist_unity(self) -> None:
        self.assertEqual([round(value, 6) + 0 for value in joint_angles(*reach.HOME)], [0, 0, 0, 0, 0])
        for tilt, point, expected in UNITY:
            with self.subTest(tilt=tilt, point=point):
                for mine, unity in zip(joint_angles(*point, tilt), expected):
                    self.assertAlmostEqual(mine, unity, places=2)
        self.assertIsNone(joint_angles(2000, 0, -496))

    def test_tool_touches_the_upper_left_corner_when_everything_is_zero(self) -> None:
        plate = Specimen()
        self.assertEqual([round(value, 3) + 0 for value in reach._gantry_at(plate, 0, 0, 0, "mill")], [0, 0, 0])
        # UNIST가 알려 준 반대쪽 모서리의 갠트리 위치입니다.
        self.assertEqual([round(value, 3) + 0 for value in reach._gantry_at(plate, 150, 105, 0, "mill")], [-150, 105, 0])

    def test_j1_uses_only_the_range_both_programs_allow(self) -> None:
        # 뒤로 100 mm는 J1이 17도쯤이라 Unity 씬에서는 되지만 장비 프로그램에서는 안 됩니다.
        margin, joint = joint_margin(reach.HOME[0] - 100, 0, reach.HOME[2])
        self.assertLess(margin, 0)
        self.assertEqual(joint, "J1")
        self.assertEqual(arm_range(), {"앞": 67, "뒤": 67, "왼쪽": 227, "오른쪽": 227, "위": 131, "아래": 75})

    def test_arm_machines_60_by_30_without_moving_the_gantry(self) -> None:
        for lift in (0, 10):
            report = check_specimen(area=SMALL, lift_mm=lift)
            self.assertEqual((report.verdict, report.coverage, report.area_mm), ("full", 1, list(SMALL)))
            self.assertEqual(report.gantry_mm, [[0, 0]] * 3)
            self.assertGreaterEqual(report.joint_margin_deg, 1)

    def test_whole_plate_is_partly_reachable_and_the_box_really_works(self) -> None:
        here, moved = check_specimen(gantry=HERE), check_specimen()
        self.assertEqual((here.verdict, moved.verdict, moved.blocked_by), ("partial", "partial", "J1"))
        self.assertGreater(moved.coverage, here.coverage)
        for report in (here, moved):
            again = check_specimen(area=tuple(report.area_mm), gantry=tuple(low for low, _ in report.gantry_mm))
            self.assertEqual(again.verdict, "full")
        for low, (first, last) in zip([low for low, _ in moved.gantry_mm], reach.GANTRY_RANGE):
            self.assertTrue(first <= low <= last)

    def test_area_must_stay_on_the_specimen(self) -> None:
        # 시편 가운데를 0으로 보는 범위라, 모서리가 0인 판재에서는 밖으로 나갑니다.
        for moved_by in ("arm", "gantry"):
            report = check_specimen(area=(-30, 30, -15, 15), moved_by=moved_by)
            self.assertEqual(report.verdict, "none")
            self.assertIn("밖으로", report.message)

    def test_gantry_for_x_and_arm_for_y_covers_what_was_really_cut(self) -> None:
        # 2026-12-29의 O4001은 X 0~112.5 mm, Y -10~115 mm를 다녔습니다.
        x_from, x_to, y_from, y_to = reach.axis_area(Specimen())
        self.assertTrue(x_from <= 0 and x_to >= 112.5 and y_from <= -10 and y_to >= 115)
        self.assertGreater(reach.side_margin(Specimen(), 0), reach.side_margin(Specimen(), 115))
        self.assertIsNone(reach.axis_area(Specimen(y_mm=900)))

    def test_places_out_of_reach(self) -> None:
        far = check_specimen(Specimen(x_mm=1200), SMALL)
        self.assertEqual((far.verdict, far.coverage, far.area_mm), ("none", 0, None))
        parked = check_specimen(area=SMALL, gantry=(0, 0, -5))
        self.assertEqual((parked.verdict, parked.blocked_by), ("none", "갠트리 Z"))
        # 닿는 띠가 너무 좁으면 의미 있는 가공으로 보지 않습니다.
        self.assertEqual(check_specimen(Specimen(x_mm=810), SMALL, gantry=HERE).verdict, "none")

    def test_m62_moves_the_gantry_only_within_the_allowed_range(self) -> None:
        part, full = check_specimen(area=(0, 60, 0, 60), moved_by="gantry"), check_specimen(area=(0, 30, 0, 30), moved_by="gantry", lift_mm=10)
        self.assertEqual((part.verdict, part.area_mm, part.blocked_by), ("partial", [0, 60, 0, 30], "갠트리 Y"))
        self.assertEqual((part.gantry_mm, part.coverage), ([[-60, 0], [0, 60], [0, 5]], 0.5))
        self.assertEqual((full.verdict, full.gantry_mm), ("full", [[-30, 0], [0, 30], [0, 15]]))
        self.assertEqual(check_specimen(area=(120, 150, 0, 30), moved_by="gantry").verdict, "none")
        with patch.object(reach, "GANTRY_RANGE", ((-200, 200), (-200, 200), (0, 30))):
            self.assertEqual(check_specimen(moved_by="gantry").verdict, "full")


if __name__ == "__main__":
    unittest.main()

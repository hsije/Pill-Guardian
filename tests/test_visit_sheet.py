"""visit_sheet.py 的单元测试。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import visit_sheet  # noqa: E402

SLOTS = {
    "morning": {"label": "早上", "drugs": ["硝苯地平缓释片", "盐酸二甲双胍肠溶片"]},
    "evening": {"label": "晚上", "drugs": ["阿司匹林肠溶片"]},
}
PLAN = {"硝苯地平缓释片": {"dose": "每次口服20mg，早晚各一次"},
        "盐酸二甲双胍肠溶片": {"dose": "每日3次，随餐服"},
        "阿司匹林肠溶片": {"dose": "每晚1次，饭后服"}}


class VisitSheetTest(unittest.TestCase):
    def setUp(self):
        self.ledger = [
            {"date": "2026-12-24", "slot": "morning", "drug": "硝苯地平缓释片", "time": "08:12:30"},
            {"date": "2026-12-25", "slot": "evening", "drug": "阿司匹林肠溶片", "time": "20:03:00"},
        ]
        self.logs = [
            {"time": "2026-12-25 08:00:10", "slot": "morning",
             "decision": {"state": "OK_PASS", "drug": "硝苯地平缓释片", "say": "对了"}},
            {"time": "2026-12-25 08:01:00", "slot": "morning",
             "decision": {"state": "DEJA_VU", "drug": "硝苯地平缓释片", "say": "已经吃过了"}},
            {"time": "2026-12-25 08:02:00", "slot": "morning",
             "decision": {"state": "NEED_BACK", "drug": "硝苯地平缓释片", "say": "请转背面"}},
            {"time": "2026-12-25 08:03:00", "slot": "morning",
             "decision": {"state": "EXPIRED_BLOCK", "drug": "阿司匹林肠溶片", "say": "已过期"}},
        ]

    def test_sheet_contains_sections_and_rows(self):
        md = visit_sheet.build_visit_sheet(self.ledger, self.logs, days=7,
                                           today="2026-12-25", slots=SLOTS, plan=PLAN)
        self.assertIn("就诊用药记录", md)
        self.assertIn("统计周期：2026-12-19 至 2026-12-25", md)
        self.assertIn("硝苯地平缓释片", md)
        self.assertIn("重复服药拦截", md)
        self.assertIn("过期拦截", md)
        self.assertIn("已确认服药：2 次", md)
        self.assertIn("不构成医疗建议", md)

    def test_window_excludes_old_entries(self):
        md = visit_sheet.build_visit_sheet(self.ledger, self.logs, days=1,
                                           today="2026-12-25", slots=SLOTS, plan=PLAN)
        self.assertIn("已确认服药：1 次", md)
        self.assertNotIn("2026-12-24", md)

    def test_empty_data_still_renders(self):
        md = visit_sheet.build_visit_sheet([], [], days=7, today="2026-12-25",
                                           slots=SLOTS, plan=PLAN)
        self.assertIn("没有已确认记录", md)
        self.assertIn("没有拦截/复核记录", md)


if __name__ == "__main__":
    unittest.main()

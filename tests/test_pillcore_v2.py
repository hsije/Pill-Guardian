"""v2 对 pillcore 的小修：extract_batch 不能再从 STRUCT JSON 里抓出 'production'。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import pillcore  # noqa: E402


class BatchExtractTest(unittest.TestCase):
    def test_real_batch(self):
        self.assertEqual(pillcore.extract_batch("产品批号: F33070 有效期至 2028.03"), "F33070")
        self.assertEqual(pillcore.extract_batch("批号：25102211"), "25102211")

    def test_struct_json_does_not_leak_production(self):
        raw = '{"name": "地平缓释片", "batch": "看不清", "production_date": "看不清"}'
        self.assertIsNone(pillcore.extract_batch(raw))

    def test_no_digits_is_not_a_batch(self):
        self.assertIsNone(pillcore.extract_batch("批号：production"))


if __name__ == "__main__":
    unittest.main()


class ExpiryKeywordTest(unittest.TestCase):
    def test_expiry_wins_over_production_same_line(self):
        t = "生产日期：2025.10.22 有效期至 2027.10.21"
        self.assertEqual(pillcore.extract_expiry(t), (2027, 10))

    def test_truncated_expiry_does_not_fall_back_to_production(self):
        # 真机 drug_12 的坑：有效期被读残成「2027.」→ 旧逻辑拿生产日期 2025.1 当效期 → 误报过期
        t = "产品批号：251022\n\n有效期至 2027.\n\n生产日期：2025."
        self.assertIsNone(pillcore.extract_expiry(t))

    def test_compact_dates_no_keyword_line(self):
        t = "生产日期：20251020\n\n20271019"
        self.assertEqual(pillcore.extract_expiry(t), (2027, 10))

    def test_struct_json_production_not_used(self):
        t = '"production_date": "2025-1",\n"expiry": "2027-10"'
        self.assertEqual(pillcore.extract_expiry(t), (2027, 10))
        t2 = '"production_date": "2025-1",\n"expiry": "202..."'
        self.assertIsNone(pillcore.extract_expiry(t2))

    def test_month_10_to_12_parsed_correctly(self):
        self.assertEqual(pillcore.extract_expiry("有效期至 2027年10月"), (2027, 10))
        self.assertEqual(pillcore.extract_expiry("有效期至 2028.12"), (2028, 12))

    def test_bare_date_still_accepted(self):
        self.assertEqual(pillcore.extract_expiry("2027-10"), (2027, 10))


class StructHallucinationTest(unittest.TestCase):
    def test_strip_struct_json(self):
        t = '有效期至 2027.\n{"name": "卡托普利片", "expiry": "2025.12.25"}'
        out = pillcore.strip_struct_json(t)
        self.assertIn("有效期至 2027.", out)
        self.assertNotIn("2025.12.25", out)

    def test_decide_ignores_vlm_hallucinated_dates(self):
        ocr = "产品批号：251022\n有效期至 2027.\n生产日期：2025."
        struct = '{"name": "卡托普利片", "expiry": "2025.12.25", "production_date": "2027.12.25"}'
        d = pillcore.decide(ocr, struct, expected_name=None)
        self.assertIsNone(d["expiry"])
        self.assertEqual(d["state"], "NEED_BACK")

    def test_decide_app_style_merged_text(self):
        merged = '产品批号：251022\n有效期至 2027.\n生产日期：2025.\n{"name": "卡托普利片", "expiry": "2025.12.25"}'
        d = pillcore.decide(merged, "", expected_name=None)
        self.assertIsNone(d["expiry"])
        self.assertEqual(d["state"], "NEED_BACK")

    def test_decide_uses_real_ocr_expiry(self):
        ocr = "有效期至 2027.10\n生产日期：2025.10.22"
        struct = '{"name": "卡托普利片", "expiry": "2027.10"}'
        d = pillcore.decide(ocr, struct, expected_name=None)
        self.assertEqual(d["expiry"], "2027-10")
        self.assertEqual(d["state"], "OK_PASS")

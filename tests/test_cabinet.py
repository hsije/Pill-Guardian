"""cabinet.py 的单元测试：python3 -m unittest discover -s tests -v"""
import os
import sys
import unittest
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import cabinet  # noqa: E402


class ExtractIngredientsTest(unittest.TestCase):
    def test_compound_list(self):
        text = ("【成份】本品为复方制剂，每袋含对乙酰氨基酚200毫克，"
                "马来酸氯苯那敏2毫克，咖啡因4毫克。辅料为蔗糖。")
        got = cabinet.extract_ingredients(text)
        self.assertEqual([g["name"] for g in got],
                         ["对乙酰氨基酚", "马来酸氯苯那敏", "咖啡因"])
        self.assertEqual(got[0]["dose"], "200毫克")
        # 辅料不能被当成有效成分
        self.assertNotIn("蔗糖", [g["name"] for g in got])

    def test_single_ingredient(self):
        got = cabinet.extract_ingredients("【成份】本品主要成份为硝苯地平。")
        self.assertEqual([g["name"] for g in got], ["硝苯地平"])

    def test_other_spelling_and_colon(self):
        got = cabinet.extract_ingredients("【成 份】每片含盐酸二甲双胍0.5克。")
        self.assertEqual([g["name"] for g in got], ["盐酸二甲双胍"])
        got2 = cabinet.extract_ingredients("成份：阿司匹林")
        self.assertEqual([g["name"] for g in got2], ["阿司匹林"])

    def test_stops_at_chemical_name(self):
        text = "【成份】\n阿司匹林。\n化学名称：2-（乙酰氧基）苯甲酸。\n分子式：C9H8O4"
        got = cabinet.extract_ingredients(text)
        self.assertEqual([g["name"] for g in got], ["阿司匹林"])

    def test_no_section_returns_empty(self):
        self.assertEqual(cabinet.extract_ingredients("有效期至 2028.03 产品批号 F33070"), [])

    def test_salt_normalisation(self):
        self.assertEqual(cabinet.norm_ingredient("盐酸二甲双胍"), "二甲双胍")
        self.assertEqual(cabinet.norm_ingredient("马来酸氯苯那敏"), "氯苯那敏")
        self.assertEqual(cabinet.norm_ingredient("扑热息痛"), "对乙酰氨基酚")
        self.assertEqual(cabinet.norm_ingredient("对乙酰氨基酚"), "对乙酰氨基酚")
        # 两种写法必须命中同一个 key
        self.assertEqual(cabinet.norm_ingredient("扑尔敏"), cabinet.norm_ingredient("马来酸氯苯那敏"))


class OverlapTest(unittest.TestCase):
    def records(self):
        return [
            {"name": "感冒灵颗粒", "expiry": "2028-03",
             "ingredients": [{"name": "对乙酰氨基酚", "dose": "200mg"},
                             {"name": "马来酸氯苯那敏", "dose": "2mg"}]},
            {"name": "对乙酰氨基酚片", "expiry": "2027-10",
             "ingredients": [{"name": "对乙酰氨基酚", "dose": "500mg"}]},
            {"name": "硝苯地平缓释片", "expiry": "2027-10",
             "ingredients": [{"name": "硝苯地平", "dose": "20mg"}]},
        ]

    def test_overlap_found_across_drug_names(self):
        groups = cabinet.find_overlaps(self.records())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["ingredient"], "对乙酰氨基酚")
        self.assertEqual(sorted(d["name"] for d in groups[0]["drugs"]),
                         ["对乙酰氨基酚片", "感冒灵颗粒"])

    def test_same_drug_scanned_twice_not_overlap(self):
        recs = self.records()
        recs.append(dict(recs[0]))  # 同一种药重复扫描
        groups = cabinet.find_overlaps(recs)
        self.assertEqual(len(groups), 1)

    def test_no_overlap(self):
        self.assertEqual(cabinet.find_overlaps([self.records()[2]]), [])


class AuditTest(unittest.TestCase):
    def test_expiry_buckets(self):
        recs = [
            {"name": "过期药", "expiry": "2025-06", "ingredients": [{"name": "A"}]},
            {"name": "快到期", "expiry": "2026-12", "ingredients": [{"name": "B"}]},
            {"name": "还早", "expiry": "2028-03", "ingredients": [{"name": "C"}]},
            {"name": "没读到效期", "expiry": None, "ingredients": [{"name": "D"}]},
        ]
        a = cabinet.audit(recs, today="2026-12-25")
        self.assertEqual([x["name"] for x in a["expired"]], ["过期药"])
        self.assertEqual([x["name"] for x in a["near_expiry"]], ["快到期"])
        self.assertEqual([x["name"] for x in a["missing_expiry"]], ["没读到效期"])
        self.assertTrue(a["has_risk"])

    def test_report_mentions_every_risk(self):
        recs = [
            {"name": "感冒灵颗粒", "expiry": "2028-03",
             "ingredients": [{"name": "对乙酰氨基酚", "dose": "200mg"}]},
            {"name": "对乙酰氨基酚片", "expiry": "2025-06",
             "ingredients": [{"name": "对乙酰氨基酚", "dose": "500mg"}]},
        ]
        a = cabinet.audit(recs, today="2026-12-25")
        md = cabinet.render_report(a)
        self.assertIn("家庭药箱体检报告", md)
        self.assertIn("过期", md)
        self.assertIn("成分重复", md)
        self.assertIn("感冒灵颗粒", md)
        self.assertIn("不构成医疗建议", md)

    def test_upsert_merges_by_name(self):
        recs = [{"name": "消渴丸", "expiry": None, "ingredients": []}]
        cabinet.upsert_record(recs, {"name": "消渴丸", "expiry": "2028-03",
                                      "ingredients": [{"name": "格列本脲"}]})
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["expiry"], "2028-03")


if __name__ == "__main__":
    unittest.main()


class AuditMissingFieldsTest(unittest.TestCase):
    def test_missing_expiry_still_checks_ingredients(self):
        recs = [{"name": "无有效期无成分", "expiry": None, "ingredients": []}]
        a = cabinet.audit(recs, today="2026-12-25")
        self.assertEqual([x["name"] for x in a["missing_expiry"]], ["无有效期无成分"])
        self.assertEqual(a["no_ingredients"], ["无有效期无成分"])

from unittest import TestCase

from app.domain.contracts import RECORDS, bolt, observation
from app.domain.fulfillment import decide_reprint, order_request, record_sample


def inventory(records):
    return {row["id"]: row for row in records}


class ReprintDecisionTests(TestCase):
    def setUp(self):
        self.requirement = order_request(
            {"order_no": "FB-1", "bolt_id": "BT-104", "width_cm": 145, "length_m": 15,
             "start": 600, "end": 660})

    def test_active_original_prints_claimable_original(self):
        decision = decide_reprint(self.requirement, inventory(RECORDS), 5)
        self.assertEqual((decision["bolt_id"], decision["claimable"], decision["reason"]),
                         ("BT-104", True, "original_in_stock"))
        self.assertEqual(decision["inventory_seq"], 5)

    def test_withdrawn_original_is_never_claimable_and_same_fabric_substitutes(self):
        withdrawn = [dict(row, status="withdrawn") if row["id"] == "BT-104" else row for row in RECORDS]
        decision = decide_reprint(self.requirement, inventory(withdrawn), 6)
        # 同花色（black twill）、尺寸与时段合适的 BT-101 在库，可替换；撤卷不会被写成可领
        self.assertEqual(decision["bolt_id"], "BT-101")
        self.assertTrue(decision["claimable"])
        self.assertEqual(decision["reason"], "substituted")

    def test_withdrawn_original_without_substitute_stays_unclaimable(self):
        gone = ("BT-101", "BT-104", "BT-105")  # 同花色黑斜纹在库卷全部撤完
        withdrawn = [dict(row, status="withdrawn") if row["id"] in gone else row for row in RECORDS]
        decision = decide_reprint(self.requirement, inventory(withdrawn), 7, "black", "twill")
        self.assertEqual(decision["bolt_id"], "BT-104")  # 回单仍只印一个卷号（原号）
        self.assertFalse(decision["claimable"])          # 但绝不能写成可领
        self.assertEqual(decision["reason"], "withdrawn")

    def test_substitution_requires_matching_color_and_weave(self):
        withdrawn = [dict(row, status="withdrawn") if row["id"] == "BT-104" else row for row in RECORDS]
        gold = bolt("BT-106", [observation(9, "gold", "twill", 200, 20, "stage-west")])
        decision = decide_reprint(self.requirement, inventory(withdrawn + [gold]), 8, "black", "twill")
        self.assertEqual(decision["bolt_id"], "BT-101")  # 不会换成金色 BT-106

    def test_held_bolt_is_not_a_valid_substitute(self):
        withdrawn = [dict(row, status="withdrawn") if row["id"] == "BT-104" else row for row in RECORDS]
        decision = decide_reprint(self.requirement, inventory(withdrawn), 6, "black", "twill")
        # BT-102 在 600-645 有占用，与 600-660 冲突，不能作为替换卷
        self.assertNotEqual(decision["bolt_id"], "BT-102")

    def test_order_request_validates_dimensions_and_interval(self):
        with self.assertRaises(ValueError):
            order_request({"order_no": "FB-1", "bolt_id": "BT-104", "width_cm": 10,
                           "length_m": 15, "start": 600, "end": 660})
        with self.assertRaises(ValueError):
            order_request({"order_no": "FB-1", "bolt_id": "BT-104", "width_cm": 145,
                           "length_m": 15, "start": 700, "end": 660})
        with self.assertRaises(ValueError):
            order_request({"order_no": "bad id!", "bolt_id": "BT-104", "width_cm": 145,
                           "length_m": 15, "start": 600, "end": 660})


class SampleReceiptTests(TestCase):
    def test_only_originally_seen_bolt_can_be_recorded(self):
        self.assertEqual(record_sample(["BT-104"], "BT-104"), "BT-104")
        with self.assertRaises(ValueError):
            record_sample(["BT-104"], "BT-101")
        with self.assertRaises(ValueError):
            record_sample(["BT-104"], "nonsense")

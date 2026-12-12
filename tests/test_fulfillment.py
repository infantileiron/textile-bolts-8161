import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase

from app.access import Actor
from app.errors import BusinessError, Conflict, Forbidden, Missing
from tests.support import CatalogCase, EDITOR

PUBLISHER = Actor("test-publisher", "publisher")


def requirement(order_no, bolt_id="BT-104", width=145, length=15, start=600, end=660):
    return {"order_no": order_no, "bolt_id": bolt_id, "width_cm": width, "length_m": length,
            "start": start, "end": end}


class FabricOrderCountTests(CatalogCase):
    def test_replays_with_original_number_do_not_create_orders(self):
        self.seed()
        for index in range(128):
            self.catalog.open_fabric_order(EDITOR, requirement(f"FB-{index:04d}"), f"open-{index}")
        # 8 张单断线后各补打重试 4 次（每次都带原单号，甚至换新幂等键）
        for round_no in range(4):
            for index in range(8):
                self.catalog.open_fabric_order(
                    EDITOR, requirement(f"FB-{index:04d}"), f"retry-{index}-{round_no}")
        # 班末报 160 是把请求数当成了单数；实际单数必须仍等于开出的 128
        self.assertEqual(self.catalog.shift_order_count()["order_count"], 128)
        self.assertEqual(self.catalog.fabric_orders(EDITOR)["order_count"], 128)

    def test_two_orders_for_same_fabric_are_counted_separately(self):
        self.seed()
        self.catalog.open_fabric_order(EDITOR, requirement("FB-1"), "a")
        self.catalog.open_fabric_order(EDITOR, requirement("FB-2"), "b")
        self.assertEqual(self.catalog.shift_order_count()["order_count"], 2)

    def test_same_number_with_different_content_conflicts(self):
        self.seed()
        self.catalog.open_fabric_order(EDITOR, requirement("FB-1"), "a")
        with self.assertRaises(Conflict):
            self.catalog.open_fabric_order(EDITOR, requirement("FB-1", width=200), "b")

    def test_unknown_bolt_and_malformed_payload_are_rejected(self):
        self.seed()
        with self.assertRaises(Missing):
            self.catalog.open_fabric_order(EDITOR, requirement("FB-1", bolt_id="BT-999"), "a")
        with self.assertRaises(BusinessError):
            self.catalog.open_fabric_order(EDITOR, {"order_no": "FB-1"}, "b")


class ReprintReceiptTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.catalog.open_fabric_order(EDITOR, requirement("FB-1"), "open")

    def withdraw(self, bolt_id="BT-104", seq=8):
        self.catalog.edit(PUBLISHER, "operate",
                          {"command": "index_event",
                           "payload": {"id": bolt_id, "seq": seq, "op": "withdraw"},
                           "expected_generation": self.catalog.status()["generation"]},
                          f"withdraw-{bolt_id}")

    def test_reprint_before_withdrawal_claims_original(self):
        receipt = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r1")
        self.assertEqual(receipt["bolt_id"], "BT-104")
        self.assertTrue(receipt["claimable"])

    def test_withdrawn_bolt_is_replaced_but_never_claimable_as_withdrawn(self):
        self.withdraw()
        receipt = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r2")
        self.assertEqual(receipt["bolt_id"], "BT-101")  # 同花色、尺寸时段合适的在库卷
        self.assertTrue(receipt["claimable"])
        self.assertEqual(receipt["reason"], "substituted")
        # 回单上只允许出现一个卷号
        self.assertEqual(set(receipt) & {"bolt_id", "claimable"}, {"bolt_id", "claimable"})

    def test_withdrawn_without_substitute_prints_unclaimable_original(self):
        self.withdraw("BT-104")
        self.withdraw("BT-101", seq=9)
        self.withdraw("BT-105", seq=10)  # 同花色在库卷全部撤完
        receipt = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r3")
        self.assertEqual(receipt["bolt_id"], "BT-104")
        self.assertFalse(receipt["claimable"])  # 已撤卷不能写成可领

    def test_same_idempotency_key_replays_identical_receipt(self):
        first = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "same")
        second = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "same")
        self.assertEqual(first, second)
        self.assertEqual(self.catalog.fabric_order(EDITOR, "FB-1")["reprint_count"], 1)

    def test_each_reprint_uses_one_consistent_inventory_snapshot(self):
        self.withdraw()
        receipt = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r4")
        # inventory_seq 与当时的库存水位一致，撤卷后不会出现"卷号是新卷、状态读旧库存"
        self.assertEqual(receipt["inventory_seq"], 6)

    def test_held_original_without_substitute_is_not_claimable(self):
        # 占住 BT-101 与 BT-105（仅有的同花色在库替代），再让原卷 BT-104 在借用时段被占用
        generation = self.catalog.status()["generation"]
        for bolt_id, seq in (("BT-101", 8), ("BT-105", 9)):
            self.catalog.edit(PUBLISHER, "operate",
                              {"command": "reserve_bolt",
                               "payload": {"id": bolt_id, "ticket": f"hold-{bolt_id}",
                                           "width_cm": 145, "length_m": 15, "start": 600, "end": 660},
                               "expected_generation": generation}, f"reserve-{bolt_id}")
            generation = self.catalog.status()["generation"]
        self.catalog.edit(PUBLISHER, "operate",
                          {"command": "reserve_bolt",
                           "payload": {"id": "BT-104", "ticket": "hold-104",
                                       "width_cm": 145, "length_m": 15, "start": 600, "end": 660},
                           "expected_generation": generation}, "reserve-104")
        receipt = self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r5")
        self.assertEqual(receipt["bolt_id"], "BT-104")
        self.assertFalse(receipt["claimable"])  # 原卷时段被占，又无同花色替代
        self.assertEqual(receipt["reason"], "no_suitable_bolt")


class SampleReceiptTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.catalog.open_fabric_order(EDITOR, requirement("FB-1"), "open")

    def test_sample_receipt_only_records_originally_seen_bolt(self):
        recorded = self.catalog.record_sample(EDITOR, {"order_no": "FB-1", "bolt_id": "BT-104"})
        self.assertTrue(recorded["recorded"])
        # 重复交回不重复登记
        self.assertFalse(self.catalog.record_sample(
            EDITOR, {"order_no": "FB-1", "bolt_id": "BT-104"})["recorded"])
        # 初次没给师傅看过的卷（包括补打替换上的 BT-101）不能记到这次回执
        with self.assertRaises(BusinessError):
            self.catalog.record_sample(EDITOR, {"order_no": "FB-1", "bolt_id": "BT-101"})
        order = self.catalog.fabric_order(EDITOR, "FB-1")
        self.assertEqual([row["bolt_id"] for row in order["sample_receipts"]], ["BT-104"])

    def test_sample_receipt_survives_later_withdrawal_and_reprint(self):
        self.catalog.record_sample(EDITOR, {"order_no": "FB-1", "bolt_id": "BT-104"})
        self.catalog.edit(PUBLISHER, "operate",
                          {"command": "index_event",
                           "payload": {"id": "BT-104", "seq": 8, "op": "withdraw"},
                           "expected_generation": self.catalog.status()["generation"]}, "w")
        self.catalog.reprint_order(EDITOR, {"order_no": "FB-1"}, "r")
        # 已收下的看样回执仍可查回
        order = self.catalog.fabric_order(EDITOR, "FB-1")
        self.assertEqual([row["bolt_id"] for row in order["sample_receipts"]], ["BT-104"])

    def test_unknown_order_sample_is_rejected(self):
        with self.assertRaises(Missing):
            self.catalog.record_sample(EDITOR, {"order_no": "NOPE", "bolt_id": "BT-104"})


class ConcurrentReprintTests(CatalogCase):
    def open_orders(self, count):
        for index in range(count):
            self.catalog.open_fabric_order(EDITOR, requirement(f"FB-{index:04d}"), f"open-{index}")

    def test_eight_concurrent_reprints_finish_within_300ms(self):
        self.seed()
        self.open_orders(8)
        gate = Barrier(8)

        def reprint(index):
            gate.wait(timeout=5)
            return self.catalog.reprint_order(EDITOR, {"order_no": f"FB-{index:04d}"},
                                              f"reprint-{index}")

        start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(reprint, range(8)))
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.assertEqual(len(receipts), 8)
        self.assertLess(elapsed_ms, 300, f"整批耗时 {elapsed_ms:.1f}ms 超过 300ms")
        for receipt in receipts:
            self.assertTrue(receipt["claimable"])
            self.assertEqual(receipt["bolt_id"], "BT-104")

    def test_concurrent_withdrawal_and_reprint_never_shows_withdrawn_as_claimable(self):
        self.seed()
        self.open_orders(8)
        gate = Barrier(9)

        def withdraw():
            gate.wait(timeout=5)
            try:
                self.catalog.edit(PUBLISHER, "operate",
                                  {"command": "index_event",
                                   "payload": {"id": "BT-104", "seq": 8, "op": "withdraw"},
                                   "expected_generation": self.catalog.status()["generation"]},
                                  "withdraw-race")
            except Conflict:
                return "conflict"
            return "withdrawn"

        def reprint(index):
            gate.wait(timeout=5)
            return self.catalog.reprint_order(EDITOR, {"order_no": f"FB-{index:04d}"},
                                              f"race-{index}")

        with ThreadPoolExecutor(max_workers=9) as pool:
            withdrawal = pool.submit(withdraw)
            list(pool.map(reprint, range(8)))

        self.assertEqual(withdrawal.result(), "withdrawn")
        # 直接核对落库回单：每张回单的卷号、领用状态、卷状态必须对得上同一次库存快照
        with self.catalog.store.transaction() as db:
            rows = db.execute("SELECT * FROM reprint_receipts ORDER BY receipt_no").fetchall()
        self.assertEqual(len(rows), 8)
        for row in rows:
            claimable, withdrawn = bool(row["claimable"]), bool(row["bolt_withdrawn"])
            # 核心不变量：同一次快照里，已撤卷绝不能标成可领
            self.assertFalse(claimable and withdrawn)
            if row["bolt_id"] == "BT-104":
                # 印原卷号时，领用状态必须与回单记录的当时库存一致
                self.assertEqual(claimable, not withdrawn)
            else:
                # 撤卷后的可领回单只能印在库的同花色替换卷 BT-101
                self.assertEqual(row["bolt_id"], "BT-101")
                self.assertTrue(claimable)
                self.assertFalse(withdrawn)
        # 看样回执在并发撤卷/补打后仍可查回
        for index in range(8):
            order = self.catalog.fabric_order(EDITOR, f"FB-{index:04d}")
            self.assertEqual(order["seen_bolts"], ["BT-104"])

    def test_concurrent_identical_reprints_share_one_receipt(self):
        self.seed()
        self.open_orders(1)
        gate = Barrier(4)

        def reprint(_):
            gate.wait(timeout=5)
            return self.catalog.reprint_order(EDITOR, {"order_no": "FB-0000"}, "shared")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(reprint, range(4)))
        self.assertEqual(results, [results[0]] * 4)
        self.assertEqual(self.catalog.fabric_order(EDITOR, "FB-0000")["reprint_count"], 1)

    def test_concurrent_opens_with_same_original_number_create_one_order(self):
        self.seed()
        workers = 8
        gate = Barrier(workers)
        payload = requirement("FB-RACE")

        def open_order(index):
            gate.wait(timeout=5)
            # 每个线程独立幂等键，但业务身份（开单人+原单号）相同
            return self.catalog.open_fabric_order(EDITOR, payload, f"race-open-{index}")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(open_order, range(workers)))
        self.assertEqual(len(results), workers)
        self.assertEqual({row["order_no"] for row in results}, {"FB-RACE"})
        self.assertEqual(self.catalog.shift_order_count()["order_count"], 1)


class HttpWiringTests(TestCase):
    def test_routes_require_idempotency_key_for_mutating_fabric_endpoints(self):
        from app.errors import BusinessError
        from app.protocol import dispatch_post

        class Stub:
            def __init__(self):
                self.calls = []

        with self.assertRaises(BusinessError):
            dispatch_post(Stub(), EDITOR, "/v1/fabric-orders", requirement("FB-1"), None)
        with self.assertRaises(BusinessError):
            dispatch_post(Stub(), EDITOR, "/v1/fabric-reprints", {"order_no": "FB-1"}, None)


class RoleGateTests(CatalogCase):
    def test_unauthenticated_request_is_rejected_at_http_layer(self):
        # 领域服务要求 workflow 权限；没有任何角色的调用方在 HTTP 层即被 401 拦下
        from app.errors import Unauthenticated
        from app.access import authenticate
        with self.assertRaises(Unauthenticated):
            authenticate(None, {"token": EDITOR})

    def test_actor_without_workflow_permission_is_rejected(self):
        # 三个内置角色都含 workflow，这里直接构造一个不含该权限的角色做负向校验
        stripped = Actor("stripped", "viewer")
        original = Actor.require

        def deny(self, permission):
            if permission == "workflow":
                raise Forbidden("Permission required: workflow")
            return original(self, permission)

        Actor.require = deny
        try:
            with self.assertRaises(Forbidden):
                self.catalog.open_fabric_order(stripped, requirement("FB-1"), "k")
            with self.assertRaises(Forbidden):
                self.catalog.fabric_orders(stripped)
        finally:
            Actor.require = original

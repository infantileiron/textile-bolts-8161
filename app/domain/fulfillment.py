"""找布单、补打回单与看样回执的领域规则。

规则要点：
- 同一开单人用同一原单号重试不新增找布单，读回原单。
- 两张单即使找的是同一种布，也各算一张（以 开单人+单号 为身份）。
- 补打回单只印一个卷号和它能否领取，且卷号与领用状态必须取自同一次库存快照。
- 已撤卷不能写成可领；本单尺寸、花色、借用时段仍合适时可换在库卷，换卷需重新验样。
- 看样回执只能登记本单初次确实看过的卷，未看过的卷不能记上来。
"""
import re

from app.domain.availability import BOLT_ID, conflicts, dimension, interval

ORDER_NO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,39}")


def order_request(payload):
    """校验开单/补打请求里的找布要求，返回规范化后的要求。"""
    order_no = payload.get("order_no")
    if not isinstance(order_no, str) or not ORDER_NO.fullmatch(order_no):
        raise ValueError("order_no is required and must match [A-Za-z0-9_.:-]{1,40}")
    bolt_id = payload.get("bolt_id")
    if not isinstance(bolt_id, str) or not BOLT_ID.fullmatch(bolt_id):
        raise ValueError("bolt_id must look like BT-104")
    start, end = interval(payload.get("start"), payload.get("end"))
    width_cm = float(dimension(payload.get("width_cm"), 25, 1000, "width_cm"))
    length_m = float(dimension(payload.get("length_m"), 0.5, 1000, "length_m"))
    return {"order_no": order_no, "bolt_id": bolt_id, "width_cm": width_cm,
            "length_m": length_m, "start": start, "end": end}


def _fits(bolt, requirement):
    """卷的当前属性是否仍满足尺寸、花色和借用时段（占用冲突也算不合适）。"""
    revision = bolt["revisions"][-1]
    if revision["width_cm"] < requirement["width_cm"] or revision["length_m"] < requirement["length_m"]:
        return False
    if conflicts(bolt["holds"], requirement["start"], requirement["end"]):
        return False
    return True


def decide_reprint(order, inventory, inventory_seq, color=None, weave=None):
    """依据同一次库存快照决定补打回单上印的卷号与领用状态。

    inventory 为 {bolt_id: bolt_row}，bolt_row 含 status/holds/revisions。
    替换卷必须与原卷同花色（color/weave）且尺寸、借用时段仍合适。
    返回 dict(bolt_id, claimable, reason)。
    """
    wanted = order["bolt_id"]
    bolt = inventory.get(wanted)
    if bolt is not None and bolt["status"] == "active" and _fits(bolt, order):
        return {"bolt_id": wanted, "claimable": True, "reason": "original_in_stock",
                "inventory_seq": inventory_seq}
    # 原卷已撤或不再合适：在同一次快照里找一张花色、尺寸、时段都合适的在库卷。
    candidates = sorted(
        (row for row in inventory.values()
         if row["status"] == "active" and row["id"] != wanted and _fits(row, order)
         and (color is None or row["revisions"][-1]["color"] == color)
         and (weave is None or row["revisions"][-1]["weave"] == weave)),
        key=lambda row: row["id"])
    if candidates:
        replacement = candidates[0]
        return {"bolt_id": replacement["id"], "claimable": True, "reason": "substituted",
                "inventory_seq": inventory_seq}
    # 没有可替的在库卷：回单仍只印一个卷号，但绝不能把已撤卷写成可领。
    return {"bolt_id": wanted, "claimable": False,
            "reason": "withdrawn" if bolt is None or bolt["status"] == "withdrawn" else "no_suitable_bolt",
            "inventory_seq": inventory_seq}


def record_sample(seen_bolts, bolt_id):
    """校验看样回执：只能登记本单初次确实给师傅看过的卷。"""
    if not isinstance(bolt_id, str) or not BOLT_ID.fullmatch(bolt_id):
        raise ValueError("bolt_id must look like BT-104")
    if bolt_id not in seen_bolts:
        raise ValueError("that bolt was never shown to this worker on this order")
    return bolt_id

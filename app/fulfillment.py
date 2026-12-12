"""找布单履约线的存储与事务服务。

所有写操作都在调用方给出的 BEGIN IMMEDIATE 事务内执行，因此撤卷与补打并发时，
回单上的卷号和领用状态一定读取自同一次库存快照。
"""
from app.domain.fulfillment import ORDER_NO, decide_reprint, order_request
from app.domain.fulfillment import record_sample as validate_sample
from app.errors import BusinessError, Conflict, Missing
from app.inventory import change_number
from app.jsoncodec import dump, load, text


def _all_documents(db):
    """头位的全部文档，含已撤卷（撤卷行仍保留墓碑）。"""
    rows = db.execute("SELECT id,body,withdrawn FROM documents").fetchall()
    inventory = {}
    for row in rows:
        body = load(row["body"])
        body["status"] = "withdrawn" if row["withdrawn"] else body.get("status", "active")
        inventory[row["id"]] = body
    return inventory


def _load_order(db, actor, order_no, absent_message="找布单不存在"):
    row = db.execute("SELECT * FROM fulfillment_orders WHERE opener=? AND order_no=?",
                     (actor, order_no)).fetchone()
    if row is None:
        raise Missing(absent_message)
    return row


def _order_dict(row):
    return {"order_no": row["order_no"], "opener": row["opener"], "bolt_id": row["bolt_id"],
            "width_cm": row["width_cm"], "length_m": row["length_m"],
            "start": row["start_minute"], "end": row["end_minute"],
            "seen_bolts": load(row["seen_bolts"]), "created": row["created"]}


def open_order(db, actor, payload):
    """开 open 一张找布单；同一开单人拿原单号重试读回原单，不新增。"""
    try:
        request = order_request(payload)
    except ValueError as error:
        raise BusinessError(str(error)[:300]) from error
    order_no = request["order_no"]
    existing = db.execute("SELECT * FROM fulfillment_orders WHERE opener=? AND order_no=?",
                          (actor, order_no)).fetchone()
    if existing is not None:
        stored = _order_dict(existing)
        same = all(stored[field] == request[field] for field in
                   ("bolt_id", "width_cm", "length_m", "start", "end"))
        if not same:
            raise Conflict("该原单号已属于内容不同的找布单")
        return {**stored, "created": False}
    if request["bolt_id"] not in _all_documents(db):
        raise Missing("找布单指向的布卷不存在")
    db.execute(
        "INSERT INTO fulfillment_orders(opener,order_no,bolt_id,width_cm,length_m,"
        "start_minute,end_minute,seen_bolts) VALUES (?,?,?,?,?,?,?,?)",
        (actor, order_no, request["bolt_id"], request["width_cm"], request["length_m"],
         request["start"], request["end"], dump([request["bolt_id"]])))
    return {**request, "opener": actor, "seen_bolts": [request["bolt_id"]], "created": True}


def reprint_receipt(db, actor, payload):
    """按原单号补打一张回单，回单只含一个卷号和它能否领取。"""
    order_no = text(payload.get("order_no"), "order_no", 40)
    if not ORDER_NO.fullmatch(order_no):
        raise BusinessError("order_no 格式不合法")
    order = _order_dict(_load_order(db, actor, order_no))
    inventory = _all_documents(db)
    inventory_seq = change_number(db)
    original = inventory.get(order["bolt_id"])
    color = weave = None
    if original is not None:
        head_revision = original["revisions"][-1]
        color, weave = head_revision["color"], head_revision["weave"]
    decision = decide_reprint(order, inventory, inventory_seq, color, weave)
    if color is not None:
        decision["color"] = color
        decision["weave"] = weave
    chosen = inventory.get(decision["bolt_id"])
    bolt_withdrawn = bool(chosen is None or chosen["status"] == "withdrawn")
    cursor = db.execute(
        "INSERT INTO reprint_receipts(opener,order_no,bolt_id,claimable,bolt_withdrawn,"
        "reason,inventory_seq) VALUES (?,?,?,?,?,?,?)",
        (actor, order_no, decision["bolt_id"], 1 if decision["claimable"] else 0,
         1 if bolt_withdrawn else 0, decision["reason"], inventory_seq))
    receipt = {"receipt_no": cursor.lastrowid, "order_no": order_no, "opener": actor,
               "bolt_id": decision["bolt_id"], "claimable": decision["claimable"],
               "bolt_withdrawn": bolt_withdrawn, "reason": decision["reason"],
               "inventory_seq": inventory_seq}
    if color is not None:
        receipt["color"] = color
        receipt["weave"] = weave
    return receipt


def record_sample(db, actor, payload):
    """按原单登记师傅交回的看样回执；初次没看过的卷不能登记。"""
    order_no = text(payload.get("order_no"), "order_no", 40)
    if not ORDER_NO.fullmatch(order_no):
        raise BusinessError("order_no 格式不合法")
    order = _load_order(db, actor, order_no)
    seen_bolts = load(order["seen_bolts"])
    try:
        bolt_id = validate_sample(seen_bolts, payload.get("bolt_id"))
    except ValueError as error:
        raise BusinessError(str(error)[:300]) from error
    recorded = db.execute(
        "INSERT OR IGNORE INTO sample_receipts(opener,order_no,bolt_id) VALUES (?,?,?)",
        (actor, order_no, bolt_id)).rowcount == 1
    return {"order_no": order_no, "opener": actor, "bolt_id": bolt_id, "recorded": recorded}


def list_samples(db, actor, order_no):
    _load_order(db, actor, order_no)
    return [{"order_no": order_no, "bolt_id": row["bolt_id"], "created": row["created"]}
            for row in db.execute(
                "SELECT bolt_id,created FROM sample_receipts WHERE opener=? AND order_no=? "
                "ORDER BY rowid", (actor, order_no))]


def list_receipts(db, actor, order_no):
    _load_order(db, actor, order_no)
    rows = db.execute(
        "SELECT receipt_no,order_no,bolt_id,claimable,bolt_withdrawn,reason,inventory_seq "
        "FROM reprint_receipts WHERE opener=? AND order_no=? ORDER BY receipt_no",
        (actor, order_no)).fetchall()
    return [{"receipt_no": row["receipt_no"], "order_no": row["order_no"],
             "bolt_id": row["bolt_id"], "claimable": bool(row["claimable"]),
             "bolt_withdrawn": bool(row["bolt_withdrawn"]), "reason": row["reason"],
             "inventory_seq": row["inventory_seq"]} for row in rows]


def get_order(db, actor, order_no):
    order = _order_dict(_load_order(db, actor, order_no))
    order["reprint_count"] = db.execute(
        "SELECT COUNT(*) FROM reprint_receipts WHERE opener=? AND order_no=?",
        (actor, order_no)).fetchone()[0]
    order["receipts"] = list_receipts(db, actor, order_no)
    order["sample_receipts"] = list_samples(db, actor, order_no)
    return order


def list_orders(db, actor):
    rows = db.execute("SELECT * FROM fulfillment_orders WHERE opener=? ORDER BY rowid", (actor,)).fetchall()
    return [_order_dict(row) for row in rows]


def order_count(db, actor=None):
    if actor is None:
        return db.execute("SELECT COUNT(*) FROM fulfillment_orders").fetchone()[0]
    return db.execute("SELECT COUNT(*) FROM fulfillment_orders WHERE opener=?", (actor,)).fetchone()[0]

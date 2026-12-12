# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| POST | /v1/fabric-orders | 开一张找布单（order_no、bolt_id、width_cm、length_m、start、end） |
| POST | /v1/fabric-reprints | 按原单号 order_no 补打一张提货回单 |
| POST | /v1/fabric-samples | 按原单登记师傅交回的看样回执（order_no、bolt_id） |
| GET | /v1/fabric-orders | 本账号开出的找布单与班末单数 order_count |
| GET | /v1/fabric-orders/{order_no} | 单张找布单详情、补打回单与看样回执 |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

找布单与补打回单属于变更请求，须带 Idempotency-Key。同一开单人用同一原单号重试开单不新增找布单，
班末单数按 `(opener, order_no)` 去重；两张单即使找同一种布也各算一张。
补打回单只含一个卷号和它能否领取，卷号、领用状态与当时的库存序列号（inventory_seq）取自同一次库存快照：
已撤卷绝不会被标成可领，同花色且尺寸、时段合适时改印在库替换卷，无合适卷时印原卷号但 claimable=false。
看样回执只能登记该单初次给师傅看过的卷。

其余变更请求也可指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

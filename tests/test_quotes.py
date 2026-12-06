"""合购报价：整分比例分摊、触底重分、最大余数平局、改价锁确认、收款单快照。

覆盖题目点名的两块自测：
- 保底（触底）分摊：比例摊折让 → 触底幅锁保底价 → 剩余折让按标价重分 →
  整分最大余数（小数相同按画号升序）。
- 改价时的确认：已确认金额锁定，其余重算；作者拿旧金额确认被 409 退回，
  按新金额确认后才能开收款单；开单快照与重启一致性。
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.alloc import AllocItem, allocate_discounts, plan_quote
from app.clock import FakeClock
from conftest import START, make_client


# ---------------------------------------------------------------------------
# 纯分摊算法
# ---------------------------------------------------------------------------


def items(spec):
    """spec: [(print_no, list, reserve), ...]"""
    return [AllocItem(no, int(l), int(r)) for no, l, r in spec]


def amounts(plan):
    return {line.print_no: line.amount for line in plan}


def discounts(plan):
    return {line.print_no: line.discount for line in plan}


def test_proportional_split_with_exact_cents():
    # 两幅同标价、无保底、总价 1600：折让 400，各 200，金额各 800。
    plan = plan_quote(items([("PR-001", 1000, 0), ("PR-002", 1000, 0)]), 1600)
    assert amounts(plan) == {"PR-001": 800, "PR-002": 800}
    assert discounts(plan) == {"PR-001": 200, "PR-002": 200}
    assert all(not line.at_floor for line in plan)


def test_largest_remainder_gives_extra_cent_to_largest_fraction_tie_by_print_no():
    # D=667，精确份额各 333.5；向下取整合计 666，还差 1 分；
    # 小数部分相同（0.5），按画号升序给 PR-001 多减一分。
    plan = plan_quote(items([("PR-001", 1000, 0), ("PR-002", 1000, 0)]), 1333)
    assert discounts(plan) == {"PR-001": 334, "PR-002": 333}
    assert amounts(plan) == {"PR-001": 666, "PR-002": 667}
    assert sum(line.amount for line in plan) == 1333


def test_largest_remainder_distributes_two_extra_cents_to_top_two():
    # D=200，每幅精确 66.666…；取整 66×3=198，余 2 分；
    # 三个小数部分相同，按画号升序 PR-001、PR-002 各多减一分。
    plan = plan_quote(
        items([("PR-001", 300, 0), ("PR-002", 300, 0), ("PR-003", 300, 0)]), 700
    )
    assert discounts(plan) == {"PR-001": 67, "PR-002": 67, "PR-003": 66}
    assert amounts(plan) == {"PR-001": 233, "PR-002": 233, "PR-003": 234}


def test_largest_remainder_prefers_larger_fraction_then_print_no():
    # D=101：PR-001 精确折让 40.4（小数 .4），PR-002 60.6（小数 .6）；
    # 唯一余分给小数更大的 PR-002。
    plan = plan_quote(items([("PR-001", 200, 0), ("PR-002", 300, 0)]), 399)
    assert discounts(plan) == {"PR-001": 40, "PR-002": 61}
    assert amounts(plan) == {"PR-001": 160, "PR-002": 239}


def test_floor_hit_redistributes_remaining_discount_by_list_price():
    # 标价各 1000；保底 PR-001=900（可降 100），其余保底 500（可降 500）。
    # 总价 2400 → 总折让 600；首轮比例各 200，PR-001 触底只让 100；
    # 剩余 500 由 PR-002/PR-003 按标价 1:1 重分，各让 250。
    spec = [
        ("PR-001", 1000, 900),
        ("PR-002", 1000, 500),
        ("PR-003", 1000, 500),
    ]
    plan = plan_quote(items(spec), 2400)
    assert amounts(plan) == {"PR-001": 900, "PR-002": 750, "PR-003": 750}
    assert discounts(plan) == {"PR-001": 100, "PR-002": 250, "PR-003": 250}
    floor_lines = {line.print_no for line in plan if line.at_floor}
    assert floor_lines == {"PR-001"}


def test_multiple_floors_hit_in_iteration():
    # 首轮 PR-001/PR-002 的比例份额 33.3 均超过各自可降空间 10，双双触底；
    # 剩余 80 全给仍可降价的 PR-003（可降 100）。
    plan = plan_quote(
        items([("PR-001", 100, 90), ("PR-002", 100, 90), ("PR-003", 100, 0)]),
        200,
    )
    assert amounts(plan) == {"PR-001": 90, "PR-002": 90, "PR-003": 20}
    assert discounts(plan) == {"PR-001": 10, "PR-002": 10, "PR-003": 80}


def test_floor_redistribution_with_rounding_and_tie_break():
    # 触底重分后剩余份额也可能产生余数：PR-001 触底让 100；
    # 剩余 D'=500 在标价 1000/1000/... 三幅？这里用两幅重分构造 .5 平局。
    spec = [
        ("PR-001", 1000, 999),  # 可降 1，必触底
        ("PR-002", 1000, 0),
        ("PR-003", 1000, 0),
    ]
    # 总价 1499 → D=1501；PR-001 锁 1；剩 1500 在两幅间各 750，整分无余数。
    plan = plan_quote(items(spec), 1499)
    assert discounts(plan)["PR-001"] == 1
    assert amounts(plan)["PR-001"] == 999
    # 改成总价 1498 → D=1502；锁 1 后剩 1501，两幅精确 750.5 平局 → PR-002 多减。
    plan = plan_quote(items(spec), 1498)
    assert discounts(plan) == {"PR-001": 1, "PR-002": 751, "PR-003": 750}
    assert amounts(plan) == {"PR-001": 999, "PR-002": 249, "PR-003": 250}


def test_single_print_must_equal_total():
    plan = plan_quote(items([("PR-001", 500, 100)]), 300)
    assert amounts(plan) == {"PR-001": 300}
    assert plan_quote(items([("PR-001", 500, 100)]), 100)[0].at_floor is True
    assert plan_quote(items([("PR-001", 500, 100)]), 500)[0].discount == 0


def test_total_outside_feasible_range_reports_range():
    spec = items([("PR-001", 1000, 900), ("PR-002", 1000, 500)])
    with pytest.raises(Exception) as exc:
        plan_quote(spec, 100)
    assert exc.value.code == "total_out_of_range"
    assert exc.value.details["min_total"] == 1400
    assert exc.value.details["max_total"] == 2000
    with pytest.raises(Exception) as exc:
        plan_quote(spec, 2001)
    assert exc.value.code == "total_out_of_range"
    assert exc.value.details["feasible_range"] == {"min_total": 1400, "max_total": 2000}


def test_reserve_above_list_rejected_by_allocator():
    with pytest.raises(Exception) as exc:
        allocate_discounts(items([("PR-001", 100, 101)]), 100)
    assert exc.value.code == "reserve_above_list"


def test_locked_amount_must_stay_inside_new_bounds():
    spec = items([("PR-001", 1000, 900), ("PR-002", 1000, 500)])
    # 原确认金额 900；改价把 PR-001 保底抬到 950 → 锁定金额越界，拒绝。
    new_spec = items([("PR-001", 1000, 950), ("PR-002", 1000, 500)])
    with pytest.raises(Exception) as exc:
        plan_quote(new_spec, 2000, {"PR-001": 900})
    assert exc.value.code == "locked_amount_out_of_range"
    assert exc.value.details["locked_amount"] == 900


def test_locked_lines_kept_and_free_lines_recomputed():
    spec = items([
        ("PR-001", 1000, 900),
        ("PR-002", 1000, 500),
        ("PR-003", 1000, 500),
    ])
    plan = plan_quote(spec, 2300, {"PR-001": 900})
    assert amounts(plan) == {"PR-001": 900, "PR-002": 700, "PR-003": 700}
    plan = plan_quote(spec, 2200, {"PR-001": 900, "PR-002": 700})
    assert amounts(plan) == {"PR-001": 900, "PR-002": 700, "PR-003": 600}


def test_randomized_invariants():
    import random

    rng = random.Random(42)
    for _ in range(3000):
        n = rng.randint(1, 7)
        spec = []
        for i in range(n):
            list_price = rng.randint(0, 4000)
            reserve = rng.randint(0, list_price)
            spec.append(AllocItem(f"PR-{i + 1:03d}", list_price, reserve))
        lo = sum(x.reserve_price for x in spec)
        hi = sum(x.list_price for x in spec)
        total = rng.randint(lo, hi)
        plan = plan_quote(spec, total)
        assert sum(p.amount for p in plan) == total
        for line in plan:
            assert line.reserve_price <= line.amount <= line.list_price
            assert line.discount == line.list_price - line.amount


# ---------------------------------------------------------------------------
# HTTP 端到端
# ---------------------------------------------------------------------------


FLOOR_BODY = {
    "total_amount": 2400,
    "items": [
        {"print_no": "PR-001", "list_price": 1000, "reserve_price": 900},
        {"print_no": "PR-002", "list_price": 1000, "reserve_price": 500},
        {"print_no": "PR-003", "list_price": 1000, "reserve_price": 500},
    ],
}


def create_quote(client: TestClient, body: dict | None = None) -> dict:
    resp = client.post("/api/quotes", json=body or FLOOR_BODY)
    assert resp.status_code == 201, resp.text
    return resp.json()


def line(view: dict, print_no: str) -> dict:
    return next(item for item in view["items"] if item["print_no"] == print_no)


def confirm(client: TestClient, quote_no: str, print_no: str, amount: int):
    return client.post(
        f"/api/quotes/{quote_no}/confirm",
        json={"print_no": print_no, "amount": amount},
    )


def test_create_quote_allocates_and_persists_view(client):
    view = create_quote(client)
    assert view["quote_no"].startswith("Q-")
    assert view["status"] == "open"
    assert view["total_amount"] == 2400
    assert view["list_total"] == 3000
    assert view["reserve_total"] == 1900
    assert view["discount_total"] == 600
    assert view["total_count"] == 3
    assert view["confirmed_count"] == 0
    assert [i["print_no"] for i in view["items"]] == ["PR-001", "PR-002", "PR-003"]
    assert line(view, "PR-001")["amount"] == 900 and line(view, "PR-001")["at_floor"] is True
    assert line(view, "PR-002")["amount"] == 750
    assert line(view, "PR-003")["amount"] == 750
    # 作者信息来自在册画表
    assert line(view, "PR-001")["artist"] == "林之远"
    assert line(view, "PR-002")["title"] == "《潮汐图》"

    fetched = client.get(f"/api/quotes/{view['quote_no']}")
    assert fetched.status_code == 200
    assert fetched.json()["total_amount"] == 2400

    listing = client.get("/api/quotes").json()
    assert [q["quote_no"] for q in listing] == [view["quote_no"]]
    assert listing[0]["confirmed_count"] == 0


def test_create_quote_total_out_of_range_returns_interval_and_persists_nothing(client):
    low = client.post(
        "/api/quotes",
        json={"total_amount": 100, "items": FLOOR_BODY["items"]},
    )
    assert low.status_code == 422
    body = low.json()
    assert body["error"] == "total_out_of_range"
    assert body["min_total"] == 1900
    assert body["max_total"] == 3000
    assert body["feasible_range"] == {"min_total": 1900, "max_total": 3000}

    high = client.post(
        "/api/quotes",
        json={"total_amount": 99999, "items": FLOOR_BODY["items"]},
    )
    assert high.status_code == 422
    assert high.json()["feasible_range"] == {"min_total": 1900, "max_total": 3000}

    assert client.get("/api/quotes").json() == []


def test_create_quote_unknown_print_and_bad_prices(client):
    resp = client.post(
        "/api/quotes",
        json={
            "total_amount": 500,
            "items": [{"print_no": "PR-999", "list_price": 1000, "reserve_price": 0}],
        },
    )
    assert resp.status_code == 404
    assert resp.json()["error"] == "print_not_found"

    resp = client.post(
        "/api/quotes",
        json={
            "total_amount": 1000,
            "items": [{"print_no": "PR-001", "list_price": 100, "reserve_price": 101}],
        },
    )
    assert resp.status_code == 422  # pydantic 校验

    resp = client.post(
        "/api/quotes",
        json={
            "total_amount": 1000,
            "items": [
                {"print_no": "PR-001", "list_price": 1000, "reserve_price": 0},
                {"print_no": "PR-001", "list_price": 1000, "reserve_price": 0},
            ],
        },
    )
    assert resp.status_code == 422


def test_confirm_with_seen_amount_is_idempotent_and_locks(client):
    view = create_quote(client)
    qno = view["quote_no"]

    resp = confirm(client, qno, "PR-001", 900)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["amount"] == 900
    assert data["already_confirmed"] is False
    assert data["confirmed_count"] == 1 and data["total_count"] == 3
    assert data["confirmed_at"] is not None

    # 重复确认同一金额：幂等
    again = confirm(client, qno, "PR-001", 900)
    assert again.status_code == 200
    assert again.json()["already_confirmed"] is True
    assert again.json()["confirmed_count"] == 1

    current = client.get(f"/api/quotes/{qno}").json()
    pr1 = line(current, "PR-001")
    assert pr1["confirmed"] is True
    assert pr1["confirmed_amount"] == 900
    assert pr1["confirmed_at"] is not None

    # 三要素请求体的确认端点同样可用
    resp = client.post(
        "/api/confirmations",
        json={"quote_no": qno, "print_no": "PR-002", "amount": 750},
    )
    assert resp.status_code == 200
    assert resp.json()["confirmed_count"] == 2


def test_confirm_unknown_quote_or_print(client):
    assert confirm(client, "Q-nope", "PR-001", 100).status_code == 404
    view = create_quote(client)
    resp = confirm(client, view["quote_no"], "PR-004", 100)
    assert resp.status_code == 404
    assert resp.json()["error"] == "quote_item_not_found"


def test_reprice_locks_confirmed_and_rejects_stale_confirmation(client):
    """题目核心场景：保底分摊 → 部分确认 → 改价 → 旧金额确认退回 → 新金额确认。"""
    view = create_quote(client)  # [900, 750, 750]
    qno = view["quote_no"]

    # 作者 PR-001 看到触底金额 900 并确认（锁定）。
    assert confirm(client, qno, "PR-001", 900).status_code == 200

    # 买家把总价从 2400 谈到 2300；价格输入不变。
    revised = client.put(
        f"/api/quotes/{qno}",
        json={
            "total_amount": 2300,
            "items": FLOOR_BODY["items"],
        },
    )
    assert revised.status_code == 200, revised.text
    rv = revised.json()
    # 已确认的 PR-001 金额锁死在 900；剩余 1400 由 PR-002/003 按标价重分各 700。
    assert line(rv, "PR-001")["amount"] == 900
    assert line(rv, "PR-001")["confirmed"] is True
    assert line(rv, "PR-001")["confirmed_amount"] == 900
    assert line(rv, "PR-002")["amount"] == 700
    assert line(rv, "PR-003")["amount"] == 700
    assert rv["total_amount"] == 2300
    assert sum(i["amount"] for i in rv["items"]) == 2300
    assert rv["confirmed_count"] == 1

    # PR-002 作者手里还是改价前看到的 750：确认必须被退回（409 amount_changed），
    # 且不产生确认状态。
    stale = confirm(client, qno, "PR-002", 750)
    assert stale.status_code == 409
    err = stale.json()
    assert err["error"] == "amount_changed"
    assert err["seen_amount"] == 750
    assert err["current_amount"] == 700

    state = client.get(f"/api/quotes/{qno}").json()
    assert line(state, "PR-002")["confirmed"] is False
    assert line(state, "PR-002")["amount"] == 700
    assert state["confirmed_count"] == 1

    # 按最新金额 700 确认成功。
    assert confirm(client, qno, "PR-002", 700).status_code == 200

    # 再次改价到 2200：PR-001=900、PR-002=700 双双锁定；
    # PR-003 独扛剩余 600（在 [500,1000] 内）。
    revised2 = client.post(
        f"/api/quotes/{qno}/revise",
        json={"total_amount": 2200, "items": FLOOR_BODY["items"]},
    )
    assert revised2.status_code == 200, revised2.text
    rv2 = revised2.json()
    assert line(rv2, "PR-001")["amount"] == 900
    assert line(rv2, "PR-002")["amount"] == 700
    assert line(rv2, "PR-003")["amount"] == 600
    assert sum(i["amount"] for i in rv2["items"]) == 2200

    # PR-003 手里是建单时的旧金额 750，同样被退回；按 600 确认。
    stale3 = confirm(client, qno, "PR-003", 750)
    assert stale3.status_code == 409
    assert stale3.json()["current_amount"] == 600
    ok3 = confirm(client, qno, "PR-003", 600)
    assert ok3.status_code == 200
    assert ok3.json()["confirmed_count"] == 3

    # 全数确认 → 开收款单，快照为开单时的 [900, 700, 600]。
    receipt_resp = client.post(f"/api/quotes/{qno}/receipt")
    assert receipt_resp.status_code == 200, receipt_resp.text
    receipt = receipt_resp.json()
    assert receipt["receipt_no"].startswith("RC-")
    assert receipt["quote_no"] == qno
    assert receipt["total_amount"] == 2200
    assert [i["print_no"] for i in receipt["items"]] == [
        "PR-001", "PR-002", "PR-003"
    ]
    assert [i["amount"] for i in receipt["items"]] == [900, 700, 600]
    assert [i["discount"] for i in receipt["items"]] == [100, 300, 400]
    assert all(i["artist"] for i in receipt["items"])

    # 凭单号可查快照；报价视图挂上收款单摘要且状态归档。
    fetched_rc = client.get(f"/api/receipts/{receipt['receipt_no']}")
    assert fetched_rc.status_code == 200
    assert [i["amount"] for i in fetched_rc.json()["items"]] == [900, 700, 600]

    final_quote = client.get(f"/api/quotes/{qno}").json()
    assert final_quote["status"] == "receipted"
    assert final_quote["receipt"]["receipt_no"] == receipt["receipt_no"]

    # 重复开单幂等返回同一张单。
    again_rc = client.post(f"/api/quotes/{qno}/receipt")
    assert again_rc.status_code == 200
    assert again_rc.json()["receipt_no"] == receipt["receipt_no"]
    assert again_rc.json()["already_issued"] is True

    # 开单后改价被拒，报价与快照都不变。
    blocked = client.put(
        f"/api/quotes/{qno}", json={"total_amount": 2100, "items": FLOOR_BODY["items"]}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "quote_receipted"
    unchanged = client.get(f"/api/quotes/{qno}").json()
    assert unchanged["total_amount"] == 2200
    assert [i["amount"] for i in unchanged["items"]] == [900, 700, 600]


def test_revise_failure_keeps_original_quote(client):
    view = create_quote(client)
    qno = view["quote_no"]
    confirm(client, qno, "PR-001", 900)

    # 新总价在锁定后无可行解：PR-001 锁 900，PR-002/003 保底合计 1000、
    # 标价合计 2000 → 整单可行区间 [1900, 2900]；提交 1500 必败。
    bad = client.put(
        f"/api/quotes/{qno}",
        json={"total_amount": 1500, "items": FLOOR_BODY["items"]},
    )
    assert bad.status_code == 422
    body = bad.json()
    assert body["error"] == "total_out_of_range"
    assert body["feasible_range"] == {"min_total": 1900, "max_total": 2900}

    # 原报价（含 PR-001 确认与全部金额）原样保留。
    current = client.get(f"/api/quotes/{qno}").json()
    assert current["total_amount"] == 2400
    assert [i["amount"] for i in current["items"]] == [900, 750, 750]
    assert line(current, "PR-001")["confirmed"] is True
    assert line(current, "PR-001")["confirmed_amount"] == 900

    # 锁定金额被新保底价挤出区间也失败且保留。
    bad_lock = client.put(
        f"/api/quotes/{qno}",
        json={
            "total_amount": 2400,
            "items": [
                {"print_no": "PR-001", "list_price": 1000, "reserve_price": 950},
                {"print_no": "PR-002", "list_price": 1000, "reserve_price": 500},
                {"print_no": "PR-003", "list_price": 1000, "reserve_price": 500},
            ],
        },
    )
    assert bad_lock.status_code == 422
    assert bad_lock.json()["error"] == "locked_amount_out_of_range"
    current2 = client.get(f"/api/quotes/{qno}").json()
    assert line(current2, "PR-001")["reserve_price"] == 900
    assert [i["amount"] for i in current2["items"]] == [900, 750, 750]

    # 增减画号的改价被拒。
    changed_set = client.put(
        f"/api/quotes/{qno}",
        json={
            "total_amount": 2400,
            "items": FLOOR_BODY["items"][:2]
            + [{"print_no": "PR-004", "list_price": 1000, "reserve_price": 500}],
        },
    )
    assert changed_set.status_code == 422
    assert changed_set.json()["error"] == "quote_print_set_changed"
    assert len(client.get(f"/api/quotes/{qno}").json()["items"]) == 3


def test_receipt_blocked_until_all_confirmed(client):
    view = create_quote(client, {
        "total_amount": 1000,
        "items": [
            {"print_no": "PR-001", "list_price": 1000, "reserve_price": 0},
            {"print_no": "PR-002", "list_price": 1000, "reserve_price": 0},
        ],
    })
    qno = view["quote_no"]  # 各 500（D=1000？ total=1000, L合计2000 → D=1000，各让500 → A=500）
    assert confirm(client, qno, "PR-001", 500).status_code == 200

    blocked = client.post(f"/api/quotes/{qno}/receipt")
    assert blocked.status_code == 409
    body = blocked.json()
    assert body["error"] == "not_all_confirmed"
    assert body["pending_print_nos"] == ["PR-002"]
    assert body["confirmed_count"] == 1

    # 没有收款单落库
    assert client.get(f"/api/receipts/RC-does-not-exist").status_code == 404
    listing = client.get("/api/quotes").json()
    assert listing[0]["receipt_no"] is None


def test_receipt_snapshot_immutable_after_restart_and_query(client, tmp_path):
    """建单/确认/开单后用同一数据库文件重建应用，快照与确认状态仍一致。"""
    view = create_quote(client)
    qno = view["quote_no"]
    for print_no, amount in [("PR-001", 900), ("PR-002", 750), ("PR-003", 750)]:
        assert confirm(client, qno, print_no, amount).status_code == 200
    receipt = client.post(f"/api/quotes/{qno}/receipt").json()
    rcno = receipt["receipt_no"]

    # 模拟进程重启：新 app 指向同一个 SQLite 文件。
    restarted = make_client(
        tmp_path / "state.db", FakeClock(START + 1000)
    )
    with restarted:
        got_quote = restarted.get(f"/api/quotes/{qno}")
        assert got_quote.status_code == 200
        qv = got_quote.json()
        assert qv["status"] == "receipted"
        assert qv["confirmed_count"] == 3
        assert [i["amount"] for i in qv["items"]] == [900, 750, 750]

        got_rc = restarted.get(f"/api/receipts/{rcno}")
        assert got_rc.status_code == 200
        snap = got_rc.json()
        assert snap["total_amount"] == 2400
        assert [i["amount"] for i in snap["items"]] == [900, 750, 750]
        # 收款单重复开具仍幂等返回旧单
        again = restarted.post(f"/api/quotes/{qno}/receipt").json()
        assert again["receipt_no"] == rcno
        assert again["already_issued"] is True


def test_confirmation_triple_endpoint(client):
    view = create_quote(client)
    qno = view["quote_no"]
    # 三要素请求体的确认端点 /api/confirmations 与路径别名 /api/quotes/confirm
    resp = client.post(
        "/api/confirmations",
        json={"quote_no": qno, "print_no": "PR-001", "amount": 900},
    )
    assert resp.status_code == 200
    assert resp.json()["confirmed_count"] == 1

    resp = client.post(
        "/api/quotes/confirm",
        json={"quote_no": qno, "print_no": "PR-002", "amount": 750},
    )
    assert resp.status_code == 200
    assert resp.json()["confirmed_count"] == 2

    # 资源式开单别名 POST /api/receipts {quote_no}
    assert confirm(client, qno, "PR-003", 750).status_code == 200
    rc = client.post("/api/receipts", json={"quote_no": qno})
    assert rc.status_code == 200
    assert rc.json()["quote_no"] == qno
    assert [i["amount"] for i in rc.json()["items"]] == [900, 750, 750]


def test_concurrent_revisions_keep_sum_and_bounds(client):
    """并发改价与确认不破坏事务一致性：每次读回都满足合计与区间。"""
    view = create_quote(client)
    qno = view["quote_no"]
    errors: list[str] = []

    def revise_once(total: int):
        try:
            resp = client.put(
                f"/api/quotes/{qno}",
                json={"total_amount": total, "items": FLOOR_BODY["items"]},
            )
            if resp.status_code != 200:
                errors.append(f"revise {total}: {resp.status_code} {resp.text[:200]}")
                return
            data = resp.json()
            assert sum(i["amount"] for i in data["items"]) == total
            for item in data["items"]:
                assert item["reserve_price"] <= item["amount"] <= item["list_price"]
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=revise_once, args=(total,))
               for total in range(2000, 2801, 20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    final = client.get(f"/api/quotes/{qno}").json()
    assert sum(i["amount"] for i in final["items"]) == final["total_amount"]
    assert 1900 <= final["total_amount"] <= 3000

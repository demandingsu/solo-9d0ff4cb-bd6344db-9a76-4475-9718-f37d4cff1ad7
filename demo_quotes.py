#!/usr/bin/env python3
"""合购报价端到端演示（仅用标准库，对运行中的服务跑完整业务流并做断言）。

用法：python3 -I demo_quotes.py [base_url]
例如：python3 -I demo_quotes.py http://localhost:8000

流程：
  1. 用在册画号 PR-001/002/003 建报价单（标价/保底价/买家总价，单位分）；
  2. 总价超出可行区间时服务端返回区间；
  3. 作者按所见金额确认 PR-001（触底 900）；
  4. 改价到 2300：已确认的 900 锁定，其余按同规则重分为 700/700；
  5. PR-002 拿旧金额 750 确认被 409 退回，按新金额 700 确认；
  6. 再改价到 2200：900/700 锁定，PR-003 重分为 600；旧金额 750 被退回；
  7. 全数确认后开收款单，凭单号查询开单时逐幅金额快照；重复开单幂等。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")


def call(method: str, path: str, body: dict | None = None):
    """返回 (status, payload)；错误响应也解析 JSON 返回。"""
    data = None
    headers = {"accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["content-type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def say(title: str) -> None:
    print(f"\n== {title} ==")


def show(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def line(view: dict, print_no: str) -> dict:
    return next(item for item in view["items"] if item["print_no"] == print_no)


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"断言失败：{message}")
    print(f"  ✓ {message}")


ITEMS = [
    {"print_no": "PR-001", "list_price": 1000, "reserve_price": 900},
    {"print_no": "PR-002", "list_price": 1000, "reserve_price": 500},
    {"print_no": "PR-003", "list_price": 1000, "reserve_price": 500},
]


def main() -> int:
    say(f"连接服务 {BASE}；先看在册画作与作者")
    status, prints = call("GET", "/api/prints")
    expect(status == 200, "GET /api/prints 200")
    for p in prints["prints"]:
        print(f"  {p['print_no']} {p['title']} 作者：{p['artist']}")

    say("1. 创建合购报价：总价 2400 分（标价合计 3000，保底合计 1900）")
    status, quote = call("POST", "/api/quotes", {"total_amount": 2400, "items": ITEMS})
    expect(status == 201, f"建单返回 201（实际 {status}）")
    qno = quote["quote_no"]
    print("  报价单号：", qno)
    for item in quote["items"]:
        flag = " [触底]" if item["at_floor"] else ""
        print(
            f"  {item['print_no']} {item['artist']}：标价 {item['list_price']} / "
            f"保底 {item['reserve_price']} → 分摊 {item['amount']}，"
            f"折让 {item['discount']}{flag}"
        )
    expect([line(quote, "PR-001")["amount"]] == [900], "PR-001 触底分摊 900")
    expect(line(quote, "PR-002")["amount"] == 750, "PR-002 重分后 750")
    expect(line(quote, "PR-003")["amount"] == 750, "PR-003 重分后 750")
    expect(sum(i["amount"] for i in quote["items"]) == 2400, "分摊合计等于买家总价")

    say("2. 总价超出可行区间（100 < 保底合计 1900）→ 返回区间")
    status, bad = call(
        "POST", "/api/quotes", {"total_amount": 100, "items": ITEMS}
    )
    print("  HTTP", status, "error:", bad.get("error"))
    show({k: bad.get(k) for k in ("message", "min_total", "max_total", "feasible_range")})
    expect(status == 422 and bad["error"] == "total_out_of_range", "越界返回 422 与错误码")
    expect(bad["feasible_range"] == {"min_total": 1900, "max_total": 3000}, "带回可行区间 [1900, 3000]")

    say("3. 作者林之远（PR-001）按所见金额 900 确认")
    status, conf = call(
        "POST", f"/api/quotes/{qno}/confirm", {"print_no": "PR-001", "amount": 900}
    )
    expect(status == 200 and conf["confirmed_count"] == 1, "PR-001 确认成功，进度 1/3")

    say("4. 改价：买家总价 2400 → 2300（价格输入不变）")
    status, revised = call(
        "PUT", f"/api/quotes/{qno}", {"total_amount": 2300, "items": ITEMS}
    )
    expect(status == 200, f"改价返回 200（实际 {status}）")
    for item in revised["items"]:
        print(f"  {item['print_no']} → 金额 {item['amount']}（确认={item['confirmed']}）")
    expect(line(revised, "PR-001")["amount"] == 900, "已确认的 PR-001 金额锁定为 900")
    expect(line(revised, "PR-002")["amount"] == 700, "未确认的 PR-002 重算为 700")
    expect(line(revised, "PR-003")["amount"] == 700, "未确认的 PR-003 重算为 700")
    expect(sum(i["amount"] for i in revised["items"]) == 2300, "新分摊合计 2300")

    say("5. 沈砚（PR-002）拿改价前看到的 750 确认 → 必须退回")
    status, stale = call(
        "POST", f"/api/quotes/{qno}/confirm", {"print_no": "PR-002", "amount": 750}
    )
    print("  HTTP", status, json.dumps(stale, ensure_ascii=False))
    expect(status == 409 and stale["error"] == "amount_changed", "旧金额确认返回 409 amount_changed")
    expect(stale["current_amount"] == 700 and stale["seen_amount"] == 750, "错误体带回所见/当前金额")
    status, conf2 = call(
        "POST", f"/api/quotes/{qno}/confirm", {"print_no": "PR-002", "amount": 700}
    )
    expect(status == 200 and conf2["confirmed_count"] == 2, "按最新金额 700 确认成功，进度 2/3")

    say("6. 再改价：总价 2300 → 2200（PR-001/PR-002 均已锁定）")
    status, revised2 = call(
        "POST", f"/api/quotes/{qno}/revise", {"total_amount": 2200, "items": ITEMS}
    )
    expect(status == 200, "POST /revise 改价成功")
    expect([line(revised2, n)["amount"] for n in ("PR-001", "PR-002", "PR-003")] == [900, 700, 600],
           "锁定 900/700，PR-003 重分为 600")
    status, stale3 = call(
        "POST", f"/api/quotes/{qno}/confirm", {"print_no": "PR-003", "amount": 750}
    )
    expect(status == 409 and stale3["current_amount"] == 600, "PR-003 旧金额 750 被退回，当前 600")
    status, conf3 = call(
        "POST", "/api/confirmations",
        {"quote_no": qno, "print_no": "PR-003", "amount": 600},
    )
    expect(status == 200 and conf3["confirmed_count"] == 3, "三要素端点确认 PR-003，进度 3/3")

    say("7. 全数确认 → 开收款单并查询开单时快照")
    status, receipt = call("POST", f"/api/quotes/{qno}/receipt")
    expect(status == 200, "开收款单返回 200")
    rcno = receipt["receipt_no"]
    print("  收款单号：", rcno, " 开单总价：", receipt["total_amount"])
    for item in receipt["items"]:
        print(f"  {item['print_no']} {item['artist']}：开单金额 {item['amount']}（折让 {item['discount']}）")
    expect([i["amount"] for i in receipt["items"]] == [900, 700, 600], "快照逐幅金额 [900,700,600]")

    status, fetched = call("GET", f"/api/receipts/{rcno}")
    expect(status == 200 and [i["amount"] for i in fetched["items"]] == [900, 700, 600],
           "凭单号查到同一快照")
    status, again = call("POST", f"/api/quotes/{qno}/receipt")
    expect(status == 200 and again["receipt_no"] == rcno and again["already_issued"] is True,
           "重复开单幂等返回原收款单")

    status, locked_revise = call(
        "PUT", f"/api/quotes/{qno}", {"total_amount": 2100, "items": ITEMS}
    )
    expect(status == 409 and locked_revise["error"] == "quote_receipted", "开单后改价被拒绝")

    say(f"演示完成：报价单 {qno}，收款单 {rcno}")
    print("  浏览器打开", BASE + "/docs 可在「合购报价」分组逐条交互演示。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        print(f"无法连接 {BASE}：{exc}", file=sys.stderr)
        raise SystemExit(2)

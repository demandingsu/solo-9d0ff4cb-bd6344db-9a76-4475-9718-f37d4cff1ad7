"""合购报价业务：建单分摊、改价锁确认、作者确认、全数确认后开收款单。

所有写操作都在 :meth:`Store.transaction` 的 ``BEGIN IMMEDIATE`` 事务内完成，
与清单/挂失等流程共用同一把串行化写锁：改价与确认不会交错，确认时读到的
金额就是生效金额。改价的分摊计算与全部校验都在写入前完成，任何失败都随
事务回滚，原报价（含已确认金额）原样保留。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

from .alloc import AllocationError, AllocItem, plan_quote
from .clock import Clock, to_iso
from .errors import ApiError
from .quote_models import (
    ConfirmationView,
    QuoteCreateRequest,
    QuoteItemView,
    QuoteReviseRequest,
    QuoteSummary,
    QuoteView,
    ReceiptItemView,
    ReceiptSummary,
    ReceiptView,
)
from .store import Store


class QuoteService:
    def __init__(self, store: Store, clock: Clock) -> None:
        self.store = store
        self.clock = clock

    def now(self) -> float:
        return self.clock.now_epoch()

    # ---- 视图组装 -------------------------------------------------------

    @staticmethod
    def _item_views(rows: list[sqlite3.Row]) -> list[QuoteItemView]:
        return [
            QuoteItemView(
                print_no=row["print_no"],
                title=row["title"],
                artist=row["artist"],
                list_price=row["list_price"],
                reserve_price=row["reserve_price"],
                amount=row["amount"],
                discount=row["discount"],
                at_floor=bool(row["at_floor"]),
                confirmed=bool(row["confirmed"]),
                confirmed_amount=row["confirmed_amount"],
                confirmed_at=(
                    to_iso(row["confirmed_at"])
                    if row["confirmed_at"] is not None
                    else None
                ),
            )
            for row in rows
        ]

    def _build_view(
        self, conn: sqlite3.Connection, quote_no: str
    ) -> QuoteView | None:
        quote = conn.execute(
            "SELECT * FROM quotes WHERE quote_no = ?", (quote_no,)
        ).fetchone()
        if quote is None:
            return None
        rows = conn.execute(
            "SELECT qi.*, p.title AS title, p.artist AS artist "
            "FROM quote_items qi "
            "LEFT JOIN prints p ON p.print_no = qi.print_no "
            "WHERE qi.quote_no = ? ORDER BY qi.position, qi.print_no",
            (quote_no,),
        ).fetchall()
        receipt = conn.execute(
            "SELECT receipt_no, issued_at FROM receipts WHERE quote_no = ?",
            (quote_no,),
        ).fetchone()
        items = self._item_views(rows)
        return QuoteView(
            quote_no=quote["quote_no"],
            status=quote["status"],
            total_amount=quote["total_amount"],
            list_total=quote["list_total"],
            reserve_total=quote["reserve_total"],
            discount_total=quote["list_total"] - quote["total_amount"],
            created_at=to_iso(quote["created_at"]),
            updated_at=to_iso(quote["updated_at"]),
            items=items,
            total_count=len(items),
            confirmed_count=sum(1 for item in items if item.confirmed),
            receipt=(
                ReceiptSummary(
                    receipt_no=receipt["receipt_no"],
                    issued_at=to_iso(receipt["issued_at"]),
                )
                if receipt is not None
                else None
            ),
        )

    def get_quote(self, quote_no: str) -> QuoteView:
        view = self.store.read(
            lambda conn: self._build_view(conn, quote_no)
        )
        if view is None:
            raise ApiError(404, "quote_not_found", f"报价单不存在: {quote_no}")
        return view

    def list_quotes(self) -> list[QuoteSummary]:
        def read(conn: sqlite3.Connection) -> list[QuoteSummary]:
            quotes = conn.execute(
                "SELECT * FROM quotes ORDER BY created_at DESC, quote_no DESC"
            ).fetchall()
            result: list[QuoteSummary] = []
            for quote in quotes:
                counts = conn.execute(
                    "SELECT COUNT(*) AS total, COALESCE(SUM(confirmed), 0) AS done "
                    "FROM quote_items WHERE quote_no = ?",
                    (quote["quote_no"],),
                ).fetchone()
                receipt = conn.execute(
                    "SELECT receipt_no FROM receipts WHERE quote_no = ?",
                    (quote["quote_no"],),
                ).fetchone()
                result.append(
                    QuoteSummary(
                        quote_no=quote["quote_no"],
                        status=quote["status"],
                        total_amount=quote["total_amount"],
                        list_total=quote["list_total"],
                        reserve_total=quote["reserve_total"],
                        total_count=int(counts["total"]),
                        confirmed_count=int(counts["done"]),
                        created_at=to_iso(quote["created_at"]),
                        updated_at=to_iso(quote["updated_at"]),
                        receipt_no=receipt["receipt_no"] if receipt else None,
                    )
                )
            return result

        return self.store.read(read)

    # ---- 建单 -----------------------------------------------------------

    def create_quote(self, body: QuoteCreateRequest) -> QuoteView:
        """校验在册画号与可行区间，整分分摊后落库。"""
        now = self.now()
        inputs = sorted(body.items, key=lambda item: item.print_no)
        with self.store.transaction() as conn:
            for item in inputs:
                if conn.execute(
                    "SELECT 1 FROM prints WHERE print_no = ?", (item.print_no,)
                ).fetchone() is None:
                    raise ApiError(
                        404,
                        "print_not_found",
                        f"画号不在册，不能选入合购报价: {item.print_no}",
                        print_no=item.print_no,
                    )
            try:
                plan = plan_quote(
                    [
                        AllocItem(
                            print_no=item.print_no,
                            list_price=item.list_price,
                            reserve_price=item.reserve_price,
                        )
                        for item in inputs
                    ],
                    body.total_amount,
                )
            except AllocationError as exc:
                # 总价越界 / 价格非法：不写任何数据，错误体带回可行区间。
                raise ApiError(422, exc.code, exc.message, **exc.details) from exc

            quote_no = f"Q-{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO quotes(quote_no, total_amount, list_total, reserve_total, "
                "status, created_at, updated_at) VALUES (?, ?, ?, ?, 'open', ?, ?)",
                (
                    quote_no,
                    body.total_amount,
                    sum(item.list_price for item in inputs),
                    sum(item.reserve_price for item in inputs),
                    now,
                    now,
                ),
            )
            for position, line in enumerate(plan):
                conn.execute(
                    "INSERT INTO quote_items(quote_no, print_no, list_price, reserve_price, "
                    "amount, discount, at_floor, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        quote_no,
                        line.print_no,
                        line.list_price,
                        line.reserve_price,
                        line.amount,
                        line.discount,
                        1 if line.at_floor else 0,
                        position,
                    ),
                )
            # 用同一事务连接组装响应：保证响应 exactly 是本次建单写入的状态，
            # 不被其他线程随后提交的改价覆盖（读己之写）。
            view = self._build_view(conn, quote_no)
            assert view is not None
            return view

    # ---- 改价 -----------------------------------------------------------

    def revise_quote(self, quote_no: str, body: QuoteReviseRequest) -> QuoteView:
        """改价并重算：已确认金额锁定，其余按同一规则分摊。

        任何校验/分摊失败都在写入前抛出，事务回滚，原报价完整保留。
        """
        now = self.now()
        new_inputs = sorted(body.items, key=lambda item: item.print_no)
        with self.store.transaction() as conn:
            quote = conn.execute(
                "SELECT * FROM quotes WHERE quote_no = ?", (quote_no,)
            ).fetchone()
            if quote is None:
                raise ApiError(404, "quote_not_found", f"报价单不存在: {quote_no}")
            if quote["status"] == "receipted":
                raise ApiError(
                    409,
                    "quote_receipted",
                    "收款单已开具，报价已归档，不能再改价",
                    receipt_no=conn.execute(
                        "SELECT receipt_no FROM receipts WHERE quote_no = ?",
                        (quote_no,),
                    ).fetchone()["receipt_no"],
                )

            old_rows = conn.execute(
                "SELECT * FROM quote_items WHERE quote_no = ? ORDER BY position",
                (quote_no,),
            ).fetchall()
            old_nos = sorted(row["print_no"] for row in old_rows)
            new_nos = sorted(item.print_no for item in new_inputs)
            if old_nos != new_nos:
                raise ApiError(
                    422,
                    "quote_print_set_changed",
                    "改价只能调整各幅标价/保底价与买家总价，不能增减画号；"
                    "更换画组请新建报价单",
                    old_print_nos=old_nos,
                    new_print_nos=new_nos,
                )
            for item in new_inputs:
                if conn.execute(
                    "SELECT 1 FROM prints WHERE print_no = ?", (item.print_no,)
                ).fetchone() is None:
                    raise ApiError(
                        404,
                        "print_not_found",
                        f"画号不在册: {item.print_no}",
                        print_no=item.print_no,
                    )

            # 已确认行：锁定作者确认时的金额；未确认行参与重算。
            locked = {
                row["print_no"]: int(row["confirmed_amount"])
                for row in old_rows
                if row["confirmed"] == 1
            }
            try:
                plan = plan_quote(
                    [
                        AllocItem(
                            print_no=item.print_no,
                            list_price=item.list_price,
                            reserve_price=item.reserve_price,
                        )
                        for item in new_inputs
                    ],
                    body.total_amount,
                    locked,
                )
            except AllocationError as exc:
                raise ApiError(422, exc.code, exc.message, **exc.details) from exc

            # 全部计算与校验通过后才开始写。
            plan_by_no = {line.print_no: line for line in plan}
            conn.execute(
                "UPDATE quotes SET total_amount = ?, list_total = ?, reserve_total = ?, "
                "updated_at = ? WHERE quote_no = ?",
                (
                    body.total_amount,
                    sum(item.list_price for item in new_inputs),
                    sum(item.reserve_price for item in new_inputs),
                    now,
                    quote_no,
                ),
            )
            for row in old_rows:
                line = plan_by_no[row["print_no"]]
                conn.execute(
                    "UPDATE quote_items SET list_price = ?, reserve_price = ?, "
                    "amount = ?, discount = ?, at_floor = ? WHERE id = ?",
                    (
                        line.list_price,
                        line.reserve_price,
                        line.amount,
                        line.discount,
                        1 if line.at_floor else 0,
                        row["id"],
                    ),
                )
                # confirmed / confirmed_amount / confirmed_at 不在更新列中：
                # 已确认金额被锁定，确认记录原样保留。
            # 同一事务内读回本次改价结果，响应与本次请求严格对应。
            view = self._build_view(conn, quote_no)
            assert view is not None
            return view

    # ---- 作者确认 -------------------------------------------------------

    def confirm_line(
        self, quote_no: str, print_no: str, seen_amount: int
    ) -> ConfirmationView:
        """作者凭报价单号、画号与所见金额确认。

        以确认生效瞬间库内的该幅金额为准：所见金额与当前金额不一致（通常是
        改价重算过）一律 409 退回，不写入确认。金额一致时确认并锁定该金额；
        重复提交相同三要素幂等返回。
        """
        now = self.now()
        with self.store.transaction() as conn:
            quote = conn.execute(
                "SELECT quote_no FROM quotes WHERE quote_no = ?", (quote_no,)
            ).fetchone()
            if quote is None:
                raise ApiError(404, "quote_not_found", f"报价单不存在: {quote_no}")
            item = conn.execute(
                "SELECT * FROM quote_items WHERE quote_no = ? AND print_no = ?",
                (quote_no, print_no),
            ).fetchone()
            if item is None:
                raise ApiError(
                    404,
                    "quote_item_not_found",
                    f"报价单 {quote_no} 中没有画号 {print_no}",
                    quote_no=quote_no,
                    print_no=print_no,
                )

            current_amount = int(item["amount"])
            if seen_amount != current_amount:
                raise ApiError(
                    409,
                    "amount_changed",
                    "所见金额与该幅当前生效金额不一致：报价可能已改价，"
                    "请刷新报价单后按最新金额确认",
                    quote_no=quote_no,
                    print_no=print_no,
                    seen_amount=seen_amount,
                    current_amount=current_amount,
                )

            already_confirmed = bool(item["confirmed"])
            if not already_confirmed:
                conn.execute(
                    "UPDATE quote_items SET confirmed = 1, confirmed_amount = ?, "
                    "confirmed_at = ? WHERE id = ?",
                    (seen_amount, now, item["id"]),
                )
                conn.execute(
                    "UPDATE quotes SET updated_at = ? WHERE quote_no = ?",
                    (now, quote_no),
                )
                confirmed_at = now
            else:
                # 已确认行的生效金额即锁定金额，与 seen_amount 相等才会走到这里。
                confirmed_at = item["confirmed_at"]

            counts = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(confirmed), 0) AS done "
                "FROM quote_items WHERE quote_no = ?",
                (quote_no,),
            ).fetchone()
            return ConfirmationView(
                quote_no=quote_no,
                print_no=print_no,
                amount=current_amount,
                already_confirmed=already_confirmed,
                confirmed_at=to_iso(confirmed_at),
                confirmed_count=int(counts["done"]),
                total_count=int(counts["total"]),
            )

    # ---- 收款单 ---------------------------------------------------------

    @staticmethod
    def _receipt_view(row: sqlite3.Row, already_issued: bool) -> ReceiptView:
        snapshot = json.loads(row["items_json"])
        return ReceiptView(
            receipt_no=row["receipt_no"],
            quote_no=row["quote_no"],
            total_amount=row["total_amount"],
            items=[ReceiptItemView(**item) for item in snapshot],
            issued_at=to_iso(row["issued_at"]),
            already_issued=already_issued,
        )

    def issue_receipt(self, quote_no: str) -> ReceiptView:
        """全数确认后开收款单；快照固化开单时的逐幅金额。

        对同一报价重复调用返回已开的收款单（幂等）。
        """
        now = self.now()
        with self.store.transaction() as conn:
            quote = conn.execute(
                "SELECT * FROM quotes WHERE quote_no = ?", (quote_no,)
            ).fetchone()
            if quote is None:
                raise ApiError(404, "quote_not_found", f"报价单不存在: {quote_no}")

            existing = conn.execute(
                "SELECT * FROM receipts WHERE quote_no = ?", (quote_no,)
            ).fetchone()
            if existing is not None:
                return self._receipt_view(existing, already_issued=True)

            rows = conn.execute(
                "SELECT qi.*, p.title AS title, p.artist AS artist "
                "FROM quote_items qi "
                "LEFT JOIN prints p ON p.print_no = qi.print_no "
                "WHERE qi.quote_no = ? ORDER BY qi.position, qi.print_no",
                (quote_no,),
            ).fetchall()
            pending = [row["print_no"] for row in rows if not row["confirmed"]]
            if pending:
                done = sum(1 for row in rows if row["confirmed"])
                raise ApiError(
                    409,
                    "not_all_confirmed",
                    "尚有作者未确认分到的金额；全数确认后才能开具收款单",
                    quote_no=quote_no,
                    pending_print_nos=pending,
                    confirmed_count=done,
                    total_count=len(rows),
                )

            # 开单快照：此后报价再怎么变化（且开单后已禁止改价），凭单号查到的
            # 永远是开单时刻的逐幅金额。
            snapshot = [
                {
                    "print_no": row["print_no"],
                    "title": row["title"],
                    "artist": row["artist"],
                    "list_price": row["list_price"],
                    "reserve_price": row["reserve_price"],
                    "amount": int(row["amount"]),
                    "discount": int(row["discount"]),
                    "at_floor": bool(row["at_floor"]),
                }
                for row in rows
            ]
            receipt_no = f"RC-{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO receipts(receipt_no, quote_no, total_amount, items_json, "
                "issued_at) VALUES (?, ?, ?, ?, ?)",
                (
                    receipt_no,
                    quote_no,
                    int(quote["total_amount"]),
                    json.dumps(snapshot, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                "UPDATE quotes SET status = 'receipted', updated_at = ? WHERE quote_no = ?",
                (now, quote_no),
            )
            receipt_row = conn.execute(
                "SELECT * FROM receipts WHERE receipt_no = ?", (receipt_no,)
            ).fetchone()
            return self._receipt_view(receipt_row, already_issued=False)

    def get_receipt(self, receipt_no: str) -> ReceiptView:
        row = self.store.read(
            lambda conn: conn.execute(
                "SELECT * FROM receipts WHERE receipt_no = ?", (receipt_no,)
            ).fetchone()
        )
        if row is None:
            raise ApiError(404, "receipt_not_found", f"收款单不存在: {receipt_no}")
        return self._receipt_view(row, already_issued=False)

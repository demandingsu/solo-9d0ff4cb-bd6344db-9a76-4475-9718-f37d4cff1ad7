"""合购报价 HTTP 接口。

流程：``GET /api/prints`` 选在册画号 → ``POST /api/quotes`` 建单（返回整分
分摊结果）→ 各作者按 ``GET /api/quotes/{quote_no}`` 看到的金额调
``POST /api/quotes/{quote_no}/confirm`` 确认 → 有改价则
``PUT /api/quotes/{quote_no}``（或 ``/revise``）重算，已确认金额锁定、
旧金额确认会被 409 退回 → 全数确认后 ``POST /api/quotes/{quote_no}/receipt``
开收款单 → ``GET /api/receipts/{receipt_no}`` 查开单时快照。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from .quote_models import (
    ConfirmationTicketRequest,
    ConfirmationView,
    QuoteConfirmRequest,
    QuoteCreateRequest,
    QuoteReviseRequest,
    QuoteSummary,
    QuoteView,
    ReceiptIssueRequest,
    ReceiptView,
)
from .quote_service import QuoteService

router = APIRouter(prefix="/api", tags=["合购报价"])


def _service(request: Request) -> QuoteService:
    return request.app.state.quote_service


@router.get(
    "/quotes",
    response_model=list[QuoteSummary],
    summary="列出全部合购报价单（含确认进度与收款单号）",
)
def list_quotes(request: Request) -> list[QuoteSummary]:
    return _service(request).list_quotes()


@router.post(
    "/quotes",
    response_model=QuoteView,
    status_code=201,
    summary="创建合购报价：按在册画号选画，填写各幅标价/保底价与买家总价",
    description=(
        "金额均为整数分。每幅分摊金额落在保底价与标价之间且合计等于买家总价；"
        "折让按标价比例分摊，触底后剩余折让在仍可降价的画间按标价重分，"
        "整分取整采用最大余数法（小数相同按画号升序）。"
        "买家总价超出保底合计~标价合计的可行区间时返回 422 与 `feasible_range`。"
    ),
)
def create_quote(body: QuoteCreateRequest, request: Request) -> QuoteView:
    return _service(request).create_quote(body)


@router.get(
    "/quotes/{quote_no}",
    response_model=QuoteView,
    summary="查询报价单：逐幅当前金额、触底标记与作者确认状态",
)
def get_quote(quote_no: str, request: Request) -> QuoteView:
    return _service(request).get_quote(quote_no)


@router.put(
    "/quotes/{quote_no}",
    response_model=QuoteView,
    summary="改价（PUT 全量提交）：锁住已确认金额，其余按同一规则重算",
    description=(
        "请求体与建单相同，画号集合不得变化。已确认行的金额锁定；"
        "未确认行按新的标价/保底价/总价重新分摊。"
        "若新价格无法容纳锁定金额或总价超出可行区间，返回 422 且原报价不变。"
        "收款单开具后报价归档，改价返回 409。"
    ),
)
def revise_quote_put(
    quote_no: str, body: QuoteReviseRequest, request: Request
) -> QuoteView:
    return _service(request).revise_quote(quote_no, body)


@router.post(
    "/quotes/{quote_no}/revise",
    response_model=QuoteView,
    summary="改价（POST 别名，请求体同 PUT）",
)
def revise_quote_post(
    quote_no: str, body: QuoteReviseRequest, request: Request
) -> QuoteView:
    return _service(request).revise_quote(quote_no, body)


@router.post(
    "/quotes/{quote_no}/confirm",
    response_model=ConfirmationView,
    summary="作者确认：路径带报价单号，体带画号与所见金额",
    description=(
        "以确认生效时该幅的当前金额为准：提交金额与当前金额不一致（如改价后）"
        "返回 409 `amount_changed` 并带回 `seen_amount`/`current_amount`，"
        "不写入确认。金额一致则确认并锁定；重复提交相同内容幂等。"
    ),
)
def confirm_quote_line(
    quote_no: str, body: QuoteConfirmRequest, request: Request
) -> ConfirmationView:
    return _service(request).confirm_line(quote_no, body.print_no, body.amount)


@router.post(
    "/confirmations",
    response_model=ConfirmationView,
    summary="作者确认（三要素请求体）：报价单号 + 画号 + 所见金额",
)
def confirm_by_ticket(
    body: ConfirmationTicketRequest, request: Request
) -> ConfirmationView:
    return _service(request).confirm_line(
        body.quote_no, body.print_no, body.amount
    )


@router.post(
    "/quotes/confirm",
    response_model=ConfirmationView,
    summary="作者确认（三要素请求体的另一种路径别名）",
)
def confirm_quote_ticket_alias(
    body: ConfirmationTicketRequest, request: Request
) -> ConfirmationView:
    return _service(request).confirm_line(
        body.quote_no, body.print_no, body.amount
    )


@router.post(
    "/quotes/{quote_no}/receipt",
    response_model=ReceiptView,
    summary="全数确认后开收款单；凭返回/查询的单号可查开单时逐幅金额",
    description=(
        "仍有作者未确认时返回 409 `not_all_confirmed` 与 `pending_print_nos`。"
        "收款单保存开单时刻的逐幅金额快照；对同一报价重复调用返回原收款单。"
    ),
)
def issue_receipt(quote_no: str, request: Request) -> ReceiptView:
    return _service(request).issue_receipt(quote_no)


@router.post(
    "/receipts",
    response_model=ReceiptView,
    summary="按报价单号开收款单（资源式别名，请求体 {quote_no}）",
)
def issue_receipt_by_quote(
    body: ReceiptIssueRequest, request: Request
) -> ReceiptView:
    return _service(request).issue_receipt(body.quote_no)


@router.get(
    "/receipts/{receipt_no}",
    response_model=ReceiptView,
    summary="凭收款单号查询开单时的逐幅金额快照",
)
def get_receipt(receipt_no: str, request: Request) -> ReceiptView:
    return _service(request).get_receipt(receipt_no)

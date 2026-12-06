"""合购报价 API 的请求与响应模型。

所有金额字段单位均为**整数分**（人民币分），不使用浮点。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_MONEY_CENTS = 10**12  # 10^12 分 = 100 亿元，足够展位演示与一般业务


class QuoteItemInput(BaseModel):
    """一幅选中的在册画及其价格填写。"""

    print_no: str = Field(
        ..., min_length=1, max_length=32, examples=["PR-001"],
        description="在册画号（GET /api/prints 可查）",
    )
    list_price: int = Field(
        ..., ge=0, le=MAX_MONEY_CENTS, examples=[1000],
        description="标价，整数分",
    )
    reserve_price: int = Field(
        ..., ge=0, le=MAX_MONEY_CENTS, examples=[900],
        description="保底价，整数分；不得高于标价",
    )

    @model_validator(mode="after")
    def _reserve_not_above_list(self) -> "QuoteItemInput":
        if self.reserve_price > self.list_price:
            raise ValueError("保底价不能高于标价")
        return self


class QuoteCreateRequest(BaseModel):
    """创建合购报价：选画 + 各幅标价/保底价 + 买家愿付总价。"""

    total_amount: int = Field(
        ..., ge=0, le=MAX_MONEY_CENTS, examples=[2400],
        description="买家愿付的总价，整数分；必须落在保底合计与标价合计之间",
    )
    items: list[QuoteItemInput] = Field(
        ..., min_length=1, max_length=50,
        examples=[
            {"print_no": "PR-001", "list_price": 1000, "reserve_price": 900},
            {"print_no": "PR-002", "list_price": 1000, "reserve_price": 500},
            {"print_no": "PR-003", "list_price": 1000, "reserve_price": 500},
        ],
    )

    @field_validator("items")
    @classmethod
    def _unique_print_nos(cls, value: list[QuoteItemInput]) -> list[QuoteItemInput]:
        print_nos = [item.print_no for item in value]
        if len(set(print_nos)) != len(print_nos):
            raise ValueError("同一张报价单中画号不能重复")
        return value


class QuoteReviseRequest(QuoteCreateRequest):
    """改价请求与建单同形：重报各幅标价/保底价与新总价。

    画号集合必须与原报价完全一致（增减画请新建报价单）；已确认的金额
    在服务端锁定，其余画按同一套分摊规则重算。
    """


class QuoteConfirmRequest(BaseModel):
    """作者在报价单页面看到某幅金额后发起的确认（报价单号在路径中）。"""

    print_no: str = Field(..., min_length=1, max_length=32, examples=["PR-001"])
    amount: int = Field(
        ..., ge=0, le=MAX_MONEY_CENTS, examples=[900],
        description="作者所见的该幅分摊金额，整数分；与当前生效金额不一致会被退回",
    )


class ConfirmationTicketRequest(BaseModel):
    """作者凭「报价单号 + 画号 + 所见金额」三要素确认。"""

    quote_no: str = Field(..., min_length=1, max_length=64, examples=["Q-3f9a..."])
    print_no: str = Field(..., min_length=1, max_length=32, examples=["PR-001"])
    amount: int = Field(..., ge=0, le=MAX_MONEY_CENTS, examples=[900])


class ReceiptIssueRequest(BaseModel):
    """以资源方式开收款单：请求体只带报价单号。"""

    quote_no: str = Field(..., min_length=1, max_length=64, examples=["Q-3f9a..."])


class QuoteItemView(BaseModel):
    """报价单中一幅画的当前分摊与确认状态。"""

    print_no: str
    title: str | None = None
    artist: str | None = None
    list_price: int
    reserve_price: int
    amount: int = Field(description="当前生效的分摊金额（作者分到/该幅成交价），整数分")
    discount: int = Field(description="相对标价的折让，整数分")
    at_floor: bool = Field(description="是否已触底（分摊金额等于保底价）")
    confirmed: bool
    confirmed_amount: int | None = Field(
        default=None, description="作者确认时锁定的金额；改价后该值不变"
    )
    confirmed_at: str | None = None


class ReceiptSummary(BaseModel):
    receipt_no: str
    issued_at: str


class QuoteView(BaseModel):
    quote_no: str
    status: Literal["open", "receipted"]
    total_amount: int
    list_total: int
    reserve_total: int
    discount_total: int
    created_at: str
    updated_at: str
    items: list[QuoteItemView]
    total_count: int
    confirmed_count: int
    receipt: ReceiptSummary | None = None


class QuoteSummary(BaseModel):
    quote_no: str
    status: Literal["open", "receipted"]
    total_amount: int
    list_total: int
    reserve_total: int
    total_count: int
    confirmed_count: int
    created_at: str
    updated_at: str
    receipt_no: str | None = None


class ConfirmationView(BaseModel):
    quote_no: str
    print_no: str
    amount: int = Field(description="本次确认生效的金额（等于当前分摊金额）")
    confirmed: bool = True
    already_confirmed: bool = Field(
        description="该幅此前已确认且金额一致：重复确认幂等返回"
    )
    confirmed_at: str
    confirmed_count: int
    total_count: int


class ReceiptItemView(BaseModel):
    """收款单中开单时刻的逐幅金额快照。"""

    print_no: str
    title: str | None = None
    artist: str | None = None
    list_price: int
    reserve_price: int
    amount: int
    discount: int
    at_floor: bool


class ReceiptView(BaseModel):
    receipt_no: str
    quote_no: str
    total_amount: int
    items: list[ReceiptItemView] = Field(description="开单时的逐幅金额快照，之后改价不影响本单")
    issued_at: str
    already_issued: bool = Field(
        default=False, description="同一报价重复开单时返回原收款单并置 true"
    )

"""合购报价的整分分摊算法（纯函数，无 IO，可独立单测）。

背景：几位作者合售一组版画，收银按各作者认可的分摊金额收款。所有金额单位
都是整数分。一次报价给出每幅画的标价 ``L_i``、保底价 ``R_i`` 与买家愿付的
总价 ``T``，要求每幅分摊金额 ``A_i`` 满足 ``R_i <= A_i <= L_i`` 且
``sum(A_i) = T``。

等价地定义折让 ``d_i = L_i - A_i``，则 ``0 <= d_i <= C_i = L_i - R_i``，
且 ``sum(d_i) = D = sum(L_i) - T``。分摊规则按题目依次为：

1. **按标价比例分摊折让**：先按 ``d_i = D * L_i / sum(L)`` 的比例分配，
   比例用 :class:`fractions.Fraction` 精确计算，绝不使用浮点。
2. **触底后重分**：某幅按比例应摊的折让达到/超过其可降空间 ``C_i`` 时，
   该幅触底，折让锁定为 ``C_i``（分摊金额正好等于保底价）；剩余折让在
   「还能降价的画」之间按各自标价重新比例分摊，迭代直到没有新的触底幅。
3. **折让只记整分 + 最大余数**：精确份额先向下取整；还差的 ``r`` 分
   （``r`` 等于各小数部分之和的整数部分，必小于幅数）给小数部分最大的
   ``r`` 幅各多减一分；小数部分相同按画号升序。

改价时，已确认的金额作为锁定值原样保留，只对未确认的画调用
:func:`allocate_discounts` 用同一套规则重算（见 :func:`plan_quote`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Mapping, Sequence


class AllocationError(ValueError):
    """分摊不可行或输入非法；``details`` 会原样进入 API 错误响应。"""

    def __init__(self, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class AllocItem:
    """一幅参与合购的画及其价格输入（均为整数分）。"""

    print_no: str
    list_price: int
    reserve_price: int


@dataclass(frozen=True)
class PlannedLine:
    """一幅画的最终分摊结果。"""

    print_no: str
    list_price: int
    reserve_price: int
    amount: int
    discount: int

    @property
    def at_floor(self) -> bool:
        """分摊金额是否正好压在保底价上。"""
        return self.amount == self.reserve_price


def validate_items(items: Sequence[AllocItem]) -> list[AllocItem]:
    """校验价格输入并按画号去重检查；返回原序列的列表形式。"""
    if not items:
        raise AllocationError("empty_quote", "报价至少需要选择一幅在册画")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item.print_no, str) or not item.print_no:
            raise AllocationError("invalid_print_no", "画号不能为空")
        if item.print_no in seen:
            raise AllocationError(
                "duplicate_print_in_quote",
                f"同一报价中画号重复: {item.print_no}",
                print_no=item.print_no,
            )
        seen.add(item.print_no)
        if not isinstance(item.list_price, int) or isinstance(item.list_price, bool):
            raise AllocationError("invalid_price", "标价必须是整数分", print_no=item.print_no)
        if not isinstance(item.reserve_price, int) or isinstance(item.reserve_price, bool):
            raise AllocationError("invalid_price", "保底价必须是整数分", print_no=item.print_no)
        if item.list_price < 0 or item.reserve_price < 0:
            raise AllocationError(
                "negative_price", "价格不能为负（单位：分）", print_no=item.print_no
            )
        if item.reserve_price > item.list_price:
            raise AllocationError(
                "reserve_above_list",
                f"{item.print_no} 的保底价 {item.reserve_price} 高于标价 {item.list_price}",
                print_no=item.print_no,
                list_price=item.list_price,
                reserve_price=item.reserve_price,
            )
    return list(items)


def feasible_bounds(items: Sequence[AllocItem]) -> tuple[int, int]:
    """整组画的可行总价区间 ``(保底合计, 标价合计)``。"""
    return (
        sum(item.reserve_price for item in items),
        sum(item.list_price for item in items),
    )


def _range_error(target_total: int, min_total: int, max_total: int) -> AllocationError:
    return AllocationError(
        "total_out_of_range",
        f"买家总价 {target_total} 分超出可行区间 "
        f"[{min_total}, {max_total}] 分（保底合计 {min_total}、标价合计 {max_total}）",
        min_total=min_total,
        max_total=max_total,
        target_total=target_total,
        feasible_range={"min_total": min_total, "max_total": max_total},
    )


def allocate_discounts(
    items: Sequence[AllocItem], target_total: int
) -> list[PlannedLine]:
    """对一组（全部未锁定的）画做整分分摊。

    ``target_total`` 是这组画分摊金额之和（整数分），必须落在
    ``[sum(R), sum(L)]`` 内。返回结果顺序与 ``items`` 一致；
    画号升序的平局判定在内部完成，不依赖调用方顺序。
    """
    items = validate_items(items)
    min_total, max_total = feasible_bounds(items)
    if target_total < min_total or target_total > max_total:
        raise _range_error(target_total, min_total, max_total)

    discount_total = max_total - target_total  # D：这组画要让出去的折让总额
    caps = [item.list_price - item.reserve_price for item in items]  # C_i

    # ---- 第一步：精确有理数的触底迭代（水位法） -------------------------
    exact: list[Fraction] = [Fraction(0) for _ in items]
    active = list(range(len(items)))
    remaining = discount_total  # 尚未分配的折让
    while active:
        list_sum = sum(items[i].list_price for i in active)
        if list_sum == 0:
            # 活跃画标价全为 0，则保底/可降空间也全为 0；可行性保证 remaining=0。
            for i in active:
                exact[i] = Fraction(caps[i])
            break
        raw = {
            i: Fraction(remaining * items[i].list_price, list_sum) for i in active
        }
        hits = [i for i in active if raw[i] >= caps[i]]
        if not hits:
            # 所有活跃幅的比例份额都在可降空间内，一轮分完。
            for i in active:
                exact[i] = raw[i]
            break
        hit_set = set(hits)
        # 触底幅锁定为最大可降折让， excess 留给其余画按标价重分。
        for i in hits:
            exact[i] = Fraction(caps[i])
            remaining -= caps[i]
        active = [i for i in active if i not in hit_set]

    # ---- 第二步：最大余数法把精确折让落成整分 ---------------------------
    floors = [value.numerator // value.denominator for value in exact]
    leftover = discount_total - sum(floors)
    if leftover < 0 or leftover >= len(items):  # 理论上 0 <= leftover < n
        raise AllocationError(
            "rounding_error", "整分取整余量异常", leftover=leftover
        )
    fractions = [exact[i] - floors[i] for i in range(len(items))]
    # 小数部分最大的优先；小数相同按画号升序（字符串序；预置画号为零填充）。
    ranking = sorted(
        range(len(items)),
        key=lambda i: (-fractions[i], items[i].print_no),
    )
    extra_cent = set(ranking[:leftover])

    planned: list[PlannedLine] = []
    for i, item in enumerate(items):
        discount = floors[i] + (1 if i in extra_cent else 0)
        if discount < 0 or discount > caps[i]:
            # 取整后仍不得突破保底价；算法推导保证不会发生，这里兜底。
            raise AllocationError(
                "allocation_bounds_violation",
                f"{item.print_no} 取整后折让 {discount} 超出可降空间 {caps[i]}",
                print_no=item.print_no,
            )
        amount = item.list_price - discount
        planned.append(
            PlannedLine(
                print_no=item.print_no,
                list_price=item.list_price,
                reserve_price=item.reserve_price,
                amount=amount,
                discount=discount,
            )
        )

    if sum(line.discount for line in planned) != discount_total:
        raise AllocationError("sum_mismatch", "折让合计与应摊折让不一致")
    if sum(line.amount for line in planned) != target_total:
        raise AllocationError("sum_mismatch", "分摊金额合计与买家总价不一致")
    return planned


def plan_quote(
    items: Sequence[AllocItem],
    total_amount: int,
    locked: Mapping[str, int] | None = None,
) -> list[PlannedLine]:
    """整单分摊：已确认画的金额锁定，其余画按同一套规则重算。

    - ``items``：本次（改价后的）全部画及标价/保底价。
    - ``total_amount``：买家愿付的整单总价。
    - ``locked``：``{画号: 已确认金额（分）}``；锁定金额必须仍落在该幅
      新的 ``[保底价, 标价]`` 内，否则抛 :class:`AllocationError`，
      调用方据此拒绝改价并保留原报价。

    返回按画号升序排列的逐幅结果，金额合计恰为 ``total_amount``。
    """
    items = validate_items(items)
    by_no = {item.print_no: item for item in items}
    locked_map = dict(locked or {})

    for print_no, locked_amount in locked_map.items():
        if print_no not in by_no:
            raise AllocationError(
                "locked_print_missing",
                f"已确认的画号 {print_no} 不在本次报价画组中",
                print_no=print_no,
            )
        item = by_no[print_no]
        if not (item.reserve_price <= locked_amount <= item.list_price):
            lo, hi = feasible_bounds(items)
            raise AllocationError(
                "locked_amount_out_of_range",
                f"{print_no} 已确认金额 {locked_amount} 分不在新价格区间 "
                f"[{item.reserve_price}, {item.list_price}] 内，改价被拒绝，原报价保留",
                print_no=print_no,
                locked_amount=locked_amount,
                list_price=item.list_price,
                reserve_price=item.reserve_price,
                feasible_range={"min_total": lo, "max_total": hi},
            )

    locked_total = sum(locked_map.values())
    free_items = [item for item in items if item.print_no not in locked_map]
    free_target = total_amount - locked_total

    if free_items:
        try:
            free_planned = allocate_discounts(free_items, free_target)
        except AllocationError as exc:
            # 把未锁定部分的可行区间换算成整单总价区间返回给调用方。
            min_total = locked_total + sum(i.reserve_price for i in free_items)
            max_total = locked_total + sum(i.list_price for i in free_items)
            raise AllocationError(
                exc.code,
                exc.message,
                min_total=min_total,
                max_total=max_total,
                target_total=total_amount,
                feasible_range={"min_total": min_total, "max_total": max_total},
            ) from exc
    else:
        # 全部画都已确认：没有可重算的部分，总价必须恰好等于锁定金额合计。
        if free_target != 0:
            raise _range_error(total_amount, locked_total, locked_total)
        free_planned = []

    planned: list[PlannedLine] = list(free_planned)
    for print_no, locked_amount in locked_map.items():
        item = by_no[print_no]
        planned.append(
            PlannedLine(
                print_no=print_no,
                list_price=item.list_price,
                reserve_price=item.reserve_price,
                amount=locked_amount,
                discount=item.list_price - locked_amount,
            )
        )

    planned.sort(key=lambda line: line.print_no)
    if sum(line.amount for line in planned) != total_amount:
        raise AllocationError("sum_mismatch", "整单分摊合计与买家总价不一致")
    return planned

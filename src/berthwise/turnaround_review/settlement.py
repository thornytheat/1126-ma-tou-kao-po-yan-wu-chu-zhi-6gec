"""滞港复核 · 交班结算单。

交班时把本班的等待保障费结成交班结算单，规则只有两类航次：

* 已签回执且本班已离港：用回执实测等待分钟与计划进泊对账，按差额补收或退还；
* 未签回执或本班未离港：只列待定，绝不按计划金额入账。

重跑同一班次必须幂等（已结金额不变、不重复计费）；交班前晚到的签报并入本期，
交班后晚到的签报只进下一班做应补应退，已交单据不回改。

本模块只依赖标准库，所有金额以「分」为整数单位，等待以「分钟」为整数单位。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from json import dumps
from typing import Iterable

# 结算行状态。
SETTLED = "已结"          # 已签且本班离港，差额已入账
PENDING_UNSIGNED = "待签"  # 回执未签，只列待定
PENDING_ONDOCK = "待离港"  # 本班尚未离港，只列待定
PENDING_NO_RECEIPT = "待回执"  # 计划在册但暂无回执，只列待定

# 差额方向。
SURCHARGE = "补收"   # 实测多于计划，需补收
REFUND = "退还"      # 实测少于计划，需退还
EVEN = "持平"        # 实测与计划一致
PENDING_DIRECTION = "待定"

# 晚到签报的归属。
IN_SHIFT = "并入本期"   # 交班前到达，随本班结算
NEXT_SHIFT = "转下一班"  # 交班后到达，只进下一班补收/退还


def guarantee_cents(wait_minutes: int, reefer_boxes: int, hourly_fee_cents: int) -> int:
    """等待保障费 = 等待分钟 × 冷藏箱 × 每箱每小时费率，按小时逐行向上取整。

    与 ``recheck.delayed_cost`` 的取整口径保持一致：分钟折小时向上取整。
    """
    if hourly_fee_cents < 0:
        raise ValueError("保障费率不可为负")
    if wait_minutes < 0:
        raise ValueError("等待分钟不可为负")
    if reefer_boxes < 0:
        raise ValueError("冷藏箱数不可为负")
    return (wait_minutes * reefer_boxes * hourly_fee_cents + 59) // 60


@dataclass(frozen=True, slots=True)
class SettlementItem:
    """结算单中的单个航次行，待定行的金额字段恒为 0。"""

    call: str
    status: str
    direction: str
    plan_wait: int
    actual_wait: int | None
    reefer_boxes: int
    plan_cents: int
    actual_cents: int
    delta_cents: int
    seal: str | None

    def __post_init__(self):
        if not isinstance(self.call, str) or not self.call.strip():
            raise ValueError("结算航次缺失")
        if self.status not in (SETTLED, PENDING_UNSIGNED, PENDING_ONDOCK, PENDING_NO_RECEIPT):
            raise ValueError("结算状态不被识别")
        if self.direction not in (SURCHARGE, REFUND, EVEN, PENDING_DIRECTION):
            raise ValueError("差额方向不被识别")
        if type(self.plan_wait) is not int or self.plan_wait < 0:
            raise ValueError("计划等待分钟越界")
        if self.actual_wait is not None and (type(self.actual_wait) is not int or self.actual_wait < 0):
            raise ValueError("实测等待分钟越界")
        if type(self.reefer_boxes) is not int or self.reefer_boxes < 0:
            raise ValueError("冷藏箱数越界")
        for name, value in (
            ("plan_cents", self.plan_cents),
            ("actual_cents", self.actual_cents),
            ("delta_cents", self.delta_cents),
        ):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} 须为非负整数金额")
        if self.status == SETTLED:
            if self.actual_wait is None or self.direction == PENDING_DIRECTION:
                raise ValueError("已结航次须有实测等待与差额方向")
            if self.delta_cents != abs(self.actual_cents - self.plan_cents):
                raise ValueError("差额金额与计划、实测金额不一致")
        else:
            # 待定行绝不能携带金额，也不能按计划金额预提。
            if self.actual_wait is not None or self.actual_cents or self.delta_cents:
                raise ValueError("待定航次不得入账")
            if self.direction != PENDING_DIRECTION:
                raise ValueError("待定航次差额方向须为待定")

    @property
    def is_settled(self) -> bool:
        return self.status == SETTLED

    @property
    def signed_departed(self) -> bool:
        """是否满足「已签且本班离港」的入账条件。"""
        return self.status == SETTLED

    def as_record(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ShiftSettlement:
    """一个班次一次交班产出的不可变结算单。"""

    shift_id: str
    closed_at: int
    items: tuple[SettlementItem, ...]
    settled_cents: int
    surcharge_cents: int
    refund_cents: int
    pending_calls: tuple[str, ...]
    digest: str

    def __post_init__(self):
        if not isinstance(self.shift_id, str) or not self.shift_id.strip():
            raise ValueError("班次标识缺失")
        if type(self.closed_at) is not int or self.closed_at < 0:
            raise ValueError("交班时点越界")
        settled = tuple(item for item in self.items if item.is_settled)
        pending = tuple(item.call for item in self.items if not item.is_settled)
        surcharge = sum(item.delta_cents for item in settled if item.direction == SURCHARGE)
        refund = sum(item.delta_cents for item in settled if item.direction == REFUND)
        if self.surcharge_cents != surcharge or self.refund_cents != refund:
            raise ValueError("补收或退还汇总与明细不一致")
        if self.settled_cents != sum(item.actual_cents for item in settled):
            raise ValueError("已结金额汇总与明细不一致")
        if tuple(self.pending_calls) != pending:
            raise ValueError("待定航次清单与明细不一致")
        if not isinstance(self.digest, str) or not self.digest:
            raise ValueError("结算单指纹缺失")

    @property
    def net_cents(self) -> int:
        """本班净应收（补收为正、退还为负）。"""
        return self.surcharge_cents - self.refund_cents

    @property
    def pending_count(self) -> int:
        return len(self.pending_calls)

    def as_record(self) -> dict:
        return {
            "shift_id": self.shift_id,
            "closed_at": self.closed_at,
            "settled_cents": self.settled_cents,
            "surcharge_cents": self.surcharge_cents,
            "refund_cents": self.refund_cents,
            "net_cents": self.net_cents,
            "pending_calls": list(self.pending_calls),
            "digest": self.digest,
            "items": [item.as_record() for item in self.items],
        }


def _direction(plan_cents: int, actual_cents: int) -> str:
    if actual_cents > plan_cents:
        return SURCHARGE
    if actual_cents < plan_cents:
        return REFUND
    return EVEN


def build_settlement(
    shift_id: str,
    closed_at: int,
    plans: Iterable,
    receipts: Iterable,
    reefers: dict[str, int],
    hourly_fee_cents: int,
) -> ShiftSettlement:
    """按交班时点把本班等待保障费结成交班结算单（纯函数）。

    ``plans`` 为 ``Booking`` 序列（仅 ``state == "安排靠泊"`` 的在册航次参与），
    ``receipts`` 为原始装卸签报字典（与 ``MooringNote`` 同字段，含 ``signed``、
    ``departed``、``seal``、``sequence``）。只采用交班前已离港的最新有效版次。

    本函数不保存任何状态：是否并入本期完全由 ``closed_at`` 与回执离港时点决定，
    因此同班次同输入重跑结果逐字节一致，幂等由调用方的台账保证。
    """
    if hourly_fee_cents < 0:
        raise ValueError("保障费率不可为负")
    # 交班前已离港的签报才可采信入账；其余回执只用于标注待定原因。
    latest = _latest_receipts_before(receipts, closed_at)
    onboard = _latest_receipts_any(receipts)
    items: list[SettlementItem] = []
    for booking in sorted(
        (row for row in plans if getattr(row, "state", None) == "安排靠泊"),
        key=lambda row: row.call,
    ):
        plan_wait = booking.wait or 0
        cold = int(reefers.get(booking.call, 0))
        plan_cents = guarantee_cents(plan_wait, cold, hourly_fee_cents)
        note = latest.get(booking.call)
        if note is None:
            # 暂无交班前可采信回执：本班未离港标待离港，其余标待回执，均不入账。
            open_note = onboard.get(booking.call)
            if open_note is not None and int(open_note["departed"]) > closed_at:
                status = PENDING_ONDOCK
                seal = open_note.get("seal")
            else:
                status = PENDING_NO_RECEIPT
                seal = None
            items.append(
                SettlementItem(
                    call=booking.call,
                    status=status,
                    direction=PENDING_DIRECTION,
                    plan_wait=plan_wait,
                    actual_wait=None,
                    reefer_boxes=cold,
                    plan_cents=plan_cents,
                    actual_cents=0,
                    delta_cents=0,
                    seal=seal,
                )
            )
            continue
        if not note["signed"]:
            items.append(
                SettlementItem(
                    call=booking.call,
                    status=PENDING_UNSIGNED,
                    direction=PENDING_DIRECTION,
                    plan_wait=plan_wait,
                    actual_wait=None,
                    reefer_boxes=cold,
                    plan_cents=plan_cents,
                    actual_cents=0,
                    delta_cents=0,
                    seal=note["seal"],
                )
            )
            continue
        actual_wait = _actual_wait_minutes(booking, note)
        actual_cents = guarantee_cents(actual_wait, cold, hourly_fee_cents)
        direction = _direction(plan_cents, actual_cents)
        items.append(
            SettlementItem(
                call=booking.call,
                status=SETTLED,
                direction=direction,
                plan_wait=plan_wait,
                actual_wait=actual_wait,
                reefer_boxes=cold,
                plan_cents=plan_cents,
                actual_cents=actual_cents,
                delta_cents=abs(actual_cents - plan_cents),
                seal=note["seal"],
            )
        )
    return _assemble(shift_id, closed_at, tuple(items))


def _actual_wait_minutes(booking, note: dict) -> int:
    """实测等待分钟 = 实际进泊相对计划进泊的延后，提前进泊按 0 计。"""
    delay = int(note["moored"]) - int(booking.moor)
    return max(0, delay)


def _latest_receipts_before(receipts: Iterable, closed_at: int) -> dict[str, dict]:
    """交班前已离港的签报，按航次取最新版次；同版多条互相冲突则整航次不采信。"""
    by_call: dict[str, list[dict]] = {}
    for raw in receipts:
        note = dict(raw)
        if int(note["departed"]) > closed_at:
            continue  # 本班未离港，交班前不进结算
        by_call.setdefault(note["call"], []).append(note)
    chosen: dict[str, dict] = {}
    for call, parts in by_call.items():
        edition = max(int(note["sequence"]) for note in parts)
        versions = [note for note in parts if int(note["sequence"]) == edition]
        # 同版多条即「签报同效冲突」，与 handover_log.index_confirmed 一致，不任取。
        if len(versions) > 1:
            continue
        chosen[call] = versions[0]
    return chosen


def _latest_receipts_any(receipts: Iterable) -> dict[str, dict]:
    """不限离港时点，按航次取最新版次；同版冲突则整航次不采信。"""
    by_call: dict[str, list[dict]] = {}
    for raw in receipts:
        note = dict(raw)
        by_call.setdefault(note["call"], []).append(note)
    chosen: dict[str, dict] = {}
    for call, parts in by_call.items():
        edition = max(int(note["sequence"]) for note in parts)
        versions = [note for note in parts if int(note["sequence"]) == edition]
        if len(versions) > 1:
            continue
        chosen[call] = versions[0]
    return chosen


def _assemble(shift_id: str, closed_at: int, items: tuple[SettlementItem, ...]) -> ShiftSettlement:
    settled = tuple(item for item in items if item.is_settled)
    record = [
        shift_id,
        closed_at,
        [item.as_record() for item in sorted(items, key=lambda item: item.call)],
    ]
    digest = sha256(
        dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return ShiftSettlement(
        shift_id=shift_id,
        closed_at=closed_at,
        items=tuple(sorted(items, key=lambda item: item.call)),
        settled_cents=sum(item.actual_cents for item in settled),
        surcharge_cents=sum(item.delta_cents for item in settled if item.direction == SURCHARGE),
        refund_cents=sum(item.delta_cents for item in settled if item.direction == REFUND),
        pending_calls=tuple(item.call for item in items if not item.is_settled),
        digest=digest,
    )


@dataclass(frozen=True, slots=True)
class LateArrival:
    """交班后才到的签报：不回改已交单，只追加应补应退。"""

    call: str
    shift_id: str
    placement: str
    direction: str
    delta_cents: int
    seal: str | None

    def as_record(self) -> dict:
        return asdict(self)


class SettlementLedger:
    """跨班次的结算台账，负责幂等与晚到签报归属。

    每个班次只允许结算一次：重复提交同一班次返回首份结算单，已结金额不变、
    不重复计费。交班前到达的回执已在 ``build_settlement`` 内并入本期；交班后
    才出现的回执由 :meth:`record_late` 判定，只进下一班做应补应退。
    """

    def __init__(self) -> None:
        self._shifts: dict[str, ShiftSettlement] = {}
        self._sealed_calls: dict[str, str] = {}   # call -> 已结算班次
        self._late: list[LateArrival] = []

    def close_shift(
        self,
        shift_id: str,
        closed_at: int,
        plans: Iterable,
        receipts: Iterable,
        reefers: dict[str, int],
        hourly_fee_cents: int,
    ) -> ShiftSettlement:
        existing = self._shifts.get(shift_id)
        if existing is not None:
            # 重跑同一班次：直接回放首份结果，已结金额不变、不重复计费。
            return existing
        settlement = build_settlement(
            shift_id, closed_at, plans, receipts, reefers, hourly_fee_cents
        )
        # 已在更早班次结清的航次不得在本班再次入账，防止跨班次重复计费；
        # 上一班只列待定（未结清）的航次不在密封册内，允许在本班正式结算。
        repeated = sorted(
            item.call for item in settlement.items if item.is_settled and item.call in self._sealed_calls
        )
        if repeated:
            raise ValueError(f"航次已在早前班次结清，不得重复计费：{', '.join(repeated)}")
        self._shifts[shift_id] = settlement
        for item in settlement.items:
            if item.is_settled:
                self._sealed_calls[item.call] = shift_id
        return settlement

    def record_late(
        self,
        shift_id: str,
        note: dict,
        plans: Iterable,
        reefers: dict[str, int],
        hourly_fee_cents: int,
    ) -> LateArrival:
        """登记一条晚到签报。

        若该航次所属班次尚未交班（交班前到达），应并入本期重算，返回
        ``IN_SHIFT`` 且不产生追加差额；若班次已交班，则冻结原单，只把应补应退
        追加到下一班，返回 ``NEXT_SHIFT``。未签或未离港的晚到签报不产生金额。
        """
        settlement = self._shifts.get(shift_id)
        if settlement is None:
            raise ValueError("晚到签报须归属一个已登记的班次")
        call = note["call"]
        plan = next((row for row in plans if row.call == call), None)
        if plan is None or getattr(plan, "state", None) != "安排靠泊":
            raise ValueError("晚到签报找不到在册靠泊计划")
        cold = int(reefers.get(call, 0))
        plan_cents = guarantee_cents(plan.wait or 0, cold, hourly_fee_cents)
        # 交班前到达：本就该并入本期，提示调用方重算，不做追加。
        if int(note["departed"]) <= settlement.closed_at:
            arrival = LateArrival(call, shift_id, IN_SHIFT, PENDING_DIRECTION, 0, note.get("seal"))
            self._late.append(arrival)
            return arrival
        # 交班后到达：原单已冻结。未签或仍未离港则继续挂待定，不产生金额。
        if not note.get("signed"):
            arrival = LateArrival(call, shift_id, NEXT_SHIFT, PENDING_DIRECTION, 0, note.get("seal"))
            self._late.append(arrival)
            return arrival
        actual_wait = max(0, int(note["moored"]) - int(plan.moor))
        actual_cents = guarantee_cents(actual_wait, cold, hourly_fee_cents)
        direction = _direction(plan_cents, actual_cents)
        arrival = LateArrival(
            call=call,
            shift_id=shift_id,
            placement=NEXT_SHIFT,
            direction=direction,
            delta_cents=abs(actual_cents - plan_cents),
            seal=note.get("seal"),
        )
        self._late.append(arrival)
        return arrival

    def settlement(self, shift_id: str) -> ShiftSettlement | None:
        return self._shifts.get(shift_id)

    def late_arrivals(self, shift_id: str | None = None) -> tuple[LateArrival, ...]:
        if shift_id is None:
            return tuple(self._late)
        return tuple(item for item in self._late if item.shift_id == shift_id)

    def is_sealed(self, call: str) -> bool:
        return call in self._sealed_calls

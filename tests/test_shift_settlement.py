"""交班结算单规则测试。

覆盖需求中的硬不变量：
* 已签且本班离港才按计划/实测差额补收或退还；
* 未签或本班未离港只列待定，不按计划金额入账；
* 重跑同一班次已结金额不变、不重复计费；
* 交班前晚到签报并入本期，交班后晚到签报只进下一班补收/退还，不回改已交单。
"""

import pytest

from berthwise.berth_assignment.contracts import Booking
from berthwise.turnaround_review.settlement import (
    EVEN,
    IN_SHIFT,
    NEXT_SHIFT,
    PENDING_NO_RECEIPT,
    PENDING_ONDOCK,
    PENDING_UNSIGNED,
    REFUND,
    SETTLED,
    SURCHARGE,
    SettlementLedger,
    build_settlement,
    guarantee_cents,
)


def booking(key="J9", wait=15, moor=100, **adjust):
    row = dict(
        call=key, berth="K1", moor=moor, sail=None if moor is None else moor + 60,
        wait=wait, state="安排靠泊", reason="", cranes=3, margin=0.6,
    )
    row.update(adjust)
    return Booking(**row)


def receipt(key="J9", signed=True, departed=200, moored=120, sequence=1, **adjust):
    row = dict(
        call=key, berth="K1", sequence=sequence, moored=moored,
        started=moored + 5, ended=moored + 40, departed=departed,
        cranes=3, signed=signed, lifted=70, seal="桩簿-41",
    )
    row.update(adjust)
    return row


REEFERS = {"J9": 8, "K7": 10}
FEE = 600  # 每冷藏箱每小时 600 分


def test_guarantee_fee_rounds_up_per_line_like_delayed_cost():
    # 13 分钟 × 11 箱 × 20 费率，与 recheck.delayed_cost 同口径：48 分。
    assert guarantee_cents(13, 11, 20) == 48
    assert guarantee_cents(0, 8, FEE) == 0
    with pytest.raises(ValueError, match="费率"):
        guarantee_cents(1, 1, -1)
    with pytest.raises(ValueError, match="等待"):
        guarantee_cents(-1, 1, FEE)


def test_signed_departed_receipt_reconciles_by_delta():
    # 计划等待 15 分；实测进泊 120 vs 计划 100，实测等待 20 分 → 补收。
    plans = [booking(wait=15)]
    settlement = build_settlement("S1", 300, plans, [receipt(moored=120)], REEFERS, FEE)
    item = settlement.items[0]
    assert item.status == SETTLED and item.direction == SURCHARGE
    assert item.plan_wait == 15 and item.actual_wait == 20
    assert item.plan_cents == guarantee_cents(15, 8, FEE)
    assert item.actual_cents == guarantee_cents(20, 8, FEE)
    assert item.delta_cents == item.actual_cents - item.plan_cents
    assert settlement.settled_cents == item.actual_cents
    assert settlement.surcharge_cents == item.delta_cents and settlement.refund_cents == 0


def test_earlier_mooring_generates_refund_not_negative_wait():
    # 实际进泊早于计划：实测等待按 0 计，计划费用全额退还。
    plans = [booking(wait=15, moor=100)]
    settlement = build_settlement("S1", 300, plans, [receipt(moored=90)], REEFERS, FEE)
    item = settlement.items[0]
    assert item.actual_wait == 0 and item.direction == REFUND
    assert item.actual_cents == 0
    assert item.delta_cents == item.plan_cents
    assert settlement.refund_cents == item.plan_cents and settlement.net_cents == -item.plan_cents


def test_equal_fee_is_even_with_zero_delta():
    plans = [booking(wait=20, moor=100)]
    settlement = build_settlement("S1", 300, plans, [receipt(moored=120)], REEFERS, FEE)
    item = settlement.items[0]
    assert item.direction == EVEN and item.delta_cents == 0
    assert settlement.surcharge_cents == 0 and settlement.refund_cents == 0


def test_unsigned_receipt_is_pending_and_never_booked():
    plans = [booking(wait=15)]
    settlement = build_settlement("S1", 300, plans, [receipt(signed=False)], REEFERS, FEE)
    item = settlement.items[0]
    assert item.status == PENDING_UNSIGNED
    assert item.actual_wait is None and item.actual_cents == 0 and item.delta_cents == 0
    assert settlement.settled_cents == 0 and settlement.pending_calls == ("J9",)
    assert settlement.pending_count == 1


def test_not_departed_within_shift_is_pending_even_if_signed():
    # 已签但本班未离港（departed > 交班时点）：只列待离港，不入账。
    plans = [booking(wait=15)]
    receipts = [receipt(signed=True, departed=420)]
    settlement = build_settlement("S1", 300, plans, receipts, REEFERS, FEE)
    item = settlement.items[0]
    assert item.status == PENDING_ONDOCK
    assert item.actual_cents == 0 and item.delta_cents == 0
    assert settlement.settled_cents == 0 and settlement.pending_calls == ("J9",)


def test_missing_receipt_is_pending_without_plan_amount_booked():
    settlement = build_settlement("S1", 300, [booking(wait=15)], [], REEFERS, FEE)
    item = settlement.items[0]
    assert item.status == PENDING_NO_RECEIPT
    # 计划金额仅作对账参照列示，不进已结金额。
    assert item.plan_cents > 0 and item.actual_cents == 0 and item.delta_cents == 0
    assert settlement.settled_cents == 0


def test_pending_item_contract_rejects_any_booked_amount():
    from berthwise.turnaround_review.settlement import SettlementItem

    with pytest.raises(ValueError, match="待定"):
        SettlementItem(
            call="J9", status=PENDING_UNSIGNED, direction="待定", plan_wait=15,
            actual_wait=None, reefer_boxes=8, plan_cents=100, actual_cents=0,
            delta_cents=100, seal=None,
        )


def test_only_assigned_bookings_participate():
    plans = [booking(), booking("K7", state="继续候泊", berth=None, moor=None, sail=None, wait=None)]
    settlement = build_settlement("S1", 300, plans, [receipt(), receipt("K7")], REEFERS, FEE)
    assert [item.call for item in settlement.items] == ["J9"]


def test_same_shift_replay_is_idempotent():
    ledger = SettlementLedger()
    plans = [booking(wait=15)]
    receipts = [receipt(moored=120)]
    first = ledger.close_shift("S1", 300, plans, receipts, REEFERS, FEE)
    # 重跑同一班次：即便再传一遍相同回执，也返回首份单据且金额不变。
    second = ledger.close_shift("S1", 300, plans, receipts, REEFERS, FEE)
    assert second is first
    assert second.digest == first.digest
    assert second.settled_cents == first.settled_cents
    assert ledger.settlement("S1").settled_cents == first.settled_cents


def test_replay_does_not_double_charge_across_ledger():
    ledger = SettlementLedger()
    plans = [booking(wait=15)]
    ledger.close_shift("S1", 300, plans, [receipt(moored=120)], REEFERS, FEE)
    # 试图把已结清航次放进下一班再次结算，应被拦截而非重复计费。
    with pytest.raises(ValueError, match="重复计费"):
        ledger.close_shift("S2", 600, plans, [receipt(moored=120)], REEFERS, FEE)


def test_late_receipt_before_close_merges_into_current_shift():
    ledger = SettlementLedger()
    plans = [booking(wait=15)]
    # 交班时该回执尚未出现 → 先列待定。
    first = ledger.close_shift("S1", 300, plans, [], REEFERS, FEE)
    assert first.pending_calls == ("J9",) and first.settled_cents == 0
    # 交班前晚到（离港时点早于交班时点）：并入本期，不产生转下一班追加。
    late = ledger.record_late("S1", receipt(departed=260, moored=120), plans, REEFERS, FEE)
    assert late.placement == IN_SHIFT and late.delta_cents == 0
    rebuilt = build_settlement("S1", 300, plans, [receipt(departed=260, moored=120)], REEFERS, FEE)
    assert rebuilt.items[0].status == SETTLED


def test_late_receipt_after_close_only_appends_to_next_shift():
    ledger = SettlementLedger()
    plans = [booking(wait=15, moor=100)]
    sealed = ledger.close_shift("S1", 300, plans, [], REEFERS, FEE)
    assert sealed.settled_cents == 0
    # 交班后晚到的已签回执（离港晚于交班时点）：原单不回改，只追加应补。
    late = ledger.record_late("S1", receipt(departed=340, moored=125), plans, REEFERS, FEE)
    assert late.placement == NEXT_SHIFT and late.direction == SURCHARGE
    expected = guarantee_cents(25, 8, FEE) - guarantee_cents(15, 8, FEE)
    assert late.delta_cents == expected
    # 已交单据保持冻结。
    assert ledger.settlement("S1").digest == sealed.digest
    assert ledger.settlement("S1").settled_cents == 0
    assert ledger.late_arrivals("S1")[0] is late


def test_late_unsigned_receipt_carries_no_amount():
    ledger = SettlementLedger()
    plans = [booking(wait=15)]
    ledger.close_shift("S1", 300, plans, [], REEFERS, FEE)
    late = ledger.record_late("S1", receipt(departed=340, signed=False), plans, REEFERS, FEE)
    assert late.placement == NEXT_SHIFT and late.direction == "待定" and late.delta_cents == 0


def test_pending_from_prior_shift_settles_in_next_shift_once():
    ledger = SettlementLedger()
    plans_s1 = [booking(wait=15)]
    # 上一班未离港，只列待离港、未结清。
    s1 = ledger.close_shift("S1", 300, plans_s1, [receipt(departed=420)], REEFERS, FEE)
    assert s1.pending_calls == ("J9",) and not ledger.is_sealed("J9")
    # 下一班该航次已签且已离港：允许正式结算，且只结一次。
    s2 = ledger.close_shift("S2", 600, plans_s1, [receipt(departed=420, moored=120)], REEFERS, FEE)
    assert s2.items[0].status == SETTLED and ledger.is_sealed("J9")
    with pytest.raises(ValueError, match="重复计费"):
        ledger.close_shift("S3", 900, plans_s1, [receipt(departed=420, moored=120)], REEFERS, FEE)


def test_latest_revision_wins_and_same_edition_conflict_is_ignored():
    plans = [booking(wait=15, moor=100)]
    old = receipt(moored=110, sequence=1, lifted=70)
    new = receipt(moored=130, sequence=2, lifted=85)
    settlement = build_settlement("S1", 300, plans, [old, new], REEFERS, FEE)
    assert settlement.items[0].actual_wait == 30  # 取 sequence=2
    # 同版两条互相冲突 → 整航次不采信，回退为待定。
    conflict = dict(new, lifted=86)
    dropped = build_settlement("S1", 300, plans, [old, new, conflict], REEFERS, FEE)
    assert dropped.items[0].status != SETTLED and dropped.settled_cents == 0


def test_settlement_is_deterministic_and_order_invariant():
    plans = [booking(), booking("K7", wait=22, moor=100)]
    notes = [receipt(), receipt("K7", moored=130)]
    a = build_settlement("S1", 300, plans, notes, REEFERS, FEE)
    b = build_settlement("S1", 300, plans[::-1], notes[::-1], REEFERS, FEE)
    assert a.digest == b.digest and a.as_record() == b.as_record()


def test_mixed_batch_aggregates_surcharge_refund_and_pending():
    # J9 补收、K7 退还、L3 未签待定。
    plans = [
        booking("J9", wait=15, moor=100),
        booking("K7", wait=30, moor=100),
        booking("L3", wait=10, moor=100),
    ]
    reefers = {**REEFERS, "L3": 5}
    receipts = [
        receipt("J9", moored=120),            # 实测 20 > 15 补收
        receipt("K7", moored=110),            # 实测 10 < 30 退还
        receipt("L3", signed=False),          # 未签待定
    ]
    settlement = build_settlement("S1", 300, plans, receipts, reefers, FEE)
    by_call = {item.call: item for item in settlement.items}
    assert by_call["J9"].direction == SURCHARGE
    assert by_call["K7"].direction == REFUND
    assert by_call["L3"].status == PENDING_UNSIGNED
    assert settlement.pending_calls == ("L3",)
    assert settlement.surcharge_cents == by_call["J9"].delta_cents
    assert settlement.refund_cents == by_call["K7"].delta_cents
    assert settlement.settled_cents == by_call["J9"].actual_cents + by_call["K7"].actual_cents
    assert settlement.net_cents == settlement.surcharge_cents - settlement.refund_cents

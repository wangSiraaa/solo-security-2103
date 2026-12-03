"""Counter billing service layered on the hand-off ledger.

One contract, ``counter_billing_v1``.  This module only *reads* the repair
ledger produced by the existing ``input`` / ``receipt_record`` entry points:

* The **metering post** derives a reviewable "completed quantity" from the
  read_sample entries that are genuinely accepted (``formal`` / ``formal_claim``)
  on a named work order, along with the arriving fixture snapshots and the
  reversal history.  Two records that merely *display the same sample number*
  are charged only when each is backed by its own accepted operation; a record
  reversed by a late reset receipt stops being chargeable.
* The **billing counter** owns quotes, collected receipts (联单), promised
  latest-refund time and an independent capped refund reserve.  Real credit is
  moved between customer accounts and the counter cash account, and every real
  movement (or release) writes a voucher.

Settlement timings are parameters of the single contract, not separate
contracts:

* ``hold``  - park customer credit on an open reservation and wait for the
  expected reset receipts to be reconciled (and the shift's metering to be
  closed) before actually charging; unused held credit is released.
* ``charge_first`` - charge off currently accepted formal readings right away,
  parking the still-reversible amount in the refund reserve; a late reversal
  refunds the difference to the original account.
"""

from __future__ import annotations

from typing import Any

from .core import HandOffError, JSONDict, _audit, now_iso

CONTRACT = "counter_billing_v1"
COUNTER_ACCOUNT = "COUNTER-CASH"

CHARGEABLE_STATUSES = {"formal", "formal_claim"}


def _billing(state: JSONDict) -> JSONDict:
    b = state.setdefault("billing", {})
    b.setdefault("contract", CONTRACT)
    b.setdefault("currency", "CREDIT")
    b.setdefault("accounts", {})
    b.setdefault("quotes", {})
    b.setdefault("reservations", {})
    b.setdefault("receipts", [])
    b.setdefault("vouchers", [])
    b.setdefault("refund_reserve", {"balance": 0.0, "cap": 1000.0})
    b.setdefault("shift", {"closed": False, "closed_seq": None})
    b.setdefault(
        "counters",
        {"account": 0, "quote": 0, "reservation": 0, "receipt": 0, "voucher": 0},
    )
    return b


def _next(state: JSONDict, key: str, prefix: str) -> str:
    b = _billing(state)
    b["counters"][key] = b["counters"].get(key, 0) + 1
    return f"{prefix}-{b['counters'][key]}"


def _money(value: Any) -> float:
    return round(float(value), 2)


def _flag(args: JSONDict, key: str, default: bool) -> bool:
    """Boolean arg that treats an absent or explicit ``None`` CLI flag as default."""
    value = args.get(key)
    return default if value is None else bool(value)


def _counter_account(state: JSONDict) -> JSONDict:
    b = _billing(state)
    acct = b["accounts"].get(COUNTER_ACCOUNT)
    if not acct:
        acct = {
            "id": COUNTER_ACCOUNT,
            "owner": "counter_cash",
            "balance": 0.0,
            "reserved": 0.0,
            "created_seq": state["seq"] + 1,
        }
        b["accounts"][COUNTER_ACCOUNT] = acct
    return acct


def _available(acct: JSONDict) -> float:
    """Credit a customer may actually spend; held credit is not free to use."""
    return _money(float(acct["balance"]) - float(acct.get("reserved", 0.0)))


def _metering(state: JSONDict, order_id: str, expected_receipts: list[str] | None = None) -> JSONDict:
    """Reviewable completed quantity and metering cutoff for one work order."""
    expected = list(expected_receipts or [])
    entries = [
        e
        for e in state["entries"]
        if e.get("order_id") == order_id and e.get("capability") == "read_sample"
    ]
    counted = [e for e in entries if e.get("status") in CHARGEABLE_STATUSES]
    reversed_entries = [e for e in entries if e.get("status") == "reversed"]

    per_operation = [
        {
            "entry_id": e["id"],
            "value": e.get("value"),
            "status": e.get("status"),
            "seq": e.get("seq"),
            "fixture": (e.get("fixture") or {}).get("id"),
            "pattern": (e.get("fixture") or {}).get("pattern_id"),
            "locked_at_arrival": (e.get("fixture") or {}).get("locked"),
        }
        for e in counted
    ]

    groups: dict[str, JSONDict] = {}
    for e in entries:
        key = str(e.get("value"))
        g = groups.setdefault(
            key,
            {
                "value": e.get("value"),
                "visible_records": 0,
                "chargeable_operations": 0,
                "reversed_records": 0,
            },
        )
        g["visible_records"] += 1
        if e.get("status") in CHARGEABLE_STATUSES:
            g["chargeable_operations"] += 1
        elif e.get("status") == "reversed":
            g["reversed_records"] += 1

    reconciled: list[str] = []
    pending: list[str] = []
    for rid in expected:
        receipt = next((r for r in state["receipts"] if r["id"] == rid), None)
        if receipt and receipt.get("status", "completed") == "completed":
            reconciled.append(rid)
        else:
            pending.append(rid)

    reversal_history: list[JSONDict] = []
    order = state["orders"].get(order_id, {})
    for rev in order.get("reversals", []):
        reversal_history.append(dict(rev))
    for e in reversed_entries:
        reversal_history.append({"entry_id": e["id"], "detail": e.get("reversal")})

    return {
        "order_id": order_id,
        "completed_quantity": len(counted),
        "per_operation": per_operation,
        "reversed_operations": [
            {"entry_id": e["id"], "value": e.get("value"), "reversal": e.get("reversal")}
            for e in reversed_entries
        ],
        "same_value_groups": list(groups.values()),
        "reversal_history": reversal_history,
        "cutoff": {
            "seq": state["seq"],
            "at": now_iso(),
            "expected_receipts": expected,
            "reconciled_receipts": reconciled,
            "pending_receipts": pending,
            "receipts_reconciled": not pending,
        },
    }


def _require_quote(state: JSONDict, quote_id: str) -> JSONDict:
    quote = _billing(state)["quotes"].get(quote_id)
    if not quote:
        raise HandOffError("unknown_quote", f"quote {quote_id} not found")
    return quote


def _require_reservation(state: JSONDict, reservation_id: str) -> JSONDict:
    res = _billing(state)["reservations"].get(reservation_id)
    if not res:
        raise HandOffError("unknown_reservation", f"reservation {reservation_id} not found")
    return res


def _reservation_account(state: JSONDict, res: JSONDict) -> tuple[JSONDict, str]:
    b = _billing(state)
    account_id = res.get("account") or b["quotes"].get(res["quote_id"], {}).get("account")
    acct = b["accounts"].get(account_id) if account_id else None
    if not acct:
        raise HandOffError("unknown_account", f"account {account_id} not found")
    return acct, account_id


def _amount_for(res: JSONDict, metering: JSONDict) -> float:
    return _money(metering["completed_quantity"] * float(res["unit_price"]))


def _voucher(
    state: JSONDict,
    kind: str,
    res: JSONDict,
    detail: JSONDict,
    args: JSONDict | None = None,
    funds_moved: bool = True,
) -> JSONDict:
    b = _billing(state)
    vid = _next(state, "voucher", "VCH")
    body = {
        "id": vid,
        "kind": kind,
        "reservation": res["id"],
        "order_id": res["order_id"],
        "invoice_number": res.get("invoice_number"),
        "contract": b["contract"],
        "currency": b["currency"],
        "funds_moved": bool(funds_moved),
        "at": (args or {}).get("at") or now_iso(),
        "seq": state["seq"] + 1,
        **detail,
    }
    ev = _audit(state, f"billing_{kind}_voucher", body, (args or {}).get("at"))
    body["seq"] = ev["seq"]
    b["vouchers"].append(body)
    res.setdefault("history", []).append({"seq": ev["seq"], "kind": kind, **detail})
    return body


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_billing_account_open(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    account_id = args.get("id") or _next(state, "account", "ACCT")
    if account_id in b["accounts"]:
        raise HandOffError("account_exists", f"account {account_id} already exists")
    acct = {
        "id": account_id,
        "owner": args.get("owner", account_id),
        "balance": _money(args.get("balance", 0.0)),
        "reserved": _money(args.get("reserved", 0.0)),
        "created_seq": state["seq"] + 1,
    }
    b["accounts"][account_id] = acct
    ev = _audit(state, "billing_account_opened", acct, args.get("at"))
    acct["created_seq"] = ev["seq"]
    return {"account": acct, "available": _available(acct), "seq": ev["seq"]}


def cmd_billing_quote_issue(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    quote_id = args.get("id") or _next(state, "quote", "QTE")
    if "unit_price" not in args:
        raise HandOffError("missing_unit_price", "quote requires unit_price")
    quote = {
        "id": quote_id,
        "account": args.get("account"),
        "unit_price": _money(args["unit_price"]),
        "currency": args.get("currency", b["currency"]),
        "capability": args.get("capability", "read_sample"),
        "payer_authorized": _flag(args, "payer_authorized", True),
        "valid": _flag(args, "valid", True),
        "promised_refund_by": args.get("promised_refund_by"),
        "created_seq": state["seq"] + 1,
    }
    b["quotes"][quote_id] = quote
    ev = _audit(state, "billing_quote_issued", quote, args.get("at"))
    quote["created_seq"] = ev["seq"]
    return {"quote": quote, "seq": ev["seq"]}


def cmd_billing_quote_expire(state: JSONDict, args: JSONDict) -> JSONDict:
    quote = _require_quote(state, args["quote"])
    quote["valid"] = bool(args.get("valid", False))
    if args.get("reason"):
        quote["invalid_reason"] = args["reason"]
    ev = _audit(state, "billing_quote_updated", {"quote": quote["id"], "valid": quote["valid"]}, args.get("at"))
    return {"quote": quote, "seq": ev["seq"]}


def _normalize_receipts(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return [str(x) for x in raw]


def cmd_reservation_create(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    reservation_id = args.get("id") or _next(state, "reservation", "RSV")
    if reservation_id in b["reservations"]:
        raise HandOffError("reservation_exists", f"reservation {reservation_id} already exists")
    quote = _require_quote(state, args["quote"])
    order_id = args["order"]
    if order_id not in state["orders"]:
        raise HandOffError("unknown_order", f"order {order_id} not found")
    settlement = args.get("settlement", "hold")
    if settlement not in {"hold", "charge_first"}:
        raise HandOffError("bad_settlement", "settlement must be 'hold' or 'charge_first'")

    res = {
        "id": reservation_id,
        "quote_id": quote["id"],
        "order_id": order_id,
        "account": args.get("account") or quote.get("account"),
        "settlement": settlement,
        "unit_price": quote["unit_price"],
        "currency": quote.get("currency", b["currency"]),
        "expected_receipts": _normalize_receipts(args.get("expected_receipts")),
        "promised_refund_by": args.get("promised_refund_by") or quote.get("promised_refund_by"),
        "invoice_number": args.get("invoice") or reservation_id,
        "status": "open",
        "reserved_amount": 0.0,
        "charged_amount": 0.0,
        "refunded_amount": 0.0,
        "released_amount": 0.0,
        "reconcile_due": False,
        "created_seq": state["seq"] + 1,
        "history": [],
    }
    b["reservations"][reservation_id] = res
    metering = _metering(state, order_id, res["expected_receipts"])
    ev = _audit(state, "billing_reservation_created", {
        "reservation": reservation_id, "order": order_id, "settlement": settlement,
    }, args.get("at"))
    res["created_seq"] = ev["seq"]
    return {"reservation": res, "metering": metering, "payable_amount": _amount_for(res, metering), "seq": ev["seq"]}


def cmd_metering_basis(state: JSONDict, args: JSONDict) -> JSONDict:
    reservation_id = args.get("reservation")
    if reservation_id:
        res = _require_reservation(state, reservation_id)
        metering = _metering(state, res["order_id"], res["expected_receipts"])
        return {
            "reservation": reservation_id,
            "order_id": res["order_id"],
            "unit_price": res["unit_price"],
            "completed_quantity": metering["completed_quantity"],
            "amount": _amount_for(res, metering),
            "metering": metering,
        }
    order_id = args.get("order")
    if not order_id:
        raise HandOffError("missing_target", "metering_basis requires reservation or order")
    expected = _normalize_receipts(args.get("expected_receipts"))
    metering = _metering(state, order_id, expected)
    return {"order_id": order_id, "completed_quantity": metering["completed_quantity"], "metering": metering}


def cmd_reservation_reserve(state: JSONDict, args: JSONDict) -> JSONDict:
    res = _require_reservation(state, args["reservation"])
    if res["settlement"] != "hold":
        raise HandOffError("wrong_settlement_mode", "only hold settlement reserves credit; charge_first charges immediately")
    if res["status"] == "settled":
        raise HandOffError("already_settled", f"{res['id']} is settled")

    metering = _metering(state, res["order_id"], res["expected_receipts"])
    required = _amount_for(res, metering)
    acct, account_id = _reservation_account(state, res)
    requested = args.get("amount")
    target = _money(requested) if requested is not None else required
    if target < required:
        raise HandOffError(
            "reserve_below_metering",
            f"reservation must hold at least the current metered amount {required}",
            {"required": required, "requested": target},
        )
    delta = _money(target - res["reserved_amount"])
    if delta > 0:
        if _available(acct) < delta:
            raise HandOffError(
                "insufficient_available_credit",
                "customer credit is already committed elsewhere",
                {"available": _available(acct), "needed": delta},
            )
        acct["reserved"] = _money(acct["reserved"] + delta)
        res["reserved_amount"] = target
    if res["status"] == "open":
        res["status"] = "reserved"
    voucher = _voucher(state, "hold", res, {
        "amount": delta,
        "account": account_id,
        "held_total": res["reserved_amount"],
        "metered_quantity": metering["completed_quantity"],
    }, args, funds_moved=False)
    return {
        "reservation": res,
        "held": res["reserved_amount"],
        "account_available": _available(acct),
        "voucher": voucher,
    }


def cmd_reservation_release(state: JSONDict, args: JSONDict) -> JSONDict:
    """Release unused reserved credit back to the customer (no charge)."""
    res = _require_reservation(state, args["reservation"])
    if res["settlement"] != "hold":
        raise HandOffError("wrong_settlement_mode", "only hold reservations release credit")
    acct, account_id = _reservation_account(state, res)
    metering = _metering(state, res["order_id"], res["expected_receipts"])
    required = _amount_for(res, metering)
    max_release = _money(res["reserved_amount"] - required)
    if max_release <= 0:
        raise HandOffError(
            "nothing_to_release",
            "all held credit is still required by the current metered quantity",
            {"required": required, "held": res["reserved_amount"]},
        )
    requested = args.get("amount")
    amount = max_release if requested is None else _money(requested)
    amount = min(amount, max_release)
    if amount <= 0:
        raise HandOffError("nothing_to_release", "release amount must be positive")
    acct["reserved"] = _money(acct["reserved"] - amount)
    res["reserved_amount"] = _money(res["reserved_amount"] - amount)
    res["released_amount"] = _money(res["released_amount"] + amount)
    voucher = _voucher(state, "release", res, {
        "amount": amount,
        "account": account_id,
        "held_after": res["reserved_amount"],
        "reason": args.get("reason", "unused reserved credit released"),
    }, args, funds_moved=False)
    return {
        "reservation": res,
        "released": amount,
        "held_after": res["reserved_amount"],
        "account_available": _available(acct),
        "voucher": voucher,
    }


def _assert_debit_allowed(state: JSONDict, res: JSONDict, quote: JSONDict, account_id: str) -> None:
    if not quote.get("valid", True):
        raise HandOffError("quote_not_valid", f"quote {quote['id']} is not a valid quote")
    issuing_account = quote.get("account")
    if not quote.get("payer_authorized", True) and (account_id == issuing_account):
        raise HandOffError(
            "payer_not_authorized",
            "the quoting party has no right to pay this bill; amount is queryable but cannot be debited from that account",
            {"quote": quote["id"], "account": account_id, "payable": True, "debit_allowed": False},
        )


def cmd_reservation_charge(state: JSONDict, args: JSONDict) -> JSONDict:
    """charge_first: charge accepted formal readings now; park reversible money."""
    res = _require_reservation(state, args["reservation"])
    if res["settlement"] != "charge_first":
        raise HandOffError("wrong_settlement_mode", "hold reservations settle at shift metering close, not here")
    if res["status"] == "charged":
        raise HandOffError("already_charged", f"{res['id']} is already charged; reconcile to adjust")

    quote = _require_quote(state, res["quote_id"])
    metering = _metering(state, res["order_id"], res["expected_receipts"])
    amount = _amount_for(res, metering)
    if amount <= 0:
        raise HandOffError("nothing_metered", "no accepted formal read_sample operation to charge")

    acct, account_id = _reservation_account(state, res)
    pay_from = args.get("pay_from") or account_id
    if pay_from != account_id:
        other = _billing(state)["accounts"].get(pay_from)
        if not other:
            raise HandOffError("unknown_account", f"account {pay_from} not found")
        acct, account_id = other, pay_from
    _assert_debit_allowed(state, res, quote, account_id)

    if _available(acct) < amount:
        raise HandOffError(
            "insufficient_funds",
            "customer account cannot cover the charge",
            {"available": _available(acct), "needed": amount},
        )

    reserve = _billing(state)["refund_reserve"]
    if _money(float(reserve["balance"]) + amount) > float(reserve["cap"]):
        raise HandOffError(
            "refund_reserve_cap_exceeded",
            "counter refund reserve cannot park more reversible money",
            {"balance": reserve["balance"], "cap": reserve["cap"], "needed": amount},
        )

    counter = _counter_account(state)
    acct["balance"] = _money(acct["balance"] - amount)
    counter["balance"] = _money(counter["balance"] + amount)
    reserve["balance"] = _money(reserve["balance"] + amount)
    res["charged_amount"] = _money(res["charged_amount"] + amount)
    res["status"] = "charged"
    res["charged_seq"] = state["seq"] + 1
    res["charged_at"] = args.get("at") or now_iso()
    if res.get("promised_refund_by") is None:
        res["promised_refund_by"] = args.get("promised_refund_by")
    voucher = _voucher(state, "charge", res, {
        "amount": amount,
        "account": account_id,
        "counter_account": counter["id"],
        "metered_quantity": metering["completed_quantity"],
        "parked_in_refund_reserve": amount,
        "promised_refund_by": res.get("promised_refund_by"),
        "note": "charged off current accepted formal readings; reversible amount parked in refund reserve",
    }, args, funds_moved=True)
    res["charged_seq"] = voucher["seq"]
    return {
        "reservation": res,
        "charged": amount,
        "account_balance": acct["balance"],
        "refund_reserve": dict(reserve),
        "voucher": voucher,
        "metering": metering,
    }


def cmd_reservation_reconcile(state: JSONDict, args: JSONDict) -> JSONDict:
    """Recompute after a late receipt: refund difference or release unused hold."""
    res = _require_reservation(state, args["reservation"])
    metering = _metering(state, res["order_id"], res["expected_receipts"])
    new_amount = _amount_for(res, metering)

    if res["settlement"] == "charge_first":
        if res["status"] != "charged":
            raise HandOffError("not_charged", "charge_first reservation has not been charged yet")
        diff = _money(res["charged_amount"] - new_amount)
        if diff > 0:
            reserve = _billing(state)["refund_reserve"]
            if float(reserve["balance"]) < diff:
                raise HandOffError(
                    "refund_reserve_insufficient",
                    "refund reserve cannot cover the difference",
                    {"balance": reserve["balance"], "needed": diff},
                )
            acct, account_id = _reservation_account(state, res)
            counter = _counter_account(state)
            counter["balance"] = _money(counter["balance"] - diff)
            acct["balance"] = _money(acct["balance"] + diff)
            reserve["balance"] = _money(reserve["balance"] - diff)
            res["charged_amount"] = new_amount
            res["refunded_amount"] = _money(res["refunded_amount"] + diff)
            res["reconcile_due"] = False
            voucher = _voucher(state, "refund", res, {
                "amount": diff,
                "origin_account": account_id,
                "counter_account": counter["id"],
                "metered_quantity": metering["completed_quantity"],
                "promised_refund_by": res.get("promised_refund_by"),
                "within_deadline": _within_deadline(res, args.get("at")),
                "reason": "late reversal reduced effective read samples; difference refunded in full to original account",
            }, args, funds_moved=True)
            return {
                "reservation": res,
                "refunded": diff,
                "account_balance": acct["balance"],
                "refund_reserve": dict(reserve),
                "voucher": voucher,
                "metering": metering,
            }
        if diff < 0:
            extra = _money(-diff)
            acct, account_id = _reservation_account(state, res)
            if _available(acct) < extra:
                raise HandOffError("insufficient_funds", "account cannot cover the increased metered amount",
                                   {"needed": extra, "available": _available(acct)})
            reserve = _billing(state)["refund_reserve"]
            if _money(float(reserve["balance"]) + extra) > float(reserve["cap"]):
                raise HandOffError("refund_reserve_cap_exceeded", "refund reserve cap would be exceeded")
            counter = _counter_account(state)
            acct["balance"] = _money(acct["balance"] - extra)
            counter["balance"] = _money(counter["balance"] + extra)
            reserve["balance"] = _money(reserve["balance"] + extra)
            res["charged_amount"] = new_amount
            res["reconcile_due"] = False
            voucher = _voucher(state, "charge", res, {
                "amount": extra, "account": account_id, "counter_account": counter["id"],
                "metered_quantity": metering["completed_quantity"],
                "note": "later metering increased effective read samples",
            }, args, funds_moved=True)
            return {"reservation": res, "charged": extra, "account_balance": acct["balance"], "voucher": voucher, "metering": metering}
        res["reconcile_due"] = False
        return {"reservation": res, "changed": 0.0, "metering": metering}

    # hold: release any credit no longer required by the reduced metering.
    acct, account_id = _reservation_account(state, res)
    excess = _money(res["reserved_amount"] - new_amount)
    released = 0.0
    voucher = None
    if excess > 0:
        acct["reserved"] = _money(acct["reserved"] - excess)
        res["reserved_amount"] = new_amount
        res["released_amount"] = _money(res["released_amount"] + excess)
        released = excess
        voucher = _voucher(state, "release", res, {
            "amount": excess,
            "account": account_id,
            "held_after": res["reserved_amount"],
            "metered_quantity": metering["completed_quantity"],
            "reason": "late reversal reduced metered quantity; unused reserved credit released",
        }, args, funds_moved=False)
    res["reconcile_due"] = False
    return {
        "reservation": res,
        "released": released,
        "held_after": res["reserved_amount"],
        "account_available": _available(acct),
        "voucher": voucher,
        "metering": metering,
    }


def cmd_billing_close_shift(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    b["shift"] = {"closed": True, "closed_seq": state["seq"] + 1, "closed_at": args.get("at") or now_iso()}
    ev = _audit(state, "billing_shift_closed", {"note": "shift metering settled"}, args.get("at"))
    b["shift"]["closed_seq"] = ev["seq"]
    return {"shift": b["shift"], "seq": ev["seq"]}


def cmd_reservation_settle(state: JSONDict, args: JSONDict) -> JSONDict:
    """hold: after expected receipts are reconciled and the shift is closed,
    charge by final metered quantity and release the unused held credit."""
    res = _require_reservation(state, args["reservation"])
    if res["settlement"] != "hold":
        raise HandOffError("wrong_settlement_mode", "only hold reservations settle from held credit")
    if res["status"] == "settled":
        raise HandOffError("already_settled", f"{res['id']} already settled")

    metering = _metering(state, res["order_id"], res["expected_receipts"])
    cutoff = metering["cutoff"]
    if cutoff["pending_receipts"] and not args.get("force"):
        raise HandOffError(
            "receipts_not_reconciled",
            "expected reset receipts are not all reconciled yet; held credit must remain",
            {"pending_receipts": cutoff["pending_receipts"]},
        )
    b = _billing(state)
    if not b["shift"].get("closed") and not args.get("force"):
        raise HandOffError("shift_not_closed", "close the shift's metering before settling hold credit")

    amount = _amount_for(res, metering)
    acct, account_id = _reservation_account(state, res)
    quote = _billing(state)["quotes"].get(res["quote_id"], {})
    _assert_debit_allowed(state, res, quote, account_id)
    held = res["reserved_amount"]
    if held + 1e-9 < amount:
        raise HandOffError(
            "reservation_below_final",
            "held credit is below the final metered amount; reserve more first",
            {"held": held, "final": amount},
        )
    release = _money(held - amount)
    acct["reserved"] = _money(acct["reserved"] - held)
    if _available(acct) < amount:
        raise HandOffError("insufficient_funds", "account cannot cover final metered amount",
                           {"available": _available(acct), "needed": amount})
    counter = _counter_account(state)
    acct["balance"] = _money(acct["balance"] - amount)
    counter["balance"] = _money(counter["balance"] + amount)
    res["reserved_amount"] = 0.0
    res["charged_amount"] = _money(res["charged_amount"] + amount)
    res["released_amount"] = _money(res["released_amount"] + release)
    res["status"] = "settled"
    vouchers = []
    if release > 0:
        vouchers.append(_voucher(state, "release", res, {
            "amount": release, "account": account_id, "held_after": 0.0,
            "metered_quantity": metering["completed_quantity"],
            "reason": "final metered quantity lower than held credit; unused remainder released",
        }, args, funds_moved=False))
    vouchers.append(_voucher(state, "charge", res, {
        "amount": amount, "account": account_id, "counter_account": counter["id"],
        "metered_quantity": metering["completed_quantity"],
        "note": "settled at shift metering close on final effective read samples",
    }, args, funds_moved=True))
    res["charged_at"] = vouchers[-1]["at"]
    res["charged_seq"] = vouchers[-1]["seq"]
    return {
        "reservation": res,
        "charged": amount,
        "released": release,
        "account_balance": acct["balance"],
        "vouchers": vouchers,
        "metering": metering,
    }


def _within_deadline(res: JSONDict, at: str | None) -> bool | None:
    deadline = res.get("promised_refund_by")
    if not deadline:
        return None
    when = at or now_iso()
    try:
        return when <= deadline
    except TypeError:
        return None


def cmd_billing_bill(state: JSONDict, args: JSONDict) -> JSONDict:
    res = _require_reservation(state, args["reservation"])
    quote = _billing(state)["quotes"].get(res["quote_id"], {})
    metering = _metering(state, res["order_id"], res["expected_receipts"])
    payable = _amount_for(res, metering)
    b = _billing(state)
    account_id = res.get("account") or quote.get("account")
    acct = b["accounts"].get(account_id) if account_id else None
    can_debit = bool(quote.get("payer_authorized", True)) and bool(quote.get("valid", True))
    bill = {
        "invoice_number": res.get("invoice_number"),
        "reservation": res["id"],
        "order": res["order_id"],
        "settlement": res["settlement"],
        "status": res["status"],
        "quote": res["quote_id"],
        "quote_valid": bool(quote.get("valid", True)),
        "payer_authorized": bool(quote.get("payer_authorized", True)),
        "can_debit": can_debit,
        "account": account_id,
        "unit_price": res["unit_price"],
        "currency": res["currency"],
        "payable_amount": payable,
        "charged_amount": res["charged_amount"],
        "refunded_amount": res["refunded_amount"],
        "released_amount": res["released_amount"],
        "reserved_amount": res["reserved_amount"],
        "occupied_credit": res["reserved_amount"],
        "promised_refund_by": res.get("promised_refund_by"),
        "reconcile_due": res.get("reconcile_due", False),
        "account_available": _available(acct) if acct else None,
        "metering": metering,
        "cutoff": metering["cutoff"],
        "vouchers": [v for v in b["vouchers"] if v["reservation"] == res["id"]],
    }
    return bill


def cmd_billing_statement(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    reservations = []
    charges, refunds, releases = [], [], []
    occupied = {}
    for res in b["reservations"].values():
        metering = _metering(state, res["order_id"], res["expected_receipts"])
        reservations.append({
            "reservation": res["id"],
            "invoice_number": res.get("invoice_number"),
            "order": res["order_id"],
            "settlement": res["settlement"],
            "status": res["status"],
            "completed_quantity": metering["completed_quantity"],
            "payable_amount": _amount_for(res, metering),
            "charged_amount": res["charged_amount"],
            "refunded_amount": res["refunded_amount"],
            "released_amount": res["released_amount"],
            "reserved_amount": res["reserved_amount"],
            "reconcile_due": res.get("reconcile_due", False),
            "charged_at": res.get("charged_at"),
        })
        if res["reserved_amount"] > 0:
            occupied[res["id"]] = res["reserved_amount"]
    for v in b["vouchers"]:
        bucket = {"charge": charges, "refund": refunds, "release": releases}.get(v["kind"])
        if bucket is not None:
            bucket.append({
                "voucher": v["id"],
                "reservation": v["reservation"],
                "order": v.get("order_id"),
                "amount": v.get("amount"),
                "seq": v["seq"],
                "at": v.get("at"),
                "funds_moved": v.get("funds_moved"),
                "account": v.get("account") or v.get("origin_account"),
                "metered_quantity": v.get("metered_quantity"),
            })
    return {
        "contract": b["contract"],
        "currency": b["currency"],
        "shift": dict(b["shift"]),
        "reservations": reservations,
        "charges": charges,
        "refunds": refunds,
        "releases": releases,
        "occupied_credit": occupied,
        "refund_reserve": dict(b["refund_reserve"]),
        "counter_cash": _counter_account(state)["balance"],
        "accounts": {aid: {"balance": a["balance"], "reserved": a.get("reserved", 0.0),
                           "available": _available(a)} for aid, a in b["accounts"].items()},
    }


def cmd_refund_reserve_configure(state: JSONDict, args: JSONDict) -> JSONDict:
    b = _billing(state)
    reserve = b["refund_reserve"]
    if "cap" in args:
        new_cap = _money(args["cap"])
        if new_cap < float(reserve["balance"]):
            raise HandOffError("cap_below_balance", "cap cannot be below parked amount",
                               {"balance": reserve["balance"], "cap": new_cap})
        reserve["cap"] = new_cap
    ev = _audit(state, "refund_reserve_configured", dict(reserve), args.get("at"))
    return {"refund_reserve": dict(reserve), "seq": ev["seq"]}


def billing_on_reversal(state: JSONDict, reversed_entries: list[JSONDict]) -> list[str]:
    """Mark reservations affected by a late receipt reversal as reconcile-due.

    No money moves here; the billing counter performs the refund/release in
    ``reservation_reconcile`` or at hold settlement.  ``billing_bill`` already
    reflects the reduced metered amount immediately because metering is derived.
    """
    b = state.get("billing")
    if not b or not b.get("reservations"):
        return []
    due: list[str] = []
    for info in reversed_entries:
        entry_id = info.get("entry_id")
        entry = next((e for e in state["entries"] if e["id"] == entry_id), None)
        if not entry:
            continue
        order_id = entry.get("order_id")
        for res in b["reservations"].values():
            if res.get("order_id") == order_id and res.get("status") in {"open", "reserved", "charged"}:
                res["reconcile_due"] = True
                res.setdefault("history", []).append(
                    {"seq": state["seq"], "kind": "reversal_notice", "entry_id": entry_id}
                )
                if res["id"] not in due:
                    due.append(res["id"])
    return due


BILLING_COMMANDS = {
    "billing_account_open": cmd_billing_account_open,
    "billing_quote_issue": cmd_billing_quote_issue,
    "billing_quote_expire": cmd_billing_quote_expire,
    "reservation_create": cmd_reservation_create,
    "metering_basis": cmd_metering_basis,
    "reservation_reserve": cmd_reservation_reserve,
    "reservation_release": cmd_reservation_release,
    "reservation_charge": cmd_reservation_charge,
    "reservation_reconcile": cmd_reservation_reconcile,
    "reservation_settle": cmd_reservation_settle,
    "billing_bill": cmd_billing_bill,
    "billing_statement": cmd_billing_statement,
    "billing_close_shift": cmd_billing_close_shift,
    "refund_reserve_configure": cmd_refund_reserve_configure,
}

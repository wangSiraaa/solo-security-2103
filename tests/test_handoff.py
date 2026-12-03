import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handoff_service.core import HandOffError, handle, new_state, seed_demo  # noqa: E402
from handoff_service.scenario import run_demo  # noqa: E402


class InvariantTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        seed_demo(self.state)

    def test_baseline_locked_read_posts_once(self):
        result = handle(self.state, {
            "op": "input", "interface": "J2", "capability": "read_sample",
            "value": "S-1", "order": "WO-V", "fixture": "F1",
        })
        self.assertEqual("formal", result["decision"])
        self.assertEqual(1, len(self.state["orders"]["WO-V"]["entries"]))

    def test_same_port_unconfirmed_reconnect_only_quarantines(self):
        handle(self.state, {"op": "remove", "interface": "J2"})
        handle(self.state, {"op": "install", "interface": "J2", "component": "BLK-READ-2"})
        witness = handle(self.state, {"op": "witness", "interface": "J2", "capability": "read_sample"})
        self.assertFalse(witness["trusted"])
        result = handle(self.state, {
            "op": "input", "interface": "J2", "capability": "read_sample",
            "value": "S-2", "order": "WO-V", "fixture": "F1",
        })
        self.assertEqual("quarantined", result["decision"])
        self.assertEqual(0, len(self.state["orders"]["WO-V"]["entries"]))
        self.assertEqual("retained", self.state["quarantine"][0]["retention"])

    def test_trusted_component_with_next_fixture_cannot_post_original_order(self):
        handle(self.state, {"op": "pattern_unload", "fixture": "F1"})
        handle(self.state, {"op": "fixture_load", "fixture": "F1", "pattern": "P-RELOAD", "locked": True})
        result = handle(self.state, {
            "op": "input", "interface": "J2", "capability": "read_sample",
            "value": "S-NEXT", "order": "WO-V", "fixture": "F1",
        })
        self.assertEqual("quarantined", result["decision"])
        self.assertEqual([], self.state["orders"]["WO-V"]["entries"])
        rejected = handle(self.state, {"op": "claim", "quarantine": result["quarantine_id"], "order": "WO-V"})
        self.assertEqual("claim_rejected", rejected["status"])
        accepted = handle(self.state, {"op": "claim", "quarantine": result["quarantine_id"], "order": "WO-R"})
        self.assertEqual("claimed", accepted["status"])

    def test_independent_knob_continues(self):
        handle(self.state, {"op": "freeze", "circuit": "C-SCAN"})
        result = handle(self.state, {
            "op": "input", "interface": "J1", "capability": "turn_page",
            "value": 3, "order": "WO-V", "fixture": "F1",
        })
        self.assertEqual("formal", result["decision"])

    def test_backup_requires_original_disconnect_and_records_loss(self):
        handle(self.state, {
            "op": "buffer_read", "interface": "J2", "value": "VOLATILE",
            "order": "WO-V", "fixture": "F1",
        })
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "bus_connect_backup"})
        self.assertEqual("lever_conflict", ctx.exception.code)
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "bus_disconnect_original"})
        self.assertEqual("confirmation_required", ctx.exception.code)
        result = handle(self.state, {"op": "bus_switch_backup", "accept_loss": True})
        self.assertEqual(1, len(result["disconnect"]["lost"]))
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "backup_attach", "component": "BLK-READ-2"})
            handle(self.state, {"op": "backup_attach", "component": "BLK-DUO-1"})
        # First attach succeeds; second is the asserted conflict.
        self.assertEqual("backup_slot_occupied", ctx.exception.code)

    def test_late_reset_receipt_reverses_stale_formal_posting(self):
        handle(self.state, {"op": "input", "interface": "J2", "capability": "read_sample",
                            "value": "before", "order": "WO-V", "fixture": "F1"})
        effective = self.state["seq"]
        stale = handle(self.state, {"op": "input", "interface": "J2", "capability": "read_sample",
                                    "value": "stale", "order": "WO-V", "fixture": "F1"})
        receipt = handle(self.state, {"op": "receipt_record", "id": "R1", "kind": "reset",
                                      "scope": "backplane", "effective_seq": effective})
        self.assertEqual(stale["entry_id"], receipt["reversed_entries"][0]["entry_id"])
        active = [e for e in self.state["orders"]["WO-V"]["entries"] if e["status"] != "reversed"]
        self.assertEqual(1, len(active))

    def test_reset_receipt_after_rewitness_does_not_refreeze_channel(self):
        effective = self.state["seq"]
        handle(self.state, {"op": "witness", "interface": "J2", "capability": "read_sample"})
        receipt = handle(self.state, {"op": "receipt_record", "id": "R2", "kind": "reset",
                                      "scope": "backplane", "effective_seq": effective})
        self.assertNotIn("J2", receipt["invalidated_ports"])
        self.assertIn("J1", receipt["invalidated_ports"])
        self.assertFalse(self.state["ports"]["J2"]["frozen"])
        result = handle(self.state, {"op": "input", "interface": "J2", "capability": "read_sample",
                                     "value": "post-rewitness", "order": "WO-V", "fixture": "F1"})
        self.assertEqual("formal", result["decision"])


class BillingTests(unittest.TestCase):
    """Counter billing (single contract) layered on the provenance ledger."""

    def setUp(self):
        self.state = new_state()
        seed_demo(self.state)
        for spec in (
            {"op": "billing_account_open", "id": "ACCT-A", "balance": 500},
            {"op": "billing_account_open", "id": "ACCT-B", "balance": 500},
            {"op": "billing_quote_issue", "id": "QTE-A", "account": "ACCT-A", "unit_price": 100},
            {"op": "billing_quote_issue", "id": "QTE-B", "account": "ACCT-B", "unit_price": 100,
             "payer_authorized": False},
        ):
            handle(self.state, spec)

    def _read(self, value, order="WO-V", fixture="F1"):
        return handle(self.state, {"op": "input", "interface": "J2", "capability": "read_sample",
                                   "value": value, "order": order, "fixture": fixture})

    def test_same_displayed_number_counts_per_genuine_operation(self):
        self._read("SAME-001", order="WO-V")
        handle(self.state, {"op": "pattern_unload", "fixture": "F1"})
        handle(self.state, {"op": "fixture_load", "fixture": "F1", "pattern": "P-RELOAD", "locked": True})
        handle(self.state, {"op": "witness", "interface": "J2", "capability": "read_sample"})
        self._read("SAME-001", order="WO-R")
        wo_v = handle(self.state, {"op": "metering_basis", "order": "WO-V"})["metering"]
        wo_r = handle(self.state, {"op": "metering_basis", "order": "WO-R"})["metering"]
        self.assertEqual(1, wo_v["completed_quantity"])
        self.assertEqual(1, wo_r["completed_quantity"])
        # same displayed value, but each order has its own chargeable operation
        self.assertEqual(1, wo_v["same_value_groups"][0]["chargeable_operations"])
        self.assertEqual(1, wo_r["same_value_groups"][0]["chargeable_operations"])

    def test_charge_first_then_late_receipt_refunds_difference(self):
        self._read("A-1")
        effective = self.state["seq"]
        stale = self._read("A-STALE")
        res = handle(self.state, {"op": "reservation_create", "id": "RSV-A", "quote": "QTE-A",
                                  "order": "WO-V", "settlement": "charge_first", "invoice": "INV-A",
                                  "expected_receipts": ["RST-A"]})["reservation"]
        charge = handle(self.state, {"op": "reservation_charge", "reservation": "RSV-A"})
        self.assertEqual(200.0, charge["charged"])
        self.assertEqual(200.0, charge["refund_reserve"]["balance"])
        receipt = handle(self.state, {"op": "receipt_record", "id": "RST-A", "kind": "reset",
                                      "scope": "backplane", "effective_seq": effective})
        self.assertIn(stale["entry_id"], [r["entry_id"] for r in receipt["reversed_entries"]])
        self.assertIn("RSV-A", receipt["billing_reconcile_due"])
        rec = handle(self.state, {"op": "reservation_reconcile", "reservation": "RSV-A"})
        self.assertEqual(100.0, rec["refunded"])
        self.assertEqual(100.0, rec["refund_reserve"]["balance"])
        # refund is real: customer got it back, counter cash decreased
        self.assertEqual(400.0, rec["account_balance"])

    def test_hold_waits_for_reconciled_receipts_and_shift_close(self):
        self._read("H-1")
        handle(self.state, {"op": "reservation_create", "id": "RSV-H", "quote": "QTE-A",
                            "order": "WO-V", "settlement": "hold",
                            "expected_receipts": ["RST-H"]})
        handle(self.state, {"op": "reservation_reserve", "reservation": "RSV-H", "amount": 100})
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_settle", "reservation": "RSV-H"})
        self.assertEqual("receipts_not_reconciled", ctx.exception.code)
        handle(self.state, {"op": "receipt_record", "id": "RST-H", "kind": "reset",
                            "scope": "backplane"})
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_settle", "reservation": "RSV-H"})
        self.assertEqual("shift_not_closed", ctx.exception.code)
        handle(self.state, {"op": "billing_close_shift"})
        settled = handle(self.state, {"op": "reservation_settle", "reservation": "RSV-H"})
        self.assertEqual(100.0, settled["charged"])
        self.assertEqual("settled", settled["reservation"]["status"])

    def test_hold_release_frees_unused_reservation_same_shift(self):
        self._read("R-1")
        handle(self.state, {"op": "reservation_create", "id": "RSV-R", "quote": "QTE-A",
                            "order": "WO-V", "settlement": "hold"})
        held = handle(self.state, {"op": "reservation_reserve", "reservation": "RSV-R", "amount": 200})
        self.assertEqual(300.0, held["account_available"])
        released = handle(self.state, {"op": "reservation_release", "reservation": "RSV-R"})
        self.assertEqual(100.0, released["released"])
        self.assertEqual(400.0, released["account_available"])

    def test_unauthorized_payer_bill_is_payable_but_not_debitable(self):
        self._read("U-1")
        handle(self.state, {"op": "reservation_create", "id": "RSV-U", "quote": "QTE-B",
                            "order": "WO-V", "settlement": "charge_first"})
        bill = handle(self.state, {"op": "billing_bill", "reservation": "RSV-U"})
        self.assertEqual(100.0, bill["payable_amount"])
        self.assertFalse(bill["can_debit"])
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_charge", "reservation": "RSV-U"})
        self.assertEqual("payer_not_authorized", ctx.exception.code)
        # still queryable and unchanged: nothing was debited
        self.assertEqual(500.0, self.state["billing"]["accounts"]["ACCT-B"]["balance"])

    def test_refund_reserve_cap_blocks_parking(self):
        handle(self.state, {"op": "refund_reserve_configure", "cap": 100})
        self._read("C-1")
        self._read("C-2")
        handle(self.state, {"op": "reservation_create", "id": "RSV-C", "quote": "QTE-A",
                            "order": "WO-V", "settlement": "charge_first"})
        with self.assertRaises(HandOffError) as ctx:
            handle(self.state, {"op": "reservation_charge", "reservation": "RSV-C"})
        self.assertEqual("refund_reserve_cap_exceeded", ctx.exception.code)
        self.assertEqual(500.0, self.state["billing"]["accounts"]["ACCT-A"]["balance"])

    def test_quarantined_reading_is_not_chargeable(self):
        # Reconnect unconfirmed source: the read is quarantined, not metered.
        handle(self.state, {"op": "remove", "interface": "J2"})
        handle(self.state, {"op": "install", "interface": "J2", "component": "BLK-READ-2"})
        handle(self.state, {"op": "witness", "interface": "J2", "capability": "read_sample"})
        q = self._read("Q-NOT-CHARGEABLE")
        self.assertEqual("quarantined", q["decision"])
        met = handle(self.state, {"op": "metering_basis", "order": "WO-V"})["metering"]
        self.assertEqual(0, met["completed_quantity"])


class DemoTests(unittest.TestCase):
    def test_all_built_in_assertions(self):
        result = run_demo()
        self.assertTrue(result["all_assertions_passed"], json.dumps(result, ensure_ascii=False, indent=2))


class CliTests(unittest.TestCase):
    def test_cli_seed_input_and_quarantine_output(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = os.path.join(td, "state.json")
            cli = [sys.executable, str(ROOT / "handoff")]
            subprocess.run(cli + ["--state", state_path, "seed"], check=True, cwd=ROOT,
                           capture_output=True, text=True)
            env = dict(os.environ, HANDOFF_STATE=state_path)
            run = subprocess.run(
                cli + ["--state", state_path, "--compact", "call", "--op", "input",
                       "--interface", "J2", "--capability", "read_sample", "--value", "CLI-S1",
                       "--order", "WO-V", "--fixture", "F1"],
                check=True, capture_output=True, text=True, cwd=ROOT, env=env,
            )
            self.assertEqual("formal", json.loads(run.stdout)["decision"])


if __name__ == "__main__":
    unittest.main()

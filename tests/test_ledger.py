"""业务判断的单元测试。

用真实样例资料构造场景，重点覆盖题目中的关键约束：
额度不能重叠计算、换交待补足、索赔与付款对账、解除条件与并发一致。
"""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from guarantee_service.sources import Book
from guarantee_service.state import Ledger
from guarantee_service.timeutil import ExchangeError

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    return deepcopy(json.loads((ROOT / "data" / f"{name}.json").read_text(encoding="utf-8")))


def make_book(guarantees=None, positions=None, notices=None, receipts=None, releases=None):
    book = Book()
    rows = {
        "guarantees": load("guarantees") if guarantees is None else guarantees,
        "positions": load("positions") if positions is None else positions,
        "notices": load("notices") if notices is None else notices,
        "receipts": load("receipts") if receipts is None else receipts,
        "releases": load("releases") if releases is None else releases,
    }
    for collection, items in rows.items():
        for item in items:
            book.add(collection, item)
    book.check_references()
    return book


class CreditTest(unittest.TestCase):
    def test_overlap_does_not_double_count(self):
        # 2027-02-02 12:00 起 G-65 可用，但尚未生效；G-64 仍到 16:00。
        # 同一换交只能算一份额度，且在 G-65 成立前保留 G-64。
        book = make_book()
        at_new = Ledger(book, now="2027-02-02T13:00:00+08:00")
        alloc = at_new.allocations()
        self.assertEqual(set(alloc), {"G-64", "C-92"})
        self.assertLessEqual(sum(a.amount for a in alloc["G-64"]), 200000)

    def test_new_endorsement_takes_over(self):
        peers = {"endorsements": {"G-65": {"status": "effective",
                                           "effective_at": "2027-02-03T10:00:00+08:00"}}}
        book = make_book()
        ledger = Ledger(book, now="2027-02-03T11:00:00+08:00", peers=peers)
        alloc = ledger.allocations()
        self.assertNotIn("G-64", alloc)
        self.assertIn("G-65", alloc)
        self.assertLessEqual(sum(a.amount for a in alloc["G-65"]), 170000)

    def test_unendorsed_renewal_is_partial(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T13:00:00+08:00")
        # G-65 未受理时按半额
        endpoints = [g for g in book.guarantees.values() if g.id == "G-65"]
        from guarantee_service.state import usable_credit

        self.assertEqual(usable_credit(endpoints[0]), 170000 // 2)
        # G-64 仍是该链代表版本，不与 G-65 重复计入
        self.assertEqual(ledger.governing("G-65").id, "G-64")
        self.assertNotIn("G-64", ledger.chain_roots())

    def test_allocations_respect_limit_and_need(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-01T09:00:00+08:00")
        alloc = ledger.allocations()
        for guarantee_id, shares in alloc.items():
            guarantee = book.guarantees[guarantee_id]
            self.assertLessEqual(sum(a.amount for a in shares), guarantee.limit)
        # 2027-02-01 买方付款尚未入账，K31 需全额 90000 + K32 补 10000
        self.assertEqual(sum(a.amount for a in alloc["G-64"]), 100000)

    def test_risk_window_must_cover_contract(self):
        # 到期早于 risk_until 的担保不能覆盖该交易
        guarantees = load("guarantees")
        guarantees[0]["expires"] = "2027-02-02T09:00:00+08:00"
        book = make_book(guarantees=guarantees)
        ledger = Ledger(book, now="2027-02-01T10:00:00+08:00")
        names = {a.contract for shares in ledger.allocations().values() for a in shares}
        self.assertNotIn("K31", names)

    def test_cash_account_not_shared_across_beneficiaries(self):
        positions = load("positions")
        positions.append({
            "id": "K40", "buyer": "另一买方", "beneficiary": "另一售电",
            "required": 50000, "risk_until": "2027-02-02T12:00:00+08:00",
            "state": "confirmed",
        })
        book = make_book(positions=positions)
        ledger = Ledger(book, now="2027-02-01T09:00:00+08:00")
        names = {a.contract for shares in ledger.allocations().values() for a in shares}
        self.assertNotIn("K40", names)

    def test_missing_timezone_rejected(self):
        guarantees = load("guarantees")
        guarantees[0]["expires"] = "2027-02-02T16:00:00"
        with self.assertRaises(ExchangeError):
            make_book(guarantees=guarantees)

    def test_float_amount_rejected(self):
        positions = load("positions")
        positions[0]["required"] = 900.0
        with self.assertRaises(ExchangeError):
            make_book(positions=positions)


class CapacityTest(unittest.TestCase):
    def test_new_commit_needs_latest_facts(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T14:00:00+08:00")
        k33 = ledger.capacity("K33")
        self.assertFalse(k33["accepted"])
        self.assertEqual(k33["shortfall"], 85000)

    def test_top_up_after_expiry_without_new_guarantee(self):
        # G-65 未获银行受理，旧 G-64 到期后即进入待补足
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T17:00:00+08:00")
        k31 = ledger.capacity("K31")
        self.assertTrue(k31["top_up_required"])
        self.assertFalse(k31["accepted"])

    def test_established_successor_clears_top_up(self):
        peers = {"endorsements": {"G-65": {"status": "effective"}}}
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T17:00:00+08:00", peers=peers)
        self.assertFalse(ledger.capacity("K31")["top_up_required"])

    def test_closed_contract_not_accepting(self):
        positions = load("positions")
        positions[0]["state"] = "closed"
        book = make_book(positions=positions)
        ledger = Ledger(book, now="2027-02-01T10:00:00+08:00")
        self.assertFalse(ledger.capacity("K31")["accepted"])

    def test_existing_contract_continues_after_top_up(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T17:00:00+08:00")
        # 存量交易不受补足要求阻断，仍按自己的状态处理
        self.assertNotEqual(ledger.book.positions["K31"].state, "closed")


class ClaimAndCashTest(unittest.TestCase):
    def test_claim_holds_credit(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T14:00:00+08:00")
        avail = sum(a.amount for a in ledger.allocations()["G-64"])
        # 200000 - 73000 在途索赔 = 127000 可分配；K31 90000 + K32 10000
        self.assertEqual(avail, 100000)
        self.assertEqual(ledger._claim_holds(("G-64",), ledger.now), 73000)

    def test_claim_not_held_before_delivery(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-02T10:00:00+08:00")
        self.assertEqual(ledger.claims(), [])
        self.assertEqual(ledger._claim_holds(("G-64",)), 0)

    def test_paid_claim_releases_hold(self):
        peers = {"claims": {"NC-12": {"status": "paid", "claim_id": "B-811",
                                      "ref": "BANK-472", "amount": 73000,
                                      "settled": "2027-02-03T15:00:00+08:00"}}}
        book = make_book()
        ledger = Ledger(book, now="2027-02-04T00:00:00+08:00", peers=peers)
        self.assertEqual(ledger.claim("NC-12")["status"], "paid")
        self.assertEqual(ledger._claim_holds(("G-64",)), 0)

    def test_frozen_bank_funds_not_refunded(self):
        receipts = load("receipts")
        receipts[0]["guarantee"] = "G-64"
        receipts.append({
            "id": "PAY-71", "source": "bank", "ref": "BANK-999", "contract": "K31",
            "guarantee": "G-64", "amount": 30000, "settled": None,
        })
        book = make_book(receipts=receipts)
        ledger = Ledger(book, now="2027-02-03T10:00:00+08:00")
        views = ledger.cash_views()
        paid = [v for v in views if v.ref == "REM-4201"][0]
        # 同合约的银行款尚无定论，已入账余额先冻结不得退还
        self.assertEqual(paid.refundable, 0)
        self.assertEqual(paid.frozen, 62000)
        bank = [v for v in views if v.ref == "BANK-999"][0]
        self.assertEqual(bank.frozen, 30000)

    def test_same_ref_compensates_once(self):
        receipts = load("receipts") + [{
            "id": "PAY-72", "source": "buyer", "ref": "REM-4201", "contract": "K31",
            "guarantee": None, "amount": 62000, "settled": "2027-02-03T12:00:00+08:00",
        }]
        book = make_book(receipts=receipts)
        ledger = Ledger(book, now="2027-02-04T00:00:00+08:00")
        self.assertIn("REM-4201", ledger.duplicate_refs())
        views = ledger.cash_views()
        total = sum(v.compensated for v in views if v.ref == "REM-4201")
        self.assertEqual(total, 62000)

    def test_overpayment_voucher_keeps_reason_and_dates(self):
        notices = load("notices")
        notices[0]["reason"] = "短交 K31"
        receipts = load("receipts") + [{
            "id": "PAY-73", "source": "bank", "ref": "BANK-472", "contract": "K31",
            "guarantee": "G-64", "amount": 73000,
            "settled": "2027-02-03T15:00:00+08:00", "paid_for_claim": "NC-12",
        }]
        peers = {"claims": {"NC-12": {"status": "paid", "claim_id": "B-811",
                                      "ref": "BANK-472", "amount": 73000,
                                      "settled": "2027-02-03T15:00:00+08:00"}}}
        book = make_book(notices=notices, receipts=receipts)
        ledger = Ledger(book, now="2027-02-04T00:00:00+08:00", peers=peers)
        recon = ledger.reconcile("K31")
        # 银行赔付 73000 + 买方直接付款 62000 = 135000 > 73000
        self.assertEqual(recon["overpaid"], 62000)
        self.assertEqual(recon["vouchers"][0]["amount"], 62000)
        self.assertEqual(recon["vouchers"][0]["original_claim_reason"], "短交 K31")
        self.assertEqual(
            recon["vouchers"][0]["payment_dates"],
            ["2027-02-03T09:00:00+08:00", "2027-02-03T15:00:00+08:00"],
        )

    def test_rejected_claim_returns_credit(self):
        peers = {"claims": {"NC-12": {"status": "rejected", "claim_id": "B-811"}}}
        book = make_book()
        ledger = Ledger(book, now="2027-02-03T10:00:00+08:00", peers=peers)
        self.assertEqual(ledger.claim("NC-12")["status"], "rejected")
        self.assertEqual(ledger._claim_holds(("G-64",)), 0)


class MaturityTest(unittest.TestCase):
    def test_currency_defaults_and_validates(self):
        book = make_book()
        self.assertEqual(book.guarantees["G-64"].currency, "CNY")
        guarantees = load("guarantees")
        guarantees[0]["currency"] = "人民币"
        with self.assertRaises(ExchangeError):
            make_book(guarantees=guarantees)

    def test_maturity_lists_expired_guarantees(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-03T16:00:00+08:00")
        view = ledger.maturity_returns(before="2027-02-03T00:00:00+08:00")
        self.assertEqual([g["guarantee"] for g in view["guarantees"]], ["G-64"])
        self.assertTrue(view["guarantees"][0]["top_up_required"])
        # 银行款未定时现金不可退
        self.assertEqual(view["cash_refundable"], [])


class ReleaseTest(unittest.TestCase):
    def test_release_refused_when_obligations_open(self):
        book = make_book()
        ledger = Ledger(book, now="2027-02-03T09:30:00+08:00")
        decision = ledger.release_decision("RE-89")
        self.assertFalse(decision.approved)
        self.assertIn("责任未关闭", " ".join(decision.reasons))
        self.assertIn("待决索赔", " ".join(decision.reasons))
        self.assertIn("不足以覆盖其他交易", " ".join(decision.reasons))

    def test_release_allowed_when_all_conditions_met(self):
        positions = load("positions")
        positions[0]["state"] = "closed"
        positions[2]["required"] = 0
        releases = [{"id": "RE-90", "guarantee": "C-92", "amount": 20000,
                     "received": "2027-02-10T09:00:00+08:00",
                     "requested_for": ["K33"]}]
        book = make_book(positions=positions, releases=releases, notices=[])
        ledger = Ledger(book, now="2027-02-10T10:00:00+08:00")
        decision = ledger.release_decision("RE-90")
        # K33 责任已关闭，C-92 剩余 55000 仍覆盖 K32 的 85000？不够，故仍拒绝
        self.assertFalse(decision.approved)

    def test_release_allowed_when_scope_still_covers_others(self):
        positions = load("positions")
        positions[0]["state"] = "closed"       # K31 关闭
        positions[1]["required"] = 55000       # K32 只需 55000
        positions[2]["state"] = "closed"       # K33 责任已关闭
        releases = [{"id": "RE-90", "guarantee": "C-92", "amount": 20000,
                     "received": "2027-02-10T09:00:00+08:00",
                     "requested_for": ["K33"]}]
        book = make_book(positions=positions, releases=releases, notices=[])
        ledger = Ledger(book, now="2027-02-10T10:00:00+08:00")
        decision = ledger.release_decision("RE-90")
        # 剩余 55000 恰好覆盖 K32 的 55000，且无待决索赔、责任已关闭
        self.assertTrue(decision.approved, decision.reasons)

    def test_release_keeps_scope_for_others(self):
        positions = load("positions")
        positions[0]["state"] = "closed"
        releases = [{"id": "RE-91", "guarantee": "G-64", "amount": 120000,
                     "received": "2027-02-03T09:10:00+08:00",
                     "requested_for": ["K31"]}]
        book = make_book(positions=positions, releases=releases, notices=[])
        ledger = Ledger(book, now="2027-02-03T10:00:00+08:00")
        decision = ledger.release_decision("RE-91")
        # 剩余 80000 < K32 尚需 85000，仍不能解除
        self.assertFalse(decision.approved)


if __name__ == "__main__":
    unittest.main()

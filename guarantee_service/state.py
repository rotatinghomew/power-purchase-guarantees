"""把交换记录汇成风控、财务与买方共同依据的业务结论。

贯穿本模块的规则：

* 每份担保只有一个可用额 ``limit × 可用程度``，拆给多个交易时合计不得超过它，
  不能因为纸面最大额度还在就同时担保两个超限承诺；
* 同一续期/换号链在任一时刻只算一个版本，有效期重叠不会把同一笔换交算成两份；
* 新保障实际成立前保留旧承诺；旧担保已不得不失效而新担保仍未明时标为待补足；
* 已冻结的银行款在确定前不得退还买方；
* 同一资金参考号只能抵偿一次，超额部分形成多付返还凭据，且不改变原索赔依据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .sources import Book, Guarantee, Notice, Position, Receipt
from .timeutil import ExchangeError, in_window, moment, now as _now

USABLE_STATUSES = ("effective", "intent", "pending")

# 可用程度：有效保函全额，银行已受理的展期全额，未受理的申请半额，信保意向三成。
_GRADE = {
    ("effective", False): 100,
    ("pending", True): 100,
    ("pending", False): 50,
    ("intent", False): 30,
}


def credit_grade(guarantee: Guarantee, *, endorsed: bool = False) -> int:
    """按《担保交存与索赔交换》认定可用程度，返回百分比。"""
    return _GRADE.get((guarantee.status, endorsed), 0)


def usable_credit(guarantee: Guarantee, *, endorsed: bool = False) -> int:
    return guarantee.limit * credit_grade(guarantee, endorsed=endorsed) // 100


@dataclass
class Allocation:
    guarantee: str
    contract: str
    amount: int
    source: str

    def as_dict(self) -> dict:
        return {
            "guarantee": self.guarantee,
            "contract": self.contract,
            "amount": self.amount,
            "source": self.source,
        }


@dataclass
class ClaimView:
    notice: Notice
    status: str
    claim_id: str | None = None
    paid_ref: str | None = None
    paid_amount: int = 0
    paid_at: datetime | None = None

    def as_dict(self) -> dict:
        return {
            "notice": self.notice.id,
            "guarantee": self.notice.guarantee,
            "contract": self.notice.contract,
            "requested": self.notice.amount,
            "delivered": self.notice.delivered.isoformat(),
            "status": self.status,
            "claim_id": self.claim_id,
            "paid_ref": self.paid_ref,
            "paid_amount": self.paid_amount,
            "paid_at": None if self.paid_at is None else self.paid_at.isoformat(),
            "reason": self.notice.reason,
        }


@dataclass
class CashView:
    contract: str
    guarantee: str | None
    ref: str
    received: int = 0
    compensated: int = 0
    frozen: int = 0
    refundable: int = 0

    def as_dict(self) -> dict:
        return {
            "contract": self.contract,
            "guarantee": self.guarantee,
            "ref": self.ref,
            "received": self.received,
            "compensated": self.compensated,
            "frozen": self.frozen,
            "refundable": self.refundable,
        }


@dataclass
class ReleaseDecision:
    release: str
    guarantee: str
    requested: int
    approved: bool
    reasons: list[str]
    retained: int
    remaining_limit: int

    def as_dict(self) -> dict:
        return {
            "release": self.release,
            "guarantee": self.guarantee,
            "requested": self.requested,
            "approved": self.approved,
            "reasons": self.reasons,
            "retained": self.retained,
            "remaining_limit": self.remaining_limit,
        }


class Ledger:
    """业务结论的唯一计算入口。

    ``peers`` 保存外方回执的已确认事实：
    ``{"claims": {notice_id: {...}}, "endorsements": {guarantee_id: {...}}}``。
    """

    def __init__(self, book: Book, *, peers: dict | None = None, now: datetime | None = None):
        self.book = book
        self.peers = peers or {}
        self.now = None if now is None else _now(now)

    def _at(self, at: datetime | None) -> datetime | None:
        if at is None:
            return self.now
        return _now(at)

    # ------------------------------------------------------------ 外方回执事实
    def endorsement(self, guarantee_id: str) -> dict | None:
        return (self.peers.get("endorsements") or {}).get(guarantee_id)

    def endorsed_effective(self, guarantee_id: str) -> bool:
        record = self.endorsement(guarantee_id)
        return bool(record and record.get("status") == "effective")

    def claim_record(self, notice_id: str) -> dict | None:
        return (self.peers.get("claims") or {}).get(notice_id)

    def _effective(self, guarantee: Guarantee) -> bool:
        return guarantee.status == "effective" or self.endorsed_effective(guarantee.id)

    # ------------------------------------------------------------ 链与可用额度
    def chain_roots(self) -> list[str]:
        return [
            g.id for g in self.book.guarantees.values() if self.book.successor_of(g.id) is None
            and not self._is_replaced(g.id)
        ]

    def _is_replaced(self, guarantee_id: str) -> bool:
        return any(
            guarantee_id in (g.extends, g.replaces)
            for g in self.book.guarantees.values()
        )

    def governing(self, guarantee_id: str, at: datetime | None = None) -> Guarantee:
        """返回到时刻 ``at`` 为止该链中真正提供保障的版本。

        * 已成立的新版本（有效保函或已受理）顶替旧版本；
        * 新版本成立前，旧版本继续作为承诺保留；
        * 同一时刻只选一个版本，有效期重叠不会把一笔换交算成两份额度。
        """
        at = self._at(at)
        chain = self.book.chain_of(self._chain_root(guarantee_id))
        established = [
            version for version in chain
            if in_window(at, version.available_at, version.expires)
            and self._effective(version)
        ]
        if established:
            return established[-1]
        retained = [
            version for version in chain
            if in_window(at, version.available_at, version.expires)
            and version.status not in ("expired", "released", "rejected")
        ]
        if retained:
            return retained[0]
        raise ExchangeError(
            f"担保 {guarantee_id} 在当前时刻既无已成立版本也无可保留版本"
        )

    def _chain_root(self, guarantee_id: str) -> str:
        """沿接替关系走到链末端，保证从任一版本都能看到整条链。"""
        current = self.book.guarantees[guarantee_id]
        while True:
            successor = self.book.successor_of(current.id)
            if successor is None:
                return current.id
            current = successor

    def chain_credit(self, root_id: str, at: datetime | None = None) -> tuple[Guarantee, int]:
        governing = self.governing(root_id, at)
        endorsed = self.endorsed_effective(governing.id)
        return governing, usable_credit(governing, endorsed=endorsed)

    def is_active(self, guarantee: Guarantee, at: datetime | None = None) -> bool:
        """该版本此刻是否是所在链的代表，且在有效窗口内。"""
        at = self._at(at)
        try:
            return self.governing(guarantee.id, at).id == guarantee.id
        except ExchangeError:
            return False

    def active_credit(self, guarantee: Guarantee, at: datetime | None = None) -> int:
        if not self.is_active(guarantee, at):
            return 0
        return usable_credit(guarantee, endorsed=self.endorsed_effective(guarantee.id))

    # ------------------------------------------------------------ 待补足标记
    def top_up_required(self, contract_id: str, at: datetime | None = None) -> bool:
        """旧担保已不得不失效，而它的接替凭证仍未成立。"""
        at = self._at(at)
        for guarantee in self.book.guarantees.values():
            if contract_id not in guarantee.contracts:
                continue
            successor = self.book.successor_of(guarantee.id)
            if successor is None or at < guarantee.expires:
                continue
            if not self._established_by(successor, at):
                return True
        return False

    def _established_by(self, guarantee: Guarantee, at: datetime) -> bool:
        """接替凭证在 ``at`` 时是否已经实际成立。"""
        if not in_window(at, guarantee.available_at, guarantee.expires):
            return False
        return self._effective(guarantee)

    # ------------------------------------------------------------ 额度分配
    def _claim_holds(self, guarantee_ids: tuple[str, ...], at: datetime | None = None) -> int:
        """已正式提出、尚未结清的索赔仍占用担保额度。

        只在索赔已经送达银行之后占用；未来才送达的请求不能预先扣减。
        """
        held = 0
        for view in self.claims(at):
            if view.notice.guarantee not in guarantee_ids:
                continue
            if view.status in ("in_transit", "awaiting_receipt"):
                held += view.notice.amount
        return held

    def allocations(self, at: datetime | None = None) -> dict[str, list[Allocation]]:
        """按链逐份拆分可用额。返回 ``{代表版本id: [分配]}``。

        先算各交易尚需保障额，再让每条链按合同顺序取用；同一交易被多份
        担保覆盖时只补足剩余缺口，避免把纸面额度叠加成超额保障。
        """
        at = self._at(at)
        result: dict[str, list[Allocation]] = {}
        remaining = {
            contract_id: self.required_of(position, at)
            for contract_id, position in self.book.positions.items()
        }
        for root_id in sorted(self.chain_roots(), key=lambda rid: self._root_key(rid, at)):
            try:
                governing, credit = self.chain_credit(root_id, at)
            except ExchangeError:
                continue
            if credit <= 0:
                continue
            chain_ids = tuple(g.id for g in self.book.chain_of(governing.id))
            available = max(0, credit - self._claim_holds(chain_ids, at))
            result[governing.id] = self._split(governing, available, remaining)
        return result

    def _root_key(self, root_id: str, at: datetime) -> tuple:
        """先采用可用程度高的担保，同等程度再按成立时间与标识，保证结果确定。"""
        try:
            governing = self.governing(root_id, at)
        except ExchangeError:
            return (1, "", root_id)
        grade = credit_grade(governing, endorsed=self.endorsed_effective(governing.id))
        return (-grade, governing.available_at.isoformat(), governing.id)

    def _split(
        self, guarantee: Guarantee, available: int, remaining: dict[str, int]
    ) -> list[Allocation]:
        shares: list[Allocation] = []
        left = available
        for contract_id in guarantee.contracts:
            position = self.book.positions.get(contract_id)
            if position is None or not self._same_parties(guarantee, position):
                continue
            if not self._covers_risk(guarantee, position):
                continue
            need = remaining.get(contract_id, 0)
            if need <= 0:
                continue
            take = min(left, need)
            if take <= 0:
                break
            shares.append(Allocation(guarantee.id, contract_id, take, guarantee.source))
            remaining[contract_id] = need - take
            left -= take
        return shares

    @staticmethod
    def _same_parties(guarantee: Guarantee, position: Position) -> bool:
        return guarantee.buyer == position.buyer and guarantee.beneficiary == position.beneficiary

    @staticmethod
    def _covers_risk(guarantee: Guarantee, position: Position) -> bool:
        return guarantee.available_at <= position.risk_until <= guarantee.expires

    def covered(self, contract_id: str, at: datetime | None = None) -> dict:
        allocations = self.allocations(at)
        items = [a for shares in allocations.values() for a in shares if a.contract == contract_id]
        guarantee_total = sum(a.amount for a in items if a.source != "财务交存")
        cash_total = sum(a.amount for a in items if a.source == "财务交存")
        return {
            "guarantee": guarantee_total,
            "cash": cash_total,
            "allocations": [a.as_dict() for a in items],
        }

    def required_of(self, position: Position, at: datetime | None = None) -> int:
        """尚需保障的最大损失。

        买方以自有资金入账的部分已经落实，直接冲减尚需担保的额；只计入
        查询时刻之前已经入账的款项。银行索赔款项属于原索赔的清偿，留待对账，
        不在此处重复冲减。
        """
        if position.state == "closed":
            return 0
        at = self._at(at)
        paid = sum(
            receipt.amount
            for receipt in self.book.receipts.values()
            if receipt.contract == position.id
            and receipt.guarantee is None
            and receipt.settled is not None
            and (at is None or receipt.settled <= at)
        )
        return max(0, position.required - paid)

    # ------------------------------------------------------------ 交易准入
    def capacity(self, contract_id: str, at: datetime | None = None) -> dict:
        at = self._at(at)
        position = self.book.positions[contract_id]
        covered = self.covered(contract_id, at)
        need = self.required_of(position, at)
        total = covered["guarantee"] + covered["cash"]
        shortfall = max(0, need - total)
        top_up = self.top_up_required(contract_id, at)

        reasons: list[str] = []
        accepted = True
        if position.state == "closed":
            accepted = False
            reasons.append("交易已结清")
        elif position.state == "breached":
            accepted = False
            reasons.append("交易已违约，按存量处理，不再新增承诺")
        if top_up:
            accepted = False
            reasons.append("旧担保已不得不失效而新保障仍未成立，待补足")
        if shortfall > 0:
            accepted = False
            reasons.append(f"尚缺保障 {shortfall} 分")
        if not reasons:
            reasons.append("担保足额且有效窗口覆盖风险期间")

        return {
            "contract": contract_id,
            "state": position.state,
            "required": need,
            "guarantee_cover": covered["guarantee"],
            "cash_cover": covered["cash"],
            "covered": total,
            "shortfall": shortfall,
            "top_up_required": top_up,
            "accepted": accepted,
            "allocations": covered["allocations"],
            "reasons": reasons,
        }

    def desk_capacity(self, at: datetime | None = None) -> dict:
        return {c: self.capacity(c, at) for c in sorted(self.book.positions)}

    # ------------------------------------------------------------ 现金
    def cash_cover(self, contract_id: str, at: datetime | None = None) -> dict | None:
        covered = self.covered(contract_id, at)
        cash = [a for a in covered["allocations"] if a["source"] == "财务交存"]
        if not cash:
            return None
        return {"usable": sum(a["amount"] for a in cash), "allocations": cash}

    def cash_views(self, at: datetime | None = None) -> list[CashView]:
        return [self._cash_view(r, at) for r in self.book.receipts.values()
                if at is None or r.settled is None or r.settled <= at]

    def _cash_view(self, receipt: Receipt, at: datetime | None = None) -> CashView:
        view = CashView(
            contract=receipt.contract,
            guarantee=receipt.guarantee,
            ref=receipt.ref,
            received=receipt.amount if receipt.settled is not None else 0,
        )
        if receipt.source != "buyer" and receipt.settled is None:
            # 银行款尚未确定：先冻结，不得退还买方
            view.frozen = receipt.amount
            return view
        view.compensated = self._credit_once(receipt)
        available = max(0, receipt.amount - view.compensated)
        if available and self.refund_blocked(receipt):
            # 同合约还有银行款未确定时，已入账余额先不退还
            view.frozen = available
        else:
            view.refundable = available
        return view

    def refund_blocked(self, receipt: Receipt) -> bool:
        """银行款未确定前，同合约冻结余额不得作为现金退还给买方。"""
        for other in self.book.receipts.values():
            if other.contract != receipt.contract or other.settled is not None:
                continue
            if other.source != "buyer":
                return True
        return False

    def _credit_once(self, receipt: Receipt) -> int:
        """入账实际用于抵偿的额；同一资金参考号只能抵偿一次。"""
        if receipt.settled is None or receipt.guarantee is not None:
            return 0
        position = self.book.positions.get(receipt.contract)
        if position is None:
            return 0
        same_ref = [
            r for r in self.book.receipts.values()
            if r.ref == receipt.ref and r.settled is not None and r.settled <= (self.now or receipt.settled)
        ]
        if not same_ref:
            return 0
        first = min(same_ref, key=lambda r: (r.settled, r.id))
        if first.id != receipt.id:
            return 0
        exposure = position.exposure_due or position.required
        return min(receipt.amount, exposure)

    def duplicate_refs(self) -> list[str]:
        seen: dict[str, int] = {}
        for receipt in self.book.receipts.values():
            if receipt.settled is None:
                continue
            seen[receipt.ref] = seen.get(receipt.ref, 0) + 1
        return sorted(ref for ref, count in seen.items() if count > 1)

    # ------------------------------------------------------------ 索赔
    def claims(self, at: datetime | None = None) -> list[ClaimView]:
        """按查询时刻列出索赔进度；未到送达时刻的请求不提前计入。"""
        at = self._at(at)
        views = []
        for notice in self.book.notices.values():
            if at is not None and notice.delivered > at:
                continue
            views.append(self._claim_view(notice))
        return views

    def _claim_view(self, notice: Notice) -> ClaimView:
        record = self.claim_record(notice.id)
        status = "awaiting_receipt" if record is None else {
            "pending": "in_transit",
            "paid": "paid",
            "rejected": "rejected",
        }.get(record.get("status"), "awaiting_receipt")
        settled_receipts = [
            r for r in self.book.receipts.values()
            if r.paid_for_claim == notice.id and r.settled is not None
        ]
        bank_paid = int(record.get("amount", 0)) if status == "paid" else 0
        total_paid = max(bank_paid, sum(r.amount for r in settled_receipts))
        settled_at = record.get("settled") if record is not None else None
        paid_at = None
        if settled_at is not None:
            paid_at = settled_at if isinstance(settled_at, datetime) else moment(settled_at, "settled")
        return ClaimView(
            notice=notice,
            status=status,
            claim_id=None if record is None else record.get("claim_id"),
            paid_ref=None if record is None else record.get("ref"),
            paid_amount=total_paid,
            paid_at=paid_at,
        )

    def claim(self, notice_id: str) -> dict:
        return self._claim_view(self.book.notices[notice_id]).as_dict()

    # ------------------------------------------------------------ 对账与多付返还
    def reconcile(self, contract_id: str, at: datetime | None = None) -> dict:
        """未履行部分的实际补偿与多付返还凭据。

        补偿可以来自银行索赔付款，也可以来自买方直接付款；
        合计超过未履行额的部分要留出返还凭据，同时保留原索赔理由与付款日期。
        """
        position = self.book.positions.get(contract_id)
        if position is None:
            raise ExchangeError(f"未知交易 {contract_id}")
        at = self._at(at) if at is not None else self.now
        exposure = position.exposure_due
        compensations: list[dict] = []
        settled_claim_ids: set[str] = set()
        for view in self.claims(at):
            if view.notice.contract != contract_id:
                continue
            if view.status == "paid" and view.paid_amount:
                settled_claim_ids.add(view.notice.id)
                compensations.append({
                    "kind": "claim",
                    "ref": view.paid_ref,
                    "amount": view.paid_amount,
                    "at": None if view.paid_at is None else view.paid_at.isoformat(),
                    "notice": view.notice.id,
                    "reason": view.notice.reason,
                })
        for receipt in self.book.receipts.values():
            if receipt.contract != contract_id or receipt.settled is None:
                continue
            if at is not None and receipt.settled > at:
                continue
            if receipt.guarantee is not None and receipt.paid_for_claim is None:
                continue
            if receipt.paid_for_claim in settled_claim_ids:
                # 同一笔索赔已按银行回执计入，财务入账不重复抵偿
                continue
            compensations.append({
                "kind": "payment",
                "ref": receipt.ref,
                "amount": receipt.amount,
                "at": receipt.settled.isoformat(),
                "notice": receipt.paid_for_claim,
                "reason": None,
            })
        total = sum(item["amount"] for item in compensations)
        overpaid = max(0, total - exposure)
        return {
            "contract": contract_id,
            "exposure_due": exposure,
            "compensated": total,
            "overpaid": overpaid,
            "compensations": compensations,
            "vouchers": (
                [{
                    "voucher": f"RETURN-{contract_id}",
                    "amount": overpaid,
                    "contract": contract_id,
                    "sources": [c["ref"] for c in compensations],
                    "original_claim_reason": next(
                        (c["reason"] for c in compensations if c["kind"] == "claim"),
                        None,
                    ),
                    "payment_dates": sorted(
                        c["at"] for c in compensations if c["at"] is not None
                    ),
                }] if overpaid else []
            ),
        }

    # ------------------------------------------------------------ 解除申请
    def release_decision(self, release_id: str, at: datetime | None = None) -> ReleaseDecision:
        request = self.book.releases[release_id]
        guarantee = self.book.guarantees.get(request.guarantee)
        if guarantee is None:
            raise ExchangeError(f"解除申请指向未知担保 {request.guarantee}")
        at = self._at(at)
        reasons: list[str] = []

        # 1. 相应责任已关闭且不再有需保障的额
        open_contracts = []
        for contract_id in request.requested_for:
            position = self.book.positions.get(contract_id)
            if position is None or position.state != "closed" or self.required_of(position, at) > 0:
                open_contracts.append(contract_id)
        if open_contracts:
            reasons.append(f"责任未关闭：{', '.join(sorted(open_contracts))}")

        # 2. 没有待决索赔
        pending = [
            view.notice.id for view in self.claims(at)
            if view.notice.guarantee == request.guarantee
            and view.status not in ("paid", "rejected")
        ]
        if pending:
            reasons.append(f"存在待决索赔：{', '.join(sorted(pending))}")

        # 3. 留下的范围仍覆盖其他交易
        others = [c for c in guarantee.contracts if c not in request.requested_for]
        retained = sum(
            self.required_of(self.book.positions[c], at)
            for c in others if c in self.book.positions
        )
        remaining_limit = guarantee.limit - request.amount
        if remaining_limit < retained:
            reasons.append(
                f"解除后限额 {remaining_limit} 分不足以覆盖其他交易 {retained} 分"
            )
        if request.amount > guarantee.limit:
            reasons.append("申请解除额超出担保最高额")

        return ReleaseDecision(
            release=release_id,
            guarantee=request.guarantee,
            requested=request.amount,
            approved=not reasons,
            reasons=reasons,
            retained=retained,
            remaining_limit=remaining_limit,
        )

    def pending_bank_funds(self, at: datetime | None = None) -> list[CashView]:
        return [v for v in self.cash_views(at) if v.frozen > 0]

    # ------------------------------------------------------------ 到期退还
    def maturity_returns(self, before: datetime | None = None, at: datetime | None = None) -> dict:
        """财务到期退还视图。

        ``before`` 给定时只列在该时刻前到期的银行担保；现金按已结清责任列出
        可退额。银行款未定的余额不列为可退，同合约有冻结银行款时也先冻结。
        """
        at = self._at(at)
        cutoff = None if before is None else _now(before)
        guarantees = []
        for guarantee in self.book.guarantees.values():
            if cutoff is not None and guarantee.expires > cutoff:
                continue
            successor = self.book.successor_of(guarantee.id)
            guarantees.append({
                "guarantee": guarantee.id,
                "source": guarantee.source,
                "currency": guarantee.currency,
                "limit": guarantee.limit,
                "expires": guarantee.expires.isoformat(),
                "status": guarantee.status,
                "governing": self.is_active(guarantee, at),
                "successor": None if successor is None else successor.id,
                "top_up_required": any(
                    self.top_up_required(c, at) for c in guarantee.contracts
                ),
            })
        cash = [
            view.as_dict()
            for view in self.cash_views(at)
            if view.refundable > 0 and not view.frozen
        ]
        return {"guarantees": guarantees, "cash_refundable": cash}

    # ------------------------------------------------------------ 按合同查询
    def contract_report(self, contract_id: str, at: datetime | None = None) -> dict:
        position = self.book.positions.get(contract_id)
        if position is None:
            raise ExchangeError(f"未知交易 {contract_id}")
        at = self._at(at)
        changes = []
        for guarantee in self.book.guarantees.values():
            if contract_id not in guarantee.contracts:
                continue
            successor = self.book.successor_of(guarantee.id)
            chain = [g.id for g in self.book.chain_of(self._chain_root(guarantee.id))]
            changes.append({
                "guarantee": guarantee.id,
                "chain": chain,
                "source": guarantee.source,
                "status": guarantee.status,
                "limit": guarantee.limit,
                "expires": guarantee.expires.isoformat(),
                "governing": self.is_active(guarantee, at),
                "credit": self.active_credit(guarantee, at),
                "successor": None if successor is None else successor.id,
                "successor_effective": (
                    None if successor is None else self._effective(successor)
                ),
            })
        return {
            "contract": contract_id,
            "state": position.state,
            "required": self.required_of(position, at),
            "capacity": self.capacity(contract_id, at),
            "guarantees": changes,
            "claims": [v.as_dict() for v in self.claims(at) if v.notice.contract == contract_id],
            "cash": [self._cash_view(r).as_dict() for r in self.book.receipts.values()
                     if r.contract == contract_id
                     and (at is None or r.settled is None or r.settled <= at)],
            "reconciliation": self.reconcile(contract_id, at),
        }

    def portfolio_report(self, at: datetime | None = None) -> dict:
        return {
            "contracts": {c: self.contract_report(c, at) for c in sorted(self.book.positions)},
            "claims": [v.as_dict() for v in self.claims(at)],
            "cash": [v.as_dict() for v in self.cash_views(at)],
            "pending_bank_funds": [v.as_dict() for v in self.pending_bank_funds(at)],
            "duplicate_refs": self.duplicate_refs(),
            "maturity_returns": self.maturity_returns(at=at),
            "releases": {
                rid: self.release_decision(rid, at).as_dict() for rid in sorted(self.book.releases)
            },
        }

"""服务层：把存储、业务结论与外方回执接起来，并按角色给出可办事项。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .peer_client import PeerClient, PeerConflict, PeerError, PeerResult
from .sources import ExchangeError
from .state import Ledger
from .store import Store

ROLES = ("risk", "finance", "buyer")

# 各角色可办理与可查询的范围。
_ROLE_CAPABILITIES = {
    "risk": {"read_capacity", "read_contract", "read_claims", "submit_claim", "refresh_endorsement"},
    "finance": {
        "read_contract", "read_cash", "read_claims", "submit_claim",
        "refresh_endorsement", "approve_release", "read_release",
    },
    "buyer": {"read_own_contract", "read_own_release", "request_release", "read_payment"},
}


class PermissionDenied(PermissionError):
    pass


class Service:
    def __init__(
        self,
        database: Path | str,
        *,
        data_dir: Path | str | None = None,
        peer: PeerClient | None = None,
        clock=None,
    ):
        self.store = Store(database, data_dir=data_dir)
        self.peer = peer
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ---------------------------------------------------------------- 读取
    def now(self) -> datetime:
        return self.clock()

    def ledger(self, at: datetime | None = None) -> Ledger:
        return Ledger(
            self.store.book(),
            peers=self.store.peer_facts(),
            now=at or self.now(),
        )

    def capacity(self, at=None) -> dict:
        return self.ledger(at).desk_capacity(at)

    def contract(self, contract_id: str, at=None) -> dict:
        return self.ledger(at).contract_report(contract_id, at)

    def claim_status(self, notice_id: str) -> dict:
        return self.ledger().claim(notice_id)

    def cash(self, at=None) -> list[dict]:
        return [view.as_dict() for view in self.ledger(at).cash_views(at)]

    def portfolio(self, at=None) -> dict:
        return self.ledger(at).portfolio_report(at)

    # ---------------------------------------------------------------- 外方回执
    def _submit(self, path: str, payload: dict) -> PeerResult:
        if self.peer is None:
            raise PeerError("未配置外方接口")
        return self.peer.submit(path, payload)

    def submit_claim(self, notice_id: str, *, at=None) -> dict:
        """把已送达的索赔提交银行，并把回执记为已确认事实。

        回执 pending 记为在途；paid 记赔付参考号与金额；rejected 记拒绝。
        请求被断连后经 GET 补回同样落成事实，不因重送改变原索赔依据。
        """
        book = self.store.book()
        notice = book.notices.get(notice_id)
        if notice is None:
            raise ExchangeError(f"未知索赔 {notice_id}")
        payload = {
            "guarantee": notice.guarantee,
            "contract": notice.contract,
            "amount": notice.amount,
        }
        result = self._submit(f"/claims/{notice_id}", payload)
        body = result.body
        status = body.get("status")
        if status not in ("pending", "paid", "rejected"):
            raise PeerError(f"索赔 {notice_id} 回执状态未知：{status!r}")
        if status == "paid":
            for field in ("ref", "amount", "settled"):
                if field not in body:
                    raise PeerError(f"赔付回执缺少 {field}")
        self.store.save_peer_fact("claims", notice_id, body)
        return {
            "notice": notice_id,
            "status": status,
            "claim_id": body.get("claim_id"),
            "ref": body.get("ref"),
            "amount": body.get("amount"),
            "settled": body.get("settled"),
            "recovered": result.recovered,
        }

    def refresh_claim(self, notice_id: str) -> dict:
        """查询推进后的银行回执。"""
        if self.peer is None:
            raise PeerError("未配置外方接口")
        body = self.peer.query(f"/claims/{notice_id}")
        self.store.save_peer_fact("claims", notice_id, body)
        return self.claim_status(notice_id)

    def refresh_endorsement(self, guarantee_id: str) -> dict:
        """提交续期/换号凭证，按回执确认新担保是否实际成立。

        银行可能附修订条款，也可能换号另发，因此按凭证标识提交并由回执
        决定它是否已生效；未生效时旧承诺继续保留。
        """
        book = self.store.book()
        guarantee = book.guarantees.get(guarantee_id)
        if guarantee is None:
            raise ExchangeError(f"未知担保 {guarantee_id}")
        predecessor = guarantee.replaces or guarantee.extends
        payload = {"guarantee": guarantee_id}
        if predecessor is not None:
            payload["replaces"] = predecessor
        result = self._submit(f"/endorsements/{guarantee_id}", payload)
        body = result.body
        if body.get("status") not in ("pending", "effective", "rejected"):
            raise PeerError(f"担保 {guarantee_id} 回执状态未知：{body.get('status')!r}")
        self.store.save_peer_fact("endorsements", guarantee_id, body)
        return {
            "guarantee": guarantee_id,
            "status": body.get("status"),
            "effective_at": body.get("effective_at"),
            "recovered": result.recovered,
        }

    def query_endorsement(self, guarantee_id: str) -> dict:
        """查询推进后的续期回执；未生效时旧承诺继续保留。"""
        if self.peer is None:
            raise PeerError("未配置外方接口")
        body = self.peer.query(f"/endorsements/{guarantee_id}")
        if body.get("status") not in ("pending", "effective", "rejected"):
            raise PeerError(f"担保 {guarantee_id} 回执状态未知：{body.get('status')!r}")
        self.store.save_peer_fact("endorsements", guarantee_id, body)
        return {
            "guarantee": guarantee_id,
            "status": body.get("status"),
            "effective_at": body.get("effective_at"),
        }

    # ---------------------------------------------------------------- 解除签准
    def approve_release(self, release_id: str, *, at=None) -> dict:
        """财务签准部分解除。

        在同一个串行事务里重算：责任关闭、无待决索赔、留存范围覆盖其他交易。
        另一部门同时报未清责任时，后到的签准必然看到最新事实并得到一致结论。
        """
        current = self.now() if at is None else at
        with self.store.transaction():
            ledger = Ledger(self.store.book(), peers=self.store.peer_facts(), now=current)
            decision = ledger.release_decision(release_id, current)
            body = decision.as_dict()
            body["version"] = self.store.version
            self.store.record_decision(release_id, decision.approved, body)
        latest = self.store.latest_decision(release_id)
        return {
            "release": release_id,
            "approved": decision.approved,
            "reasons": decision.reasons,
            "retained": decision.retained,
            "remaining_limit": decision.remaining_limit,
            "stale": not (latest and latest["current"]),
            "decision_version": latest["version"] if latest else None,
        }

    def request_release(
        self,
        *,
        guarantee: str,
        amount: int,
        requested_for: list[str],
        received: str | None = None,
    ) -> dict:
        """买方提出部分解除申请，由财务随后签准。"""
        from .timeutil import moment

        row = {
            "id": f"RE-{len(self.store.rows('releases')) + 1}",
            "guarantee": guarantee,
            "amount": amount,
            "received": received or self.now().isoformat(),
            "requested_for": requested_for,
        }
        # 标识沿用来源规则，避免与已有申请碰撞
        while row["id"] in {r["id"] for r in self.store.rows("releases")}:
            row["id"] = f"RE-{int(row['id'].split('-')[1]) + 1}"
        moment(row["received"], "received")
        self.store.insert_record("releases", row)
        return {"release": row["id"], "status": "received",
                "decision": self.store.latest_decision(row["id"])}

    # ---------------------------------------------------------------- 角色视图
    def check_role(self, role: str, action: str) -> None:
        if role not in ROLES:
            raise PermissionDenied(f"未知角色 {role}")
        if action not in _ROLE_CAPABILITIES[role]:
            raise PermissionDenied(f"角色 {role} 不能办理 {action}")

    def contract_view(self, role: str, contract_id: str, at=None) -> dict:
        self.check_role(role, "read_contract" if role != "buyer" else "read_own_contract")
        report = self.contract(contract_id, at)
        if role == "buyer":
            ledger = self.ledger(at)
            buyer = ledger.book.positions[contract_id].buyer
            return {
                "contract": contract_id,
                "buyer": buyer,
                "state": report["state"],
                "required": report["required"],
                "guarantees": [
                    {
                        "guarantee": item["guarantee"],
                        "source": item["source"],
                        "status": item["status"],
                        "expires": item["expires"],
                        "governing": item["governing"],
                        "top_up_required": ledger.top_up_required(contract_id, at),
                    }
                    for item in report["guarantees"]
                ],
                "claims": [
                    {k: c[k] for k in ("notice", "status", "requested", "paid_amount")}
                    for c in report["claims"]
                ],
                "cash": [
                    {k: c[k] for k in ("ref", "received", "refundable", "frozen")}
                    for c in report["cash"]
                ],
            }
        if role == "finance":
            return {
                "contract": contract_id,
                "state": report["state"],
                "cash": report["cash"],
                "claims": report["claims"],
                "reconciliation": report["reconciliation"],
                "pending_bank_funds": [
                    v.as_dict() for v in self.ledger(at).pending_bank_funds(at)
                    if v.contract == contract_id
                ],
                "capacity": report["capacity"],
            }
        return report

    def capacity_view(self, role: str, at=None) -> dict:
        self.check_role(role, "read_capacity")
        return self.capacity(at)

    def release_view(self, role: str, release_id: str) -> dict:
        self.check_role(
            role, "read_release" if role == "finance" else "read_own_release"
        )
        decision = self.ledger().release_decision(release_id).as_dict()
        latest = self.store.latest_decision(release_id)
        return {
            "decision": decision,
            "last_approved": None if latest is None else {
                "version": latest["version"],
                "current": latest["current"],
            },
        }

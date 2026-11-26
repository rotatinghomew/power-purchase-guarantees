"""把各参与方合成单据读成内存记录。

`data/` 中的每个集合是 UTF-8 JSON 数组，``id`` 是集合内来源标识。
这里只做结构与类型校验，不做业务判断；业务判断由 state 模块完成。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .timeutil import ExchangeError, cents, moment


@dataclass(frozen=True)
class Guarantee:
    id: str
    source: str
    buyer: str
    beneficiary: str
    available_at: datetime
    expires: datetime
    limit: int
    contracts: tuple[str, ...]
    status: str
    currency: str = "CNY"
    extends: str | None = None
    replaces: str | None = None

    @classmethod
    def from_row(cls, row: dict) -> "Guarantee":
        contracts = row.get("contracts")
        if not isinstance(contracts, list) or not contracts:
            raise ExchangeError(f"担保 {row.get('id')} 缺少可覆盖合同")
        if len(set(contracts)) != len(contracts):
            raise ExchangeError(f"担保 {row.get('id')} 合同重复列出")
        status = row.get("status")
        if status not in (
            "effective", "pending", "intent", "expired", "released", "rejected"
        ):
            raise ExchangeError(f"担保 {row.get('id')} 状态未知：{status!r}")
        currency = str(row.get("currency") or "CNY").upper()
        if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
            raise ExchangeError(f"担保 {row.get('id')} 币种无效：{currency!r}")
        available = moment(row.get("available_at"), "available_at")
        expires = moment(row.get("expires"), "expires")
        if available >= expires:
            raise ExchangeError(f"担保 {row.get('id')} 可用时刻不早于到期时刻")
        return cls(
            id=str(row["id"]),
            source=str(row["source"]),
            buyer=str(row["buyer"]),
            beneficiary=str(row["beneficiary"]),
            available_at=available,
            expires=expires,
            limit=cents(row.get("limit"), "limit"),
            contracts=tuple(contracts),
            status=status,
            currency=currency,
            extends=None if row.get("extends") is None else str(row["extends"]),
            replaces=None if row.get("replaces") is None else str(row["replaces"]),
        )


@dataclass(frozen=True)
class Position:
    id: str
    buyer: str
    beneficiary: str
    required: int
    risk_until: datetime
    state: str
    exposure_due: int = 0

    @classmethod
    def from_row(cls, row: dict) -> "Position":
        if row.get("state") not in (
            "proposed", "confirmed", "short_delivery", "closed", "breached"
        ):
            raise ExchangeError(f"交易 {row.get('id')} 状态未知：{row.get('state')!r}")
        return cls(
            id=str(row["id"]),
            buyer=str(row["buyer"]),
            beneficiary=str(row["beneficiary"]),
            required=cents(row.get("required"), "required"),
            risk_until=moment(row.get("risk_until"), "risk_until"),
            state=str(row["state"]),
            exposure_due=cents(row.get("exposure_due", 0), "exposure_due"),
        )


@dataclass(frozen=True)
class Notice:
    """担保有效期间送达银行的正式索赔请求。"""

    id: str
    guarantee: str
    contract: str
    amount: int
    delivered: datetime
    reason: str | None = None

    @classmethod
    def from_row(cls, row: dict) -> "Notice":
        return cls(
            id=str(row["id"]),
            guarantee=str(row["guarantee"]),
            contract=str(row["contract"]),
            amount=cents(row.get("amount"), "amount"),
            delivered=moment(row.get("delivered"), "delivered"),
            reason=None if row.get("reason") is None else str(row["reason"]),
        )


@dataclass(frozen=True)
class Receipt:
    """财务侧的实际入账。``settled`` 表示已经入账。"""

    id: str
    source: str
    ref: str
    contract: str
    guarantee: str | None
    amount: int
    settled: datetime | None = None
    paid_for_claim: str | None = None

    @classmethod
    def from_row(cls, row: dict) -> "Receipt":
        if not row.get("ref"):
            raise ExchangeError(f"入账 {row.get('id')} 缺少资金参考号")
        settled = row.get("settled")
        return cls(
            id=str(row["id"]),
            source=str(row["source"]),
            ref=str(row["ref"]),
            contract=str(row["contract"]),
            guarantee=None if row.get("guarantee") is None else str(row["guarantee"]),
            amount=cents(row.get("amount"), "amount"),
            settled=None if settled is None else moment(settled, "settled"),
            paid_for_claim=None
            if row.get("paid_for_claim") is None
            else str(row["paid_for_claim"]),
        )


@dataclass(frozen=True)
class ReleaseRequest:
    """买方提出的部分解除担保申请。"""

    id: str
    guarantee: str
    amount: int
    received: datetime
    requested_for: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, row: dict) -> "ReleaseRequest":
        requested_for = row.get("requested_for", [])
        if not isinstance(requested_for, list) or not requested_for:
            raise ExchangeError(f"解除申请 {row.get('id')} 未指明合同")
        return cls(
            id=str(row["id"]),
            guarantee=str(row["guarantee"]),
            amount=cents(row.get("amount"), "amount"),
            received=moment(row.get("received"), "received"),
            requested_for=tuple(str(c) for c in requested_for),
        )


@dataclass
class Book:
    guarantees: dict[str, Guarantee] = field(default_factory=dict)
    positions: dict[str, Position] = field(default_factory=dict)
    notices: dict[str, Notice] = field(default_factory=dict)
    receipts: dict[str, Receipt] = field(default_factory=dict)
    releases: dict[str, ReleaseRequest] = field(default_factory=dict)

    @classmethod
    def from_dir(cls, directory: Path | str, files: Iterable[str] | None = None) -> "Book":
        """从资料目录加载。缺失的集合按空处理，便于增量同步。"""
        directory = Path(directory)
        names = {
            "guarantees": Guarantee,
            "positions": Position,
            "notices": Notice,
            "receipts": Receipt,
            "releases": ReleaseRequest,
        }
        if files is not None:
            names = {k: v for k, v in names.items() if k in files}
        book = cls()
        for name, kind in names.items():
            path = directory / f"{name}.json"
            if not path.exists():
                continue
            rows = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ExchangeError(f"{path.name} 应为 JSON 数组")
            mapping = getattr(book, name)
            for row in rows:
                record = kind.from_row(row)
                if record.id in mapping:
                    raise ExchangeError(f"{name} 中标识重复：{record.id}")
                mapping[record.id] = record
        book.check_references()
        return book

    def add(self, collection: str, row: dict) -> Any:
        """按来源集合追加一条记录，标识仍须唯一。"""
        kinds = {
            "guarantees": Guarantee,
            "positions": Position,
            "notices": Notice,
            "receipts": Receipt,
            "releases": ReleaseRequest,
        }
        if collection not in kinds:
            raise ExchangeError(f"未知集合：{collection}")
        mapping = getattr(self, collection)
        record = kinds[collection].from_row(row)
        if record.id in mapping:
            raise ExchangeError(f"{collection} 中标识重复：{record.id}")
        mapping[record.id] = record
        return record

    def check_references(self) -> None:
        for notice in self.notices.values():
            if notice.guarantee not in self.guarantees:
                raise ExchangeError(f"索赔 {notice.id} 指向未知担保 {notice.guarantee}")
            if notice.contract not in self.positions:
                raise ExchangeError(f"索赔 {notice.id} 指向未知交易 {notice.contract}")
        for receipt in self.receipts.values():
            if receipt.guarantee is not None and receipt.guarantee not in self.guarantees:
                raise ExchangeError(
                    f"入账 {receipt.id} 指向未知担保 {receipt.guarantee}"
                )
        for item in self.releases.values():
            if item.guarantee not in self.guarantees:
                raise ExchangeError(f"解除申请 {item.id} 指向未知担保 {item.guarantee}")
        for guarantee in self.guarantees.values():
            for link, label in ((guarantee.extends, "被替代凭证"), (guarantee.replaces, "换号前凭证")):
                if link is not None and link not in self.guarantees:
                    raise ExchangeError(
                        f"担保 {guarantee.id} 指向未知{label} {link}"
                    )
        for guarantee in self.guarantees.values():
            if sum(
                1
                for other in self.guarantees.values()
                if guarantee.id in (other.extends, other.replaces)
            ) > 1:
                raise ExchangeError(f"担保 {guarantee.id} 同时被多份凭证接替")

    @staticmethod
    def _predecessor_link(guarantee: Guarantee) -> str | None:
        """续期与换号都用同一套接替关系处理。"""
        return guarantee.replaces if guarantee.replaces is not None else guarantee.extends

    def chain_of(self, guarantee_id: str) -> list[Guarantee]:
        """沿接替关系向前回溯，返回从旧到新。"""
        seen: list[str] = []
        current = self.guarantees[guarantee_id]
        while True:
            if current.id in seen:
                raise ExchangeError("续期链出现闭环")
            seen.append(current.id)
            link = self._predecessor_link(current)
            if link is None:
                break
            current = self.guarantees[link]
        return [self.guarantees[item] for item in reversed(seen)]

    def successor_of(self, guarantee_id: str) -> Guarantee | None:
        """直接接替该凭证的下一版，无论同号续期还是换号另发。"""
        for guarantee in self.guarantees.values():
            if guarantee_id in (guarantee.extends, guarantee.replaces):
                return guarantee
        return None

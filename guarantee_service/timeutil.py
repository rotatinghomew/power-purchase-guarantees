"""交换记录的时间、金额与标识处理。

约定要点（见 docs/exchange.md）：

* 金额是整数分，不接受浮点；
* 所有时限都带时区，按时刻比较，期限区间左闭右开；
* 同一续期链上 ``extends`` 只指向前一版凭证。
"""

from __future__ import annotations

from datetime import datetime, timezone


class ExchangeError(ValueError):
    """交换资料不符合约定。"""


def cents(value, field="amount"):
    """把记录中的金额规范成整数分。

    浮点金额会带来不可控的舍入，直接拒绝；负值也不符合业务含义。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExchangeError(f"{field} 必须是整数分")
    if value < 0:
        raise ExchangeError(f"{field} 不能为负")
    return value


def moment(value, field="time"):
    """解析带时区的 ISO 时刻。

    无时区的值无法与不同来源的到期时刻排先后，必须视为不合格。
    """
    if not isinstance(value, str) or not value:
        raise ExchangeError(f"{field} 必须是带时区的时刻")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ExchangeError(f"{field} 不是有效时刻") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExchangeError(f"{field} 缺少时区")
    return parsed


def now(value=None):
    """统一当前时刻；测试可注入固定时刻。"""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        result = value
    else:
        result = moment(value, "now")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ExchangeError("now 缺少时区")
    return result


def in_window(at: datetime, available_at: datetime, expires: datetime) -> bool:
    """期限左闭右开：可用时刻起算，到期时刻本身不再有效。"""
    return available_at <= at < expires

# 履约保障服务

把跨区购电合同下的四类决定接成一个服务：交易台能否继续接单、财务现金与保函的
退还、银行的续期与换号、以及索赔与付款的对账。资料格式沿用
[《担保交存与索赔交换》](exchange.md)。

## 模块

| 模块 | 作用 |
| --- | --- |
| `sources.py` | 读取 `data/` 五类来源记录并校验结构；续期/换号链回溯 |
| `timeutil.py` | 整数分、带时区时刻、左闭右开期限 |
| `state.py` | 业务结论：额度分配、接单准入、现金、索赔、对账、解除 |
| `store.py` | SQLite 持久化来源记录、外方事实、签准留痕；串行事务 |
| `peer_client.py` | 提交/查询外方报文，处理断连补查与 409 冲突 |
| `service.py` | 角色化接口与解除签准 |
| `cli.py` | 命令行与只读 JSON 接口 |

## 业务规则落点

**额度不重复计算。** 每份担保只有一个可用额 `limit × 可用程度`。同一续期/换号链
在任一时刻只选一个代表版本（`Ledger.governing`）：新版本成立后顶替旧版本，
成立前旧版本继续作为承诺，因此有效期重叠不会把一笔换交算成两份。多份担保覆盖
同一交易时按剩余缺口补足，不叠加纸面额度。

**可用程度。** 有效保函全额；银行已受理的展期（外方回执 `effective`）全额；
仅有续期申请、银行未受理半额；信用保险意向三成（`credit_grade`）。现金交存账户
按其自身有效窗口计入，不与银行保函互换受益范围。

**接单判断用最新事实。** `Ledger.capacity` 只看当前有效担保、已受理展期与已入账
现金。旧担保已不得不失效而接替凭证仍未成立时标 `top_up_required`；补足不影响存量
交易按自身状态继续处理。

**索赔。** 送达银行的索赔在结清前占用该链额度（`_claim_holds`），送达前不占用。
回执 `pending` 记为在途，`paid` 记赔付参考号与金额，`rejected` 释放占用。未收到
回执时可查询。

**现金。** 银行款 `settled` 缺失时冻结，不得退还买方；同合约有冻结银行款时该合约
其余已入账余额也先不退还（`refund_blocked`）。同一资金参考号只抵偿一次。

**对账与返还。** 银行赔付与买方直接付款合计超过未履行额的部分形成
`RETURN-<合约>` 凭据，保留原索赔理由与各笔付款日期（`Ledger.reconcile`）。

**解除。** 财务签准四项条件：责任已关闭、无待决索赔、留存范围仍覆盖其他交易、
申请额不超最高额。签准在串行事务中重算并留痕；事实随后变化时，先前结论标记为
非当前（`stale`）。

## 用法

```sh
# 交易台：可接单额度
python3 -m guarantee_service.cli --db svc.db --at 2027-02-02T14:00:00+08:00 capacity

# 按合同、按角色查询
python3 -m guarantee_service.cli --db svc.db contract K31 --role finance

# 提交索赔并落账（需先启动 python3 peer.py --port 8412）
python3 -m guarantee_service.cli --db svc.db --peer http://127.0.0.1:8412 claim NC-12

# 财务签准解除
python3 -m guarantee_service.cli --db svc.db release RE-89

# 只读 JSON 接口
python3 -m guarantee_service.cli --db svc.db --port 8413 api
```

## 测试

```sh
python3 -m unittest discover -s tests -v
```

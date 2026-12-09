# 整班核账：两册对账、查票计划、工时结转与原单恢复

`diagnose-current-inputs` 负责交班时核对每个候选的最新观测；跨帧累计
守恒由 `service/domain/reconcile.py` 与诊断路径共同执行。新增动作全部走
同一套 JSON 入口（CLI 子命令或 `POST /v1/actions/<action>`），输入校验、
事务、审计与错误码约定与既有动作一致。

## 1. 累计换苗五户后报三户

同一绑定代际（班）内，`sent / opened / confirmed` 是累计计数，只许上升。
诊断读取最新可用原票（`live_frame`），并与同代际更早原票的历史最大值
比较；任一累计字段回退都会在 `findings[].causes` 中给出
`funnel_order`，并在顶层 `conservation.regressions` 中给出
`key/field/current/previous_max/sequence/observed_at`。补发不低于历史
最大值的正确原票后，诊断恢复 `violations: 0`。决策路径
（`rank-plant-swap-windows`）对同样回退的候选不予履约。

## 2. 两册每格至少一本抄对，凭原票认定唯一整班账

`reconcile-shift-ledger`（别名：`reconcile-shift-account`、
`reconcile-ledger`、`reconcile-shift`、`reconcile-current-shift`、
`reconcile-accounts`、`shift-reconcile`、`audit-shift-ledger`）接收
两册：

```json
{
  "scope": "summer-seedlings",
  "shift": "night-11",
  "at": 110,
  "fields": ["sent", "opened", "confirmed", "remaining"],
  "ledgers": [
    {"name": "册甲", "cells": {"glasshouse-desk:confirmed": 5, "...": "..."}},
    {"name": "册乙", "cells": {"glasshouse-desk:confirmed": 5, "...": "..."}}
  ]
}
```

- 单元格标识为 `<候选 key>:<字段>`；默认网格是 2 个在册候选 × 4 个
  计数字段，即八格。
- 库内原票（最新可用帧）构成权威 `authority`；每格以原票值为准，
  `cell_results[].correct_books` 记录哪一册抄对（业务保证每格至少一册
  正确）。两册一致但无原票时取一致值；两册冲突且无原票时进入
  `conflicts`，`unique=false`。
- 输出 `account` 为按格排序的唯一整班账，`fingerprint` 是规范 JSON 的
  摘要；同一 `(scope, shift)` 重复提交同一份账返回 `reused: true`，
  权威账变化返回 409 `shift_account_changed`。
- 也可用 `authority` 直接传入原票映射，或用 `cells` 指定网格顺序；
  纯函数入口为 `reconcile.reconcile_ledgers(cells, books, authority)`。

## 3. 查票与留人：主导即换单

`plan-shift-verification`（别名 `choose-verification-plan`、
`plan-reconciliation-order`、`plan-staffing` 等）实现翻票/留人的
Pareto 主导规则：若方案 B 翻票不更多且留人不更多、且至少一项更优，
则 B 主导现任方案，返回 `switched: true` 与 `selected`。

不带 `plans` 时使用往季口径：百班中 93 班一票即结
（`one_ticket_rate=0.93`），夜班按查四票留够人
（`night-check-four: tickets=4, staff=4`），班班查三票
（`uniform-check-three: tickets=3, staff=3`）主导夜班方案，
结论切换为 `uniform-check-three`，百班翻票总量 400→300、少留 1 人。
显式输入 `{"plans": [...], "incumbent": "name"}` 可评估任意方案对。

## 4. 并发时延

核账读路径使用按候选的索引查询与纯内存合并；两人并发核八格
（2 个工作线程、16 次八格请求）时 p95 远低于 80ms，回归测试
`tests/test_reconcile_spec.py::HttpConcurrentReconcileSlaTests`
断言 p95 ≤ 80ms。

## 5. 迟到原票工时结转与原单恢复

- `record-late-ticket-credit`（别名 `record-shift-credit`、
  `apply-late-ticket-credit`、`carry-shift-credit`）按
  `(scope, shift, ticket)` 幂等登记迟到原票省下的工时 `hours`，
  `target_shift` 指定归入的下一班；同票同内容重放返回
  `recorded:false, replayed:true`，内容变化返回 409 `credit_conflict`。
  下一班执行 `reconcile-shift-ledger` 时结果带 `carried_hours`，
  `read-shift-credits` 给出各班结转余额。
- `settle-shift-order`（别名 `refund-shift-order`、
  `recover-shift-order`、`settle-refund`）以原始订单号 `order_id`
  为主键做结算/退苗：首次写入返回 `recorded:true`；中断后凭同一原单
  重试（包括重启进程后的新 Application）返回原结果且
  `replayed:true`，结算表始终只有一行，不重复退；同单号不同内容
  返回 409 `order_conflict`。`read-shift-settlement` 可回读原单结果。

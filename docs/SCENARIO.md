# 社区花苗交换日的换领确认曝光的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-plant-swap-windows` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-plant-swap-windows` | `edition`、`accepted` |
| 2 | `publish-swap-windows` | `edition`、`epoch` |
| 3 | `bind-swap-roster` | `generation` |
| 4 | `ingest-swap-funnel` | `recorded` |
| 5 | `bind-swap-roster` | `generation` |
| 6 | `ingest-swap-funnel` | `recorded` |
| 7 | `rank-plant-swap-windows` | `selected`、`epoch` |
| 8 | `record-plant-swap-outcome` | `recorded`、`item` |
| 9 | `ingest-swap-funnel` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `rank-plant-swap-windows` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `ingest-swap-funnel` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `rank-plant-swap-windows` | `selected` |
| 16 | `ingest-swap-funnel` | HTTP 409 |
| 17 | `sample-outcomes` | 业务成功 |

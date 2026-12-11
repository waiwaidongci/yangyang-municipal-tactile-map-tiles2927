# 触觉街区地图的可更换凸纹拼块的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recall-tactile-map-layout` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-tactile-map-stock` | `accepted` |
| 2 | `publish-tactile-map-stock` | `version` |
| 3 | `measure-tile-inspections` | `revision`、`incident_count` |
| 4 | `recall-tactile-map-layout` | `status`、`revision` |
| 5 | `measure-tile-inspections` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-map-layout` | HTTP 409 |
| 8 | `recall-tactile-map-layout` | `status`、`options` |
| 9 | `measure-tile-inspections` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `recall-tactile-map-layout` | `status`、`revision` |
| 12 | `release-map-layout` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
| 14 | `diagnose-incidents` | `incident_count` |

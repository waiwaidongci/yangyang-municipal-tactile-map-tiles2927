# 槐湾市政触觉地图拼片召回

## 现场流程

槐湾市政导览组改版步行广场的触觉地图，检修员逐片按材料批号和比例复核，每次只更换待处理的局部。在手清单有时把旧版比例抄到新栈，封存批次也可能与正常库存同页。

先按类型、比例、材料和封存批次筛选实际在手拼片，枚举旋转后保留坐标相邻边上相同的凹凸接口。模型以最少可用候选的单元格先求解并排除重用，按磨损和旋转量排序。

## 数据与判定

- 来源目录管理员整理实物、资源与时窗上限，暂存相同内容可重复读取，发布通过 `expected_version` 防止覆盖新数据。
- 运营人员以 `stream` 和连续 `revision` 提交一次工作范围内的完整实测记录。每个 `event` 使用可追踪标识。补录时把完整修订后记录送入新版本。
- 诊断逐条检查实际值与目录上限和同帧汇总是否一致。`residual` 表示偏差量。计数、秒、人与秒的乘积等不同单位按规则分别汇总。每条异常均有对象、实测证据和产生版本。
- 分析后的开单、更新和闭单事件保留在同一条流的历史。报告由数据推导。闭单表示同一不变量在修订帧中已恢复。
- 建议固定目录和实测帧版本。发现异常时暂停下发。已保存的建议可追溯，后续新的目录或实测帧会要求重新推荐。择一签发时将操作员、候选和版本写在回执中。

| CLI 子命令 / HTTP 动作 | 现场用途 |
| --- | --- |
| `stage-tactile-map-stock` | 校验并暂存来源目录，列明格式异常及记录行号 |
| `publish-tactile-map-stock` | 按前一版本切换活动目录 |
| `measure-tile-inspections` | 接收归一化测量并立即计算残差和异常变化 |
| `diagnose-incidents` | 核查当前或指定帧的状态 |
| `incident-history` | 回溯开单、更新和闭单证据 |
| `recall-tactile-map-layout` | 生成候选或按不变量给出暂停状态 |
| `release-map-layout` | 将仍有效的候选签成现场回执 |
| `record-handover-order` | 登记一个班次的交班单及条目，可带换单号链 |
| `record-handover-renumber` | 记录同一张交班单的单号变更 |
| `compare-handover-orders` | 按实体片号（辅以单号别名链）核对两张交班单 |
| `verify-handover-tile` | 两班对同一块片的两张交班单做快速回查 |
| `lookup-handover-number` | 凭任意新旧单号沿换单链查回两张原单 |
| `open-tile-recovery-order` | 圈定领用回执、登记存根并生成追片单与排班 |
| `reveal-recovery-stub` | 档案员揭一联并登记答复；同一联重试不重复占班 |
| `register-late-handover-record` | 登记晚到交接记录，可排除某家 |
| `add-recovery-stubs` | 待补证后补登存根并重新规划 |
| `replan-recovery-order` | 按策略或帕累托选项改排查询顺序 |
| `inspect-recovery-order` | 回读追片单：两边最晚班次、头班存根、证据与任务 |
| `assign-recovery-task` | 唯一锁定后凭原回执签发取回差事 |
| `inspect-pickup-receipt` | 查回执当时签的片号及其名下取回任务 |

用于计时的数字为 UTC Unix 秒，除业务单独描述的收货截止外，区间左闭右开。演示从干净测量开始，随后补录一批有偏差的数据，观察暂停判定，再用新帧修正和签发。在新 SQLite 文件中可以重放同一次工作流程。签发只交付一张决策记录，后续实物交接沿用现场台账。

## 交班比对与追片单

早班与晚班核对的是同一块触觉拼片。晚班抄新单或再次换单号时，若只按单据行号/单号做集合差，会得到“添一条、撤一条”的假象。`compare-handover-orders` 先保留单据级原始增删供审计，再以稳定的实体片号为主键、换单号并查集为后备，把两行配成同一实体；实物口径只看两片在架状态：

- 片始终在架、仅单号变化：单据级仍可见一条增、一条删，但 `physical_change=0`、`shortage_count=0`（实物变动报零块）。
- 早晨在架、交班时已离架：`shortage_count=1`、`shortage_tiles=[片号]`，并给出 `recovery_required=true`，库管据此开追片单。
- `lookup-handover-number` 沿换单号链与抄录血缘返回全部关联交班单，两张原单始终可查。
- `verify-handover-tile` 是只走索引的按片回查路径；两班各连续查十次、共二十次时，至少十九次耗时低于 100 毫秒。

追片单把每张已签发且列出该片的领用回执圈入，库管登记手上的存根。一张存根是一次集合询问：揭看答复说明实领人是否在该存根列出的几家之中，每揭一张占一个班次，下一班按答复在决策树中选下一张。共用一张复写底纸的存根归入同一 `carbon_group`：揭看其中一联后，同组其余联不可再揭，规划树在任意路径上至多使用同组一张。

开单时 `open-tile-recovery-order` 枚举满足碳纸约束的自适应决策树，要求对每个候选家都能唯一锁定；不存在这样的策略时，追片单置为 `pending_evidence`（待补证），`dispatch_allowed=false`，仓库暂缓派人；补登存根后可重新规划。

校方与其他领用点分别报可等班数（`school_deadline`、`other_deadline`）。规划给出所选树在每一侧的最坏锁定班次 `school_max_shifts`/`other_max_shifts` 与头一班要揭的 `first_stub_id`，并返回全部帕累托选项。两边期限能同时满足时按期限办；冲突时照样开单（`conflict=true`），但所选安排必须是帕累托最优——若另一查法能让一侧少等一班而另一侧不多等，`replan-recovery-order` 可切换到该安排（默认按学校赶课优先的截止缺口排序，也支持 `policy=balanced|minimax|min_total|other_first`）。五张存根示例（学校、东/西/南三站各一张独存根，加一张“学校或东站”合问存根；期限学校 1 班、其他 2 班）的帕累托前沿为 `(学校1, 其他3)`（头班揭学校独存根）与 `(学校2, 其他2)`（头班揭合问存根）。

运行期档案员每揭一联即登记答复；`reveal-recovery-stub` 对同一 `(order_id, stub_id)` 幂等，并发同报或重试只计一个班次，同答复重放返回 `reply_replayed=true`，不同答复报 `stub_reply_conflict`。晚到交接记录用 `register-late-handover-record` 排除候选；若与已揭答复的合取约束矛盾，原单置 `needs_review`（待核）并列出原因。证据相合时，后续查档沿开单确定的树兑现承诺班次，已揭存根与碳纸烧毁的同组联照实扣减。唯一锁定后自动（或经 `assign-recovery-task`）在该家的原回执上生成取回任务；其他回执仍可经 `inspect-pickup-receipt` 查到当时签的片号，但 `recovery_task` 为空、名下没有这趟取回任务。

完整的交班与追片流程可在新库重放：

```sh
python3 -m service --db state/handover.sqlite3 demo --scenario fixtures/handover-recovery.json
```

## 边界与退化

- 相同网格坐标不能登记两次。
- 封存批次的计数不能回流到可用清单。
- 批内实测比例与声明不一致时报告比例差值。
- 相邻两边的接口必须相容。
- 单元边缘固定接口会限制旋转。
- 同一实体拼片不能借给两个单元。
- 记录待修数据后，已生成候选会过期。

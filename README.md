# 共享修理台外设交接服务

一个零第三方依赖的本地模拟服务。它把“部件身份—接口见证—电路冻结—夹具/纸样—具名工单—接线杆—作业/重置回执”放在同一条证据链里裁决。

## 先回答：换了部件后，那只手柄还能继续收输入吗？

**不能继续把它的输入当成可信输入直接写正式单；但可以、也应当把有保留价值的读数收进待认领区。**

只有以下条件在**读数到达的那一刻**同时成立，输入才进入具名工单：

1. 当前物理路径接通（原台或备用板，接线杆不冲突）；
2. 接口上有实际安装记录，且逐接口见证报告的序列号与实际部件一致；
3. 保管人封存过该 **部件 × 接口 × 能力** 的对应关系，部件仍属受托；
4. 该映射没有被拆除、换件、电路冻结或真实重置回执失效；
5. 对读样号而言，到达时夹具存在、已锁住，且夹具上的纸样与工单一致；
6. 易逝纸样没有已经离架。

端口名 `J2`、外壳号相同，或事后把可信部件装回去，都不能单独证明中间那段不明输入的来源。历史夹具状态也按到达时的快照裁决：读数到达时已经换成下一份纸样，就不能补记到原工单。

## 快速验证

```bash
./handoff demo
python3 -m unittest discover -s tests -v
```

内置场景使用内存状态，包含 **49 项断言**，覆盖：

- 原读头在夹具锁住时读样号 → WO-V 正式记录；
- 同端口改接未确认来源 → 只进 `quarantine`；
- 独立旋钮电路证据连续 → 仍可正式记账；
- 还原可信读头，但到达时夹具已换成下一份纸样 → 不能记 WO-V；
- 历史上下文匹配 WO-R 后才可认领至 WO-R；
- 备用板必须先断原台、单槽占用、未取回易逝读数记为 lost；
- 重置报告早到则提前冻结，迟一拍则在回执到达时冲正那段误记的正式输入。

## 三块部件、两张纸样

`./handoff seed` 会写入：

| ID | 角色 |
|---|---|
| `BLK-DUO-1` | 受托双功能方块：`J1/C-PAGE` 旋钮翻页，`J2/C-SCAN` 读头抄样号 |
| `BLK-READ-2` | 更换上的读头，未受托/未取得有效封存映射 |
| `BLK-BACKUP-9` | 受托备用板，同时只能接一件 |
| `P-VOLATILE` | 离架后无法补读的纸样，在 `F1`，对应 `WO-V` |
| `P-RELOAD` | 可再装纸样，对应 `WO-R` |

状态默认写到当前目录 `.handoff-state.json`；可用全局 `--state PATH` 或环境变量 `HANDOFF_STATE` 覆盖。

## 题目要求的命令序列

```bash
STATE=/tmp/bench.json
./handoff --state "$STATE" seed

# 1. 原读头、夹具仍锁住：正式单记一笔
./handoff --state "$STATE" call --op input \
  --at T1 --interface J2 --capability read_sample \
  --value SPEC-V-001 --order WO-V --fixture F1
# => "decision": "formal", "order_id": "WO-V"

# 2. 同端口换为未确认来源
./handoff --state "$STATE" call --op remove --interface J2 --reason reader_replaced
./handoff --state "$STATE" call --op install \
  --interface J2 --component BLK-READ-2 --circuit C-SCAN
./handoff --state "$STATE" call --op witness \
  --interface J2 --capability read_sample
./handoff --state "$STATE" call --op freeze \
  --circuit C-SCAN --reason identity_unconfirmed

./handoff --state "$STATE" call --op input \
  --at T2 --interface J2 --capability read_sample \
  --value SPEC-V-002 --order WO-V --fixture F1
# => "decision": "quarantined", "order_id": null

# 独立电路上的旋钮不受读头段冻结影响
./handoff --state "$STATE" call --op input \
  --at T3 --interface J1 --capability turn_page \
  --value page=2 --order WO-V --fixture F1
# => "decision": "formal"

# 3. 还原可信部件并重新见证
./handoff --state "$STATE" call --op remove --interface J2
./handoff --state "$STATE" call --op install \
  --interface J2 --component BLK-DUO-1 --circuit C-SCAN
./handoff --state "$STATE" call --op witness \
  --interface J2 --capability read_sample

# 读数到达前，F1 已换成下一份纸样
./handoff --state "$STATE" call --op pattern_unload --fixture F1
./handoff --state "$STATE" call --op fixture_load \
  --fixture F1 --pattern P-RELOAD --locked

./handoff --state "$STATE" call --op input \
  --at T4 --interface J2 --capability read_sample \
  --value SPEC-R-NEXT --order WO-V --fixture F1
# => "decision": "quarantined"，原因 arrival_pattern_differs_from_named_order

# 不能认领回原单；历史夹具与 WO-R 匹配时可认领至 WO-R
./handoff --state "$STATE" call --op claim --quarantine Q-2 --order WO-V
./handoff --state "$STATE" call --op claim --quarantine Q-2 --order WO-R

./handoff --state "$STATE" order WO-V
./handoff --state "$STATE" quarantine
```

也可以直接传完整 JSON：

```bash
./handoff call '{"op":"advise"}'
echo '{"op":"show"}' | ./handoff call --stdin
```

## 本地 HTTP 接口

```bash
./handoff serve --host 127.0.0.1 --port 8765
# 或 ./start.sh                 # 默认 0.0.0.0:8000，可用 PORT 覆盖
# 或 python3 server.py --port 8765
```

```bash
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/api/state
curl -s -X POST http://127.0.0.1:8765/api/dispatch \
  -H 'Content-Type: application/json' \
  -d '{"op":"input","interface":"J2","capability":"read_sample","value":"X","order":"WO-V","fixture":"F1"}'
```

兼容路径：`POST /v1/command`、`POST /command`。

## 物理交接与回执语义

### 分段冻结

- `freeze --circuit C-SCAN` 只冻结读头所在段；
- `C-PAGE/J1` 的封存、安装和见证连续，因此旋钮翻页仍可正式入账；
- 受影响通道重新 `witness` 成功后可恢复，或显式 `unfreeze --force`（会留下审计记录）。

### 备用板和接线杆

```bash
./handoff call --op buffer_read --interface J2 --value VOLATILE-X \
  --order WO-V --fixture F1
./handoff call --op advise

# 有未取回易逝读数时，第一次切换会被拒绝并列出 buffer id
./handoff call --op bus_switch_backup --board BLK-BACKUP-9

# 明确承担/记录损失后执行：先断原台，丢失未取回读数，再接备用板
./handoff call --op bus_switch_backup \
  --board BLK-BACKUP-9 --accept-loss
```

- 原台仍接通时，`bus_connect_backup` 返回 `lever_conflict`；
- 备用板同时只能 `backup_attach` 一个部件，第二个返回 `backup_slot_occupied`；
- 已被服务接收（formal 或 quarantine）的读数视为已取回，切杆不会丢；
- 只有仍在原台设备缓冲、且纸样不可再读的读数会在断原台时记入 `losses`。

建议时机由 `advise` 给出：若锁住的易逝纸样尚未安全读出，或有未取回缓冲，先留在原台；读数进入正式单或待认领区后，再切备用板。

### 重置报告早到/迟拍

```bash
./handoff call --op receipt_record \
  --id RST-1 --kind reset --scope backplane \
  --effective-seq 17
```

- 报告先到：旧 witness 立即失效，之后的输入进入 quarantine，重新逐接口见证后恢复；
- 报告迟来一拍且 `effective_seq` 指向之前的重置点：回执处理时会把那段依赖旧映射的 formal entry 标记为 `reversed`，复制进 quarantine，并在工单中留下冲正引用；
- 重置点之前的正式记录保持有效；重置后已经重新见证的通道不会被冲正。

这保证最终状态仍满足底线：**归属不明的读数不能作为有效正式记录留在具名工单上。**

## 待认领区保留策略

- `read_sample`、`turn_page` 等离散作业事件默认 `retained`，因为它们可能支持后续认领，重新采集或重建上下文成本高；
- 无法识别的高频/噪声事件标记为 `discardable`，可在审查后清理；
- 认领不是“按当前信任洗白旧数据”：系统使用事件中保存的**到达时来源证据和夹具快照**裁决；
- 来源段缺失时，必须另有保管人 `attestation_add` 对该历史事件作证；仅有“现在装回了可信部件”不够。

## 主要操作

`component_register`、`seal_add`、`install`、`remove`、`witness`、`freeze`、`unfreeze`、`pattern_register`、`fixture_load`、`fixture_lock`、`pattern_unload`、`order_create`、`input`、`buffer_read`、`collect`、`bus_disconnect_original`、`bus_connect_backup`、`bus_switch_backup`、`backup_attach`、`backup_detach`、`handoff_create`、`receipt_record`、`attestation_add`、`claim`、`return_channel`、`advise`、`show`、`reset`。

所有状态变化都追加到 `audit`，完整状态可经 `show` 或 `GET /api/state` 导出。

## 模拟展页架：见证有效不等于随时能转

展页架域复用上面的整条证据链，并补上物理层裁决。核心区分是两步，不能合并：

1. **`itinerary_issue`（设备席签安全行程/移动凭）** 只看设备侧：接线杆实际接通、旋钮所在接口已安装且见证有效、封存映射仍在、读头没有占作工况（`reader_engage`）、页架未锁（`rack_lock`）、刻板移动策略允许（`component_move_policy`）。
2. **`rack_advance`（实际推动）** 先重新核对凭上的设备证据（中途冻结/换件/改策略则凭作废，记 `ticket_evidence_stale` 待办），再看**连杆此刻的真实占用**。持有有效见证、甚至持有有效行程，都不能越过占用检查。

> 两个受托电路可以连着同一副连杆。页架 `RACK-A` 经 `LK-MAIN` 与旋钮/读头域共用这副连杆；只有合成刻板、连杆位置和设备回执参与裁决。

### 谁会让连杆转不动（推动时留确切待办，不静默丢弃）

| 占用方 | 命令来源 | `rack_advance` 结果 |
|---|---|---|
| 读样员依预约实占 | `reservation_occupy` | `blocked / linkage_occupied_by_reservation`，待办含预约号、读者、当前页 |
| 参观停页承诺 | `tour_commit` | `blocked / linkage_held_for_tour_stop`，`tour_complete` 前页架不动 |
| 展览整段独占 | `exhibition_block` | 只有带同一 `--exhibition` 身份的凭可推；其他人得 `linkage_held_by_exhibition_other_owner` |
| 已到末页 | — | `blocked / rack_at_last_page` |
| 签凭后证据变化 | `freeze`/换件/改策略 | `blocked / ticket_evidence_stale`，须重新签行程 |

行程凭是**一次性**的：成功推动后状态变为 `consumed`，再推报 `ticket_not_issued`。被挡住时凭保持 `issued`，占用解除后可原样再推。

### 值班窗口与交手语义

- `reader_attendance` 登记实到；建预约（`reservation_create`）要求读者本人当班。
- `linkage_handoff` 在安全停点把连杆交给读样员，**记录交手时的真实页号**；展览段同时置 `paused`。交手期间任何运动续起都被挡。
- 交手后的连杆只能由 `linkage_return`（本人真归还）释放；通用的 `reservation_release` 会报 `reader_must_return_in_person`。归还后展览自动恢复运动资格。
- `linkage_return --late` 或事后 `late_return_note` 登记迟到归还联（设备回执），预约打上 `late` 标记。
- `reservation_lookup` 从预约号查真实页位置、交手记录、欠办待办和迟到联；老工单（`WO-V`/`WO-R` 等）始终继续可查。
- 展览独占期间到达的急读纸样单（`urgent_read_request`）只登记 `urgent_read_waiting` 等待，不夺连杆；`exhibition_release` 后再请求即 `accepted`。
- 离架前必读的易逝纸样仍受原机制保护：`advise` 建议留在原台，未取回缓冲时切备用板要求 `--accept-loss`。

### 题目验收序列

```bash
./handoff demo                       # 49 项断言，含展页架场景
bash examples/acceptance_rack.sh     # 逐步 CLI 演示，打印每个裁决
```

关键步骤（状态文件隔离在 `/tmp`）：

```bash
STATE=/tmp/rack.json
./handoff --state "$STATE" seed

# 无人占连杆：见证过的旋钮确实转到下一页
T=$(./handoff --state "$STATE" --compact call --op itinerary_issue --rack RACK-A \
    | python3 -c 'import json,sys;print(json.load(sys.stdin)["ticket_id"])')
./handoff --state "$STATE" call --op rack_advance --ticket "$T"
# => "decision": "advanced", "from_page": 1, "page": 2

# 改装为锁在原位方安全的刻板：移动凭签不出来
./handoff --state "$STATE" call --op component_move_policy \
  --component BLK-DUO-1 --policy stationary_only
./handoff --state "$STATE" call --op itinerary_issue --rack RACK-A
# => "decision": "itinerary_refused"，stationary_only 原因，无 TKT 产生

# 换回原刻板；一名读样员依预约实占连杆，同一幅安全行程也推不动
./handoff --state "$STATE" call --op component_move_policy \
  --component BLK-DUO-1 --policy movable
T=$(./handoff --state "$STATE" --compact call --op itinerary_issue --rack RACK-A \
    | python3 -c 'import json,sys;print(json.load(sys.stdin)["ticket_id"])')
./handoff --state "$STATE" call --op reservation_occupy --reservation RSV-1
./handoff --state "$STATE" call --op rack_advance --ticket "$T"
# => "decision": "blocked", "kind": "linkage_occupied_by_reservation"，并留 TODO

# 归还后续起；从预约号查真实页与欠办；老工单仍在
./handoff --state "$STATE" call --op reservation_release --reservation RSV-1
./handoff --state "$STATE" call --op reservation_lookup --reservation RSV-1
./handoff --state "$STATE" order WO-V
```

### 展页架域操作一览

`linkage_register`、`rack_register`、`rack_lock`、`component_move_policy`、`reader_attendance`、`reader_engage`、`reader_release`、`reservation_create`、`reservation_occupy`、`reservation_release`、`reservation_lookup`、`tour_commit`、`tour_complete`、`itinerary_issue`、`rack_advance`、`exhibition_block`、`exhibition_release`、`urgent_read_request`、`linkage_handoff`、`linkage_return`、`late_return_note`。

这些键在旧状态文件上按需惰性补齐，老状态可直接继续使用。

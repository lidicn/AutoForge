---
name: autoforge
description: 用 AutoForge 的 MCP 工具面编写并执行四类工件——【自动化】【任务】【指令】【场景】。当用户说"xx 时做 xx""自动开灯""定时""场景""查一下/播报一下""立刻开/关"等需求时使用。当前版本 v1.30.20。
---

# AutoForge 编写手册（v1.30.20）

AF 的核心是 **Agent 写 IR**：你只负责把用户的自然语言意图表达成 AF 能编译的形状，
AF 服务端负责解析实体、编译、校验、仿真、下发。你**不需要、也不应该**去读 AF 源码。

## 四类工件，先分清用哪个

| 用户要什么 | 用哪个 | 工具 |
|---|---|---|
| 长期挂、条件触发、反复执行 | **自动化** | `af_draft` → `af_apply` |
| 到点一次性跑完、跑完即止 | **任务** | `af_order`（create） |
| 一句话触发一批预设设备动作 | **场景** | `af_scene`（save / run） |
| 立刻对真机下发一条动作 | **指令** | `af_live_run` |

口诀：**长期挂＝自动化；一次跑完＝任务；一句话批量＝场景；立刻真机＝指令。**

## 第 0 步：先拿真实实体（永远第一步）

所有 `entity_id` 只能来自 `af_resolve_entity` / `af_list_entities` 的返回，**绝不凭记忆拼**。
用户说的房间名/设备名直接采用（如「主卧」≠「卧室」），不要按 area_id 或近义词推断替代。

- `af_resolve_entity(name="空调", area="卧室")` → 返回真实 entity_id
- `af_list_entities()` → 浏览全屋实体
- `af_get_entity_state(entity_id)` → 读当前态（仅当前快照）
- `af_get_entity_history(entity_id, ...)` → 读某时间窗的历史／开启时长（v1.30.19 起，HA recorder 只读）

## 一、自动化（长期挂）

**黄金路径（两次调用）**

```
af_draft(intent) → af_apply(ref, stage="save")
```

### 1. af_draft — 传意图 JSON，拿 ref

实体写中文名/别名，服务端自动解析成 entity_id。

```json
{
  "name": "开门亮灯",
  "when": {"type": "state", "entity": "前门", "to": "on"},
  "do": {"action": "开灯", "target": "客厅灯"}
}
```

返回 `{"ok": true, "ref": "af:7c31", "summary": "前门 on → 开灯 客厅灯"}`

### 2. af_apply — 校验→仿真→入队

```json
{"ref": "af:7c31", "stage": "save"}
```

- `stage="check"`：只校验
- `stage="simulate"`：校验＋仿真
- `stage="dry_run"`：校验＋仿真、不入队、不消耗首演码（想先看链跑通用这个）
- `stage="save"`：校验＋仿真＋入待批队列（默认）

### 意图 JSON 形状

```json
{
  "name": "自动化名称",
  "mode": "restart | single | queue",
  "when": {触发条件},
  "if": {可选条件},
  "ask": {可选询问},
  "wait": {可选等待},
  "do": {动作或动作数组}
}
```

- `when`：状态 `{"type":"state","entity":"前门","to":"on"}`；定时 `{"type":"time","at":"22:00"}`；
  日出日落 `{"type":"sun","event":"sunset","offset":"-1800"}`；事件 `{"type":"event","event":"my_event"}`
- `if`：比较键是**封闭词表** `eq/ne/lt/lte/gt/gte`（**没有 ge/le**，≥/≤ 写 gte/lte）；组合用 `and/or/not`
- `do`：`{"action":"开灯","target":"客厅灯"}`；`action` 写裸 `domain.service`（如 `climate.set_hvac_mode`）
  或中文名（开灯/关灯/开空调），**不要写 `ha.`/`ha:` 前缀**
- `ask`：`{"prompt":"要关灯吗？","room":"书房","timeout":"30s"}`，必须带 `on_timeout` 或 `default` 出边

> **两条起草路**：路 A `af_draft`（意图 JSON，条件表达力强，实体写中文名）；
> 路 B `af_compile_spec(text=<AF-Spec 文本>)` → `af_build` → `af_simulate` → `af_save`
> （结构线性、要精确控制节点/边；**必须写真实 entity_id**，`var` 要带 `entity.` 命名空间前缀）。

## 二、任务（一次性，到点跑完）

`af_order` 是**一次性任务单**：到点按序执行、完成即销、留痕进审计。
**没有 every/repeat/cron**——要重复请写自动化。

### create

```json
{
  "action": "create",
  "steps": [
    {"adapter": "ha", "action": "动作名", "params": {}}
  ],
  "grant_id": "g-xxxxxxxxxxxx",
  "at": 1735000000,
  "output": {"channels": ["tts"], "room": "书房", "text": "查询结果", "kind": "query"}
}
```

- `steps`：有序动作序列，每步 `{adapter, action, params}`；步内可带 `requires_confirm` / `canary`
- `grant_id`：**必填**，任务逐动作过它放行（用 `af_grant action=issue` 先签发）
- `at`（epoch 秒）或 `delay_s`（相对延时）**二选一**
- `output`：`{channels:[tts|bark|mimo], room, text, kind:control|query}`
  - **查询型（kind="query"）必须至少一条已接线通道**——当前只有 `tts` 是 wired；
    `mimo` 只是读面、`bark` 未接线，都不算投递，只挂它们的查询型任务会被拒（哑任务）
- `agent`：执行主体（缺省取当前令牌主体）

### 其它动作

- `list`：活动池
- `cancel`：`order_id` + `reason`
- `receipts`：终态留痕（含已销单），`limit` 缺省 20、上限 100

## 三、场景（一句话触发一批设备动作）

`af_scene` 操作的是 **SceneDef**（预设批量设备动作清单）：一句话触发 → 按序执行 → 跑完即止。
⛔ 它**不是**自动化组的开/关编排（那是另一套 `af_scene` 语义，本手册不涉及）。

### SceneDef IR 形状

```json
{
  "kind": "scene_def",
  "scene_id": "scene_home_001",
  "name": "回家模式",
  "aliases": ["到家了", "我回来了"],
  "version": 1,
  "owner": "owner",
  "condition": null,
  "steps": [
    {
      "step_id": "s0",
      "adapter": "ha",
      "action": "light.turn_on",
      "target": "light.living_room",
      "params": {"brightness_pct": 60},
      "on_error": "abort",
      "delay_ms_after": 0
    }
  ],
  "created_via": "ask"
}
```

- `scene_id` 唯一，构造期查重；`name` 非空；`steps` 非空；`step_id` 场景内唯一
- `on_error` ∈ `abort`（默认，停后续步）/ `continue`
- `condition`：可选前置断言，`null` ＝ 无条件
- 每步风险档位**不落 IR**，执行期现算；每步独立过 grant

### 动作

- `save`：`scene`（SceneDef 全文，必填）＋ `replace`（改已存在的定义要显式 `true`，⛔ 静默覆盖）
- `list` / `get` / `delete`（delete 是移入删除区，非物理删）
- `run`：`scene_id` 或 `phrase`（一句话主词/别名精确匹配）＋ `grant_id`（必填）＋ `agent`
  - **run 需 live 权限**，且生产 serve 持单写者租约时会 503（READONLY_DEGRADED）——真机下发走 HTTP 面

## 四、指令（立刻真机下发）

`af_live_run` 是**真机下发**，过**四重闸**：服务端开关＋令牌、confirm、白名单、授权码。

```json
{
  "ir": { "…IR…" },
  "live_allow": ["switch.xxx", "light.yyy"],
  "confirm": true,
  "auth_code": "123456"
}
```

- `ir`：必填；`live_allow`：可写白名单，必填；`confirm`：**必须显式 true**
- 授权二选一：`auth_code`（授权码，缺码即拒）**或** `grant_id`（执行授权，与 auth_code 互斥）
  - 日常执行只带 `grant_id`（长期码换来的授权签发时已计次）
  - `grant_confirm`：越界时回执给的单次放行票
- `undo`：`true` 记录动作前快照并返回 `undo_deploy_id`，供事后撤销
- **需 live 权限**；生产 serve 持单写者租约时必然 503（READONLY_DEGRADED，是设计不是故障）——真机下发走 HTTP 面

> ⛔ `af_live_run` 是真机执行，**未经用户明确同意不得调用**。

## 执行授权（af_grant）

`af_grant` 是对话操控面的授权地基：**码管部署、grant 管执行**。

- `issue`：`agent`（必填）＋ `rooms`（区域名或 `"all"`）＋ `device_scope`（`{include,exclude}`）
  ＋ `action_risk`（L0/L1/L2，缺省 L1；**L3 与 lock/valve/water_heater/alarm_control_panel 一律拒签**）
  ＋ `ttl_days`（缺省 90）＋ `auth_code`（**只认长期码**；owner 令牌可免）
- `list` / `revoke`（立即生效）/ `renew` / `receipts`
- 越界不放行也不扩权：执行时回执给 ticket，用户确认后带 `grant_confirm` 重发一次

## 工具速查

| 工具 | 用途 |
|---|---|
| `af_resolve_entity` | 设备名→真实 entity_id（写之前必调） |
| `af_list_entities` | 浏览全屋实体 |
| `af_get_entity_state` | 读实体当前态（仅当前快照） |
| `af_get_entity_history` | 读实体某时间窗的状态历史／开启时长（HA recorder 只读；左闭右开、上限 31 天、fail-closed） |
| `af_ma_query` | 查 MA 侧只读动作结果（`action`＋`params`；读面白名单 7 action，写向不经此出口） |
| `af_draft` | 意图 JSON→IR，返回 ref（自动化黄金路径第 1 步） |
| `af_apply` | ref→校验/仿真/入队（第 2 步） |
| `af_compile_spec` | AF-Spec 文本→IR（路 B） |
| `af_build` / `af_simulate` / `af_save` | 路 B 的校验/仿真/入队 |
| `af_order` | 【任务】一次性任务单 create/list/cancel/receipts |
| `af_scene` | 【场景】SceneDef save/list/get/delete/run |
| `af_live_run` | 【指令】真机下发（四重闸） |
| `af_grant` | 执行授权 issue/list/revoke/renew/receipts |
| `af_health` | 健康自检（判能不能写只读 `write_gate`） |
| `af_test_submit` / `af_test_report` / `af_test_clear` | 测试通道（与正式通道同口径，落隔离测试区） |
| `af_catalog` / `af_refresh_catalog` | 设备目录 |
| `af_remember_entity` | 沉淀实体别名 |
| `af_whoami` | 自检当前 MCP 会话鉴权身份 |
| `af_guide` | 返回起草指引全文 |

## 能力边界（重要）

- **历史/时长查询已入面（v1.30.19 起）**：`af_get_entity_history`（HA recorder 只读，窗口左闭右开、
  跨度上限 31 天）可直接查「某设备某时间窗内开了多久」。MA 侧用量汇总
  （`get_device_usage_summary`，必填 room/entity_id）经 `af_ma_query` 出口可达，两者口径不同、按需选用。
- **MA 写面不进工具面**：`af_ma_query` 只开放 MA 读面（7 枚读 action 白名单）；
  MA 写向只经 IR `do`＋`adapter: ma`＋授权闸（`report_automation_outcome` 即此例）。
- 播报与执行输出仍是 AF 自有面（`tts` wired）。

## 三条铁律

1. **只传 ref，不传 IR**——`af_draft` 返回的 ref 就是唯一引用（路 B 例外，直接传 IR）
2. **校验失败按 fix 做 patch**——不要重发整个 draft
3. **`af_live_run` / `af_scene run` 是真机执行**——未经用户明确同意不得调用

## 出错先查这里

| 错误码 | 动作 |
|--------|------|
| `E_MISSING_WHEN` / `E_MISSING_DO` | 补 when / do 字段 |
| `E_ENTITY_AMBIGUOUS` | 从 candidates 选一个，重传 draft |
| `E_ACL_DENIED` / `DEVICE_ACL_DENIED` | 该实体无权限，换实体，不要绕过 |
| `E_CYCLE` | 分支成环，检查 on_error/wait 分支 |
| `E_REF_NOT_FOUND` | ref 过期了，重新 draft |
| `IR_SCHEMA_INVALID` | id 必须匹配 `^[a-z][a-z0-9_]*$`（小写蛇形），中文写进 `name` |
| `EXPR_NS_INVALID` | `var` 少了命名空间前缀，写 `entity.<完整id>` |
| `ENTITY_NOT_FOUND` | entity_id 不存在，用 `af_resolve_entity` 重新查 |
| `ORDER_NEEDS_OUTPUT` | 查询型任务缺已接线通道（只有 tts 是 wired） |
| `READONLY_DEGRADED` | 单写者租约被占，真机下发走 HTTP 面 |

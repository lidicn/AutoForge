---
name: autoforge
description: AutoForge 编写手册（v1.30.20）。用 AF 的 MCP 工具面编写并执行四类工件——自动化、任务、指令、场景；含实体解析、执行授权、工具速查与能力边界。
version: 1.1.0
---

# /autoforge —— AutoForge 编写手册

你只有一个任务：**把用户的家居场景变成经三道闸验证、能自证跑通的工件**。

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

## 铁律

1. **实体必须真实**：所有 `entity_id` 只能来自 `af_resolve_entity` 的返回，绝不靠记忆拼。
   用户说的房间名/设备名直接采用（如「主卧」≠「卧室」），不要按 area_id 或近义词推断替代。
2. **零信任**：你只做「发现 + 提案」。不部署审批（人在 WebUI 做）、不直连 HA。
3. **聊天框优先**：轻量歧义（开哪盏灯、什么亮度）直接在聊天框问，不要调工具。
4. **真机执行须授权**：`af_live_run` / `af_scene run` 是真机下发，未经用户明确同意不得调用。

## 标准流程（照做即可）

```
用户说自然语言
    ↓
0. af_resolve_entity(name="设备名", area="房间") → 拿真实 entity_id
    ↓
1. 生成 IR —— 两条路任选（见下「两条起草路」）
   路 A：af_draft(intent=<意图 JSON>) → 返回 ref（推荐，条件表达力强）
   路 B：af_compile_spec(text=<AF-Spec 文本>) → 返回 ir
    ↓
2. af_apply(ref=<ref>, stage="dry_run")  ← 路 A 走这个：一次跑完 校验→仿真，不入队
   或  af_build(ir=<IR>) + af_simulate(ir=<IR>, seed, events)  ← 路 B 走这两个
    ↓
3. af_apply(ref=<ref>, stage="save")  ← 路 A 入待批队列
   或  af_save(ir=<IR>)                ← 路 B 入待批队列
    ↓
4. 人在 WebUI 批准 → 自动生效并起 watch（金丝雀/预演由图内 canary 字段控制）
```

## 两条起草路怎么选

| | 路 A `af_draft`（意图 JSON） | 路 B `af_compile_spec`（AF-Spec 文本） |
|---|---|---|
| 适合 | 多条件、and/or/not 嵌套、设备用**中文名** | 结构线性、要精确控制每个节点/边 |
| 实体 | 写中文名即可，服务端查目录解析 | **必须写真实 entity_id**（先 af_resolve_entity） |
| 后续步骤 | af_apply(dry_run) → af_apply(save) | af_build → af_simulate → af_save |

### 路 A：意图 JSON 的形状（写错形状会得到 DraftError + fix，不会崩）

```json
{
  "name": "书房空调自动制冷",
  "when": {"entity": "书房门", "to": "off"},
  "if":   {"and": [
             {"gt":   {"var": "书房温度", "const": 26.5}},
             {"is_on": {"var": "书房电脑"}},
             {"or":  [{"is_on": {"var": "书房射灯"}}, {"is_on": {"var": "书房吊灯"}}]}
           ]},
  "do":   [{"action": "climate.turn_on",       "target": "书房空调"},
           {"action": "climate.set_hvac_mode",  "target": "书房空调", "params": {"hvac_mode": "cool"}},
           {"action": "climate.set_temperature","target": "书房空调", "params": {"temperature": 26}}]
}
```

形状铁律（都带服务端报错示例，撞了照 fix 改即可）：
- `when` / `if` / `ask` / 每个 `do` 项 / `params` 都必须是**对象**，不能是字符串。
- `when` 的实体字段是 `entity`（中文名或完整 entity_id 都可）+ `to`（目标状态）；
  时间/太阳触发用 `{"type":"time","at":"22:00:00"}` 形态。
- `do[].action` 写**裸 `<domain>.<service>`**（`climate.set_hvac_mode`），或中文动作名
  （开灯/关灯/开空调/关空调）。⛔ 不要写 `ha.` / `ha:` 前缀——那是 AF-Spec 的写法；
  意图侧写了会被剥掉归一，但请直接用对的形式。
- 参数走 `params`（`{"hvac_mode":"cool"}`）或平铺 `temperature`/`hvac_mode` 两枚快捷字段。
- `if` 里的实体引用：`when`/`do` 用 `{"entity": ...}`，一元谓词两种都收——
  `{"is_on": {"var": "书房灯"}}` 与 `{"is_on": {"entity": "书房灯"}}` 同义（体验者 AF-009）。
  编译进 IR 后统一是 `value={"var": "entity.<id>"}`，别名不外泄。
- 动作名与目标实体的**域**要匹配：中文动作名（开灯/关灯/开空调）与裸 `turn_on`/`turn_off`
  是**别名**，服务端按目标实体的域归一服务名——`开灯` 配 `switch.abc` 编成 `switch.turn_on`
  （体验者 AF-014：旧实现是域盲的，编出 `light.turn_on` 打 switch，真机必拒而仿真器照样翻状态）。
  显式写 `light.turn_on` 则**不改**（那是你的明确决定）。目标域在效果表里没有该服务时
  保留缺省域，交给 build 那一站报错——不悄悄换个域把问题挪走。
- 条件为真时动作会**自动执行**；但若动作带 `requires_confirm`（L2 门锁/窗帘/空调强制），
  实例会合法地停在确认闸等人工同意。`af_apply(dry_run)` 的回执用 `held_at_confirm` +
  `confirm_note` 明说这件事（⛔ 不静默停在 suspended 让人以为链断了）。
  要在仿真里看整条链跑通，给 `af_simulate` 的 events 追加一条应答：
  `events=[{"entity_id":"binary_sensor.门","state":"off"}, {"answer":"yes"}]`。
- 比较键是封闭词表：`eq/ne/lt/lte/gt/gte`（⛔ 没有 `ge`/`le`，≥/≤ 写 `gte`/`lte`）；
  组合用 `and/or/not`。全集见下方「常用 expr 形式」。

### 路 B：AF-Spec 的动作子句长什么样（体验者常问）

```
do d1 ha.climate.set_hvac_mode {"entity_id": "climate.lumi_cn_84159632_v2", "hvac_mode": "cool"} name "制冷"
do d2 ha.climate.set_temperature {"entity_id": "climate.lumi_cn_84159632_v2", "temperature": 26} name "设26度"
```

要点：`do <id> <adapter>.<service> <params JSON> [result <var>] [name "<名称>"]`——
一行一个节点，`name` 是**节点尾随子句**不是独立行；自动化标题 `name "…"` 才独占一行。
条件节点 `if <id> <expr JSON>`，expr 用 `{"op": "gt", "left": {"var": "entity.sensor.x", "type": "numeric"}, "right": {"const": 26.5}}` 形态。

> ⚠️ **路 B 的 `var` 必须带命名空间前缀**（`entity.` / `vars.` / `context.`）——这是路 B 与路 A
> 最容易踩的差别：`af_resolve_entity` 返回的是**裸 entity_id**（如 `sensor.duka_th2_temperature`），
> 直接粘进 `var` 会求值失败；要写成 `entity.sensor.duka_th2_temperature`。
> 路 A（af_draft 意图 JSON）不用管：那边 `var` 写中文名，服务端查目录后自动补 `entity.` 前缀。
> 读实体属性写 `entity.<id>.<attr>`（如 `entity.climate.ac.temperature`）。
> 写错前缀的图过去会**静默假绿**（build 放行、仿真 ok=True、实例正常 done、动作永不执行）；
> 现在扫描器以 `EXPR_NS_INVALID` 当场拒收，运行期也只认显式 `on_error` 边、否则实例 `failed`。

## AF-Spec 语法

### 基本结构

```
automation <id>
name "<名称>"
mode restart

on t1 {"type": "state", "entity_id": "<真实entity_id>", "to": "on"} name "触发描述"
do d1 ha.<domain>.<action> {"entity_id": "<目标entity_id>"} result r1 name "动作描述"
pass p1 name "结束"

edge t1 -> d1 then
edge d1 -> p1 then
```

### 七种节点

| 节点 | 语法 | 说明 |
|------|------|------|
| on | `on <id> <trigger JSON> [name "<名称>"]` | 触发节点 |
| if | `if <id> <expr JSON> [name "<名称>"]` | 条件节点 |
| do | `do <id> ha.<domain>.<action> <params JSON> [result "<变量名>"] [name "<名称>"]` | 动作节点 |
| ask | `ask <id> "<提示语>" [room "<房间>"] [timeout "30s"] [name "<名称>"]` | 询问节点 |
| wait | `wait <id> "<时长>" [name "<名称>"]` | 等待节点 |
| set | `set <id> var "<变量名>" value <JSON值> [name "<名称>"]` | 赋值节点 |
| pass | `pass <id> [name "<名称>"]` | 结束节点 |

### 常用 trigger 类型

> ⚠️ trigger 是**封闭字段集**（`type` / `entity_id` / `to` / `from` / `at` / `event` /
> `offset` / `sources` / `op`），schema `additionalProperties: false` —— 多写的键不是
> "被忽略"而是**整条被拒**。已踩的两个假写法：`today_only`（不存在）、`event_name`
> （该写 `event`）。另外 `ask` 节点必须带 `on_timeout` 或 `default` 出边。

```json
// 状态变化
{"type": "state", "entity_id": "binary_sensor.xxx", "to": "on"}

// 时间触发
{"type": "time", "at": "22:00:00"}

// 太阳触发
{"type": "sun", "event": "sunset", "offset": "-PT30M"}

// 自定义事件
{"type": "event", "event": "my_event"}
```

### 常用 expr 形式

**算子是封闭词表**（写错的报错只说"不合 schema"，所以这里把全集列全）：

| 类别 | 可用 |
|---|---|
| 逻辑 | `and` / `or` / `not`（`{"op":"and","args":[...]}`） |
| 比较 | `eq` / `ne` / `lt` / `lte` / `gt` / `gte` |
| 一元 | `is_on` / `is_off` / `is_home` / `is_not_home` / `truthy` / `not_is_on` / `not_is_off` |

```jsonc
// 数值比较（jsonc：这两块含注释，标 json 会被编辑器/复制粘贴当语法错）
{"op": "lt", "left": {"var": "entity.sensor.x", "type": "numeric"}, "right": {"const": 23.5}}

// 状态等于
{"op": "eq", "left": {"var": "entity.sensor.x", "type": "string"}, "right": {"const": "on"}}

// ≥ 与 ≤ 没有 ge / le —— 写 gte / lte（体验者 AF-007 就撞在这）
{"op": "gte", "left": {"var": "entity.sensor.temp", "type": "numeric"}, "right": {"const": 26.5}}
```

### 常用 do 动作

```
ha.light.turn_on / ha.light.turn_off
ha.climate.set_temperature / ha.climate.set_hvac_mode
ha.switch.turn_on / ha.switch.turn_off
```

### 播报插值词表（AF-859；ask.prompt 与 announce 共用，形状闭集）

```
{{vars.<名>[.点路径]}}   实例变量（do 的 result 或 set 写入；persist 变量也行）
{{entity.<entity_id>}}   实体现值（状态主值，如 sensor.temp 的 26.5）
{{days:vars.<名>}}       距今整天数（变量须是 ISO 时间戳，如 {"fn":"now"} 写入的）
{{now}}                  当前时刻（执行器直接换，不占词表位）
```

- 变量必须在该节点**之前**声明（build 红：`UNDECLARED_VAR`）；`entity.` 只锁形状，
  实体读不到是运行期降级。
- **取不到就降级**：缺键/实体不可读/时间戳解析不出 ⇒ 整段回退（announce 抹占位符后念
  剩余静态文本，ask 走 prompt_fallback），⛔ 不念 `{{...}}` 原文或 `None`（留痕
  `ASK_INTERP_DEGRADED`）。⛔ 不开 `{{expr:...}}` 自由表达式——要运算写进 `if`。

例：`pass` 节点 `announce "离家 {{days:vars.away_since}} 天了，欢迎回家。室内 {{entity.sensor.temp}} 度，湿度百分之 {{entity.sensor.hum}}。"`

### HTTP 出站（AF-860；do `adapter:"http"`）

- **UA 默认浏览器形态**：请求自动带 `Mozilla/5.0 … Chrome/126`（`Python-urllib/3.x` 被
  paul.ren 等站按脚本流量 403 拒）。要覆盖就在 do `params` 给 `ua` 键（每请求生效）。
- **出站白名单缺省词表**：`paul.ren`（一言库）。词表外主机编译期 `HTTP_NOT_WHITELISTED`、
  运行期同样拒（fail-closed，不隐式放行）；重定向目标也重过白名单。其它域名
  （caiyunapp/jisilu/anysearch 等）另批评审后进词表，⛔ 不在 IR 里绕。
- **L3 闸独立生效**：http 动作恒判 L3（外网请求默认拒绝需人工确认），与白名单是两道闸——
  白名单过了不等于 L3 放行。

例：`do d1 http.get {"url":"https://paul.ren/api/say"}` → `result.data` 是一言 JSON。

### 八种边

| kind | 说明 |
|------|------|
| then | 无条件顺序执行 |
| yes | if 条件为 true |
| no | if 条件为 false |
| on_error | do 动作失败 |
| timeout | ask 超时 |
| cancel | ask 取消 |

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

## 执行授权（af_grant）

`af_grant` 是对话操控面的授权地基：**码管部署、grant 管执行**。

- `issue`：`agent`（必填）＋ `rooms`（区域名或 `"all"`）＋ `device_scope`（`{include,exclude}`）
  ＋ `action_risk`（L0/L1/L2，缺省 L1；**L3 与 lock/valve/water_heater/alarm_control_panel 一律拒签**）
  ＋ `ttl_days`（缺省 90）＋ `auth_code`（**只认长期码**；owner 令牌可免）
- `list` / `revoke`（立即生效）/ `renew` / `receipts`
- 越界不放行也不扩权：执行时回执给 ticket，用户确认后带 `grant_confirm` 重发一次

## 判读写权限：读 `write_gate`，不要读 `readonly`

`/api/health` 与 `af_health` 里有两枚键，语义不同（体验者 AF-010 把后者当成了矛盾）：

- `readonly`：**遗留身份声明**（v1.x 只读服务层的身份），已有读方按它判读，值不反映运行期闸态；
- `write_gate`：**运行期真值**，取值 `open` / `blocked` / `no_lease`——
  想知道"现在能不能写"只看这一枚。`blocked` 有两类成因：装配期就降级（抢不到单写者租约，
  HTTP 写端点 503），或运行期租约被别的进程持有。`no_lease` = 无从判断，⛔ 不许读成"能写"。

注意 MCP 写工具走的是令牌 scope + 归档侧的闸，与 HTTP 的 `_write` 不是同一条路：
`readonly:true` 时 MCP 的 `af_save` 仍可能成功，这不是 bug 而是两把闸各管一面（要判"这台能不能落盘"，看 `write_gate`）。

## 测试通道（af_test_submit）与正式通道同口径

批量提交（draft → build → simulate → 自动 approve → 落 `/data/test/`）里的中文名**与
`af_draft` 一样走主 store 的设备目录**（体验者 AF-015：旧实现没传目录，同一个
"书房灯"在正式通道能解析、测试通道全变 `?占位符`）。只读解析，不写主 store。

## 工具速查

| 工具 | 用途 |
|------|------|
| af_resolve_entity | 设备名→真实 entity_id（写之前必调） |
| af_list_entities | 浏览全屋实体 |
| af_get_entity_state | 读实体当前态（仅当前快照） |
| af_get_entity_history | 读实体某时间窗的状态历史／开启时长（HA recorder 只读；窗口左闭右开、跨度上限 31 天、fail-closed 不返近似值） |
| af_ma_query | 查 MA 侧只读动作结果（`action`＋`params`；白名单＝MA 读面 7 action，写向不经此出口） |
| af_draft | 意图 JSON→IR，返回 ref（自动化黄金路径第 1 步） |
| af_apply | ref→校验/仿真/入队（第 2 步） |
| af_compile_spec | AF-Spec 文本→IR（路 B） |
| af_build / af_simulate / af_save | 路 B 的校验/仿真/入队 |
| af_order | 【任务】一次性任务单 create/list/cancel/receipts |
| af_scene | 【场景】SceneDef save/list/get/delete/run |
| af_live_run | 【指令】真机下发（四重闸） |
| af_grant | 执行授权 issue/list/revoke/renew/receipts |
| af_health | 健康自检（判能不能写只读 `write_gate`） |
| af_test_submit / af_test_report / af_test_clear | 测试通道（与正式通道同口径，落隔离测试区） |
| af_catalog / af_refresh_catalog | 设备目录 |
| af_remember_entity | 沉淀实体别名 |
| af_whoami | 自检当前 MCP 会话鉴权身份 |
| af_guide | 返回起草指引全文 |

## 能力边界（重要）

- **历史/时长查询已入面（v1.30.19 起）**：`af_get_entity_history`（HA recorder 只读，窗口左闭右开、
  跨度上限 31 天）可直接查「某设备某时间窗内开了多久」。MA 侧的用量汇总
  （`get_device_usage_summary`，必填 room/entity_id）经 `af_ma_query` 出口可达，两者口径不同、按需选用。
- **MA 写面不进工具面**：`af_ma_query` 只开放 MA 读面（7 枚读 action 白名单）；
  MA 写向只经 IR `do`＋`adapter: ma`＋授权闸（`report_automation_outcome` 即此例）。
- 播报与执行输出仍是 AF 自有面（`tts` wired）。

## 排错

- **IR_SCHEMA_INVALID / `id` 校验失败**：自动化与节点 id 必须匹配 `^[a-z][a-z0-9_]*$`
  （**小写**，首次提交起就是这条规则，不是新加的）；中文/大写/带空格的标题请写进 `name`，
  `id` 用 ascii 蛇形。
- **EXPR_NS_INVALID**：IR 里 `var` 少了命名空间前缀——见上文路 B 铁律，写 `entity.<完整id>`
  （`ge`/`le` 同理改成 `gte`/`lte`）。
- **SpecError**：AF-Spec 语法错，检查 JSON 格式和节点边是否完整
- **ENTITY_NOT_FOUND**：entity_id 不存在，用 af_resolve_entity 重新查
- **DEVICE_ACL_DENIED**：高风险设备（锁/热水器）被拦截，不可绕过
- **ORDER_NEEDS_OUTPUT**：查询型任务缺已接线通道（当前只有 `tts` 是 wired）
- **READONLY_DEGRADED**：单写者租约被占，真机下发走 HTTP 面

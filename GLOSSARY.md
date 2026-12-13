# UniChat Glossary

## Domain terms

### 互通组（Group）

UniChat 的转发单元。一个组包含若干成员端点、方向（`both` / `in` / `out`）、开关和创建者身份。组号是 6 位字符串。

### 会话（Conversation）

一个事件所属的聊天会话，由稳定键 `platform:target_id` 标识。Conversation 还携带来源平台、显示平台、发送类型、目标 ID、发送账户和用户身份。它是消息事件与撤回/编辑通知之间的共同身份。

### 端点（Endpoint）

互通组中的一个成员会话，包含 `platform`、`detail_type`、`target_id`、`account_id`、`status` 和一组兼容旧数据的会话键。待审批端点不进入会话索引。

### 成员关系（Membership）

一个 Conversation 在一个 Group 中的关系，包含 Group、Endpoint 和状态（`active` / `pending` / `none`）。`GroupStore.membership()` 返回它；待审批状态不进入会话索引。

### 创建者（Owner）

Group 创建者的身份快照，包含身份键、`uid`、平台用户 ID 和昵称；组所有权判断使用它，避免绑定 UniBind 后失去所有权。

### 统一身份（Identity）

由 UniBind 或自定义解析器解析出的跨平台身份，包含 `uid`（UniBind 的 `aid`）和 `nickname`。模块管理员和组所有权都用它做跨平台比对。

### 权限决策（Authority）

回答一个 Identity 能否对某个 Group 执行某类 Action 的 module；隐藏框架主人、模块管理员、组创建者、群内管理员和成员关系的组合规则。`Authority.decide()` 返回带 `Actor` 和 reason code 的 `Decision`。

### 来源平台 / 显示平台

- **来源平台**：事件实际来自的适配器平台，用于选择适配器、记录会话键和发送账户。UniBind 强制替换时取 `unibind_original.platform`。
- **显示平台**：事件中改写后的平台，用于来源前缀和展示。

### 消息映射（MsgMap）

进程内「源会话（`platform:target_id`）+ 源消息 ID → 已转发目标消息列表」映射，用于编辑/撤回同步。按组限制容量，重启后失效。消息 ID 只在平台内唯一，因此键必须带来源会话。

## Architecture terms

- **module**：一个有明确职责和 interface 的代码单元，例如 `session.py`、`transport.py`。
- **interface**：调用方需要理解的少量入口，例如 `Conversation` / `Transport.send`。
- **implementation**：interface 背后的细节，例如适配器查找、账户选择、响应解析。
- **depth**：implementation 比 interface 复杂得多的状态；deep module 把复杂性收在内部。
- **deep / shallow**：deep 指小 interface 承载大量实现；shallow 指 interface 几乎和 implementation 一样宽。
- **seam**：可以替换实现的位置，例如 Transport 对适配器的 seam。
- **adapter**：在 seam 上连接具体实现的代码，例如 ErisPulse Send DSL 适配器。
- **leverage**：一个 interface 被多个调用方复用的收益。
- **locality**：相关规则集中在一个 module 内，修改和测试不必跨多个文件。

<div align="center">

<img src="https://raw.githubusercontent.com/ErisPulse/ErisPulse/main/.github/assets/ErisPulseLogo.png" width="160" alt="ErisPulse-UniChat" />

# ErisPulse 网际互通（UniChat）

**通用的 ErisPulse 适配器消息互联模块**

<p>
  <a href="https://pypi.org/project/ErisPulse-UniChat/"><img src="https://img.shields.io/pypi/v/ErisPulse-UniChat?style=for-the-badge&logo=pypi&logoColor=white" alt="PyPI"></a>
  <a href="https://pypi.org/project/ErisPulse-UniChat/"><img src="https://img.shields.io/badge/Python-3.10+-FFD43B?style=for-the-badge&logo=python&logoColor=blue" alt="Python"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-LGPL--3.0--or--later-blue?style=for-the-badge" alt="License"></a>
  <a href="https://github.com/ErisPulse/ErisPulse"><img src="https://img.shields.io/badge/Powered_by-ErisPulse-FF6B9D?style=for-the-badge&logo=bookstack&logoColor=white" alt="ErisPulse"></a>
</p>

</div>

网际互通（UniChat）是一个通用的 ErisPulse 适配器消息互联模块。使用它，你可以在保持自由即时通讯平台纯洁性的情况下使其与专有即时通讯平台打通，也可以实现不同即时通讯平台的互联互通。

本模块是十八桥社区维护的第三方模块。

## 实例

十八桥社区通过一台位于中国香港的服务器提供官方网际互通服务，它尚在公测阶段。你可以在 [Matrix 上的社区交流反馈群](https://matrix.to/#/#community:millions.bridge18.qzz.io)了解更多。

## 安装

**特别提示：本模块软依赖第一方模块 [UniBind](https://pypi.org/project/ErisPulse-UniBind/) 用于跨平台身份验证。我们强烈推荐安装该模块，确保互联的安全。**

```bash
epsdk install ErisPulse-UniChat
# 可选：统一身份 / 昵称
epsdk install ErisPulse-UniBind
```

## 命令

统一前缀 `/unichat`（别名 `/uc`）。

| 命令 | 说明 | 权限 |
|---|---|---|
| `/unichat create <名称>` | 创建互通组，返回 6 位组号，当前会话自动入组 | 群主/管理员、模块管理员、主人 |
| `/unichat join <组号>` | 申请加入互通组（进入待审批） | 群主/管理员、模块管理员、主人 |
| `/unichat approve <组号> <序号>` | 通过申请 | 创建者、模块管理员、主人 |
| `/unichat deny <组号> <序号>` | 拒绝申请 | 创建者、模块管理员、主人 |
| `/unichat leave` | 当前会话退出所在组（也可撤销自己的待审批申请） | 群主/管理员、模块管理员 |
| `/unichat list` | 列出互通组（普通用户仅看本会话所在组） | 所有人 |
| `/unichat info <组号>` | 组详情（成员/待审批/方向/开关） | 组内成员、模块管理员 |
| `/unichat on\|off [组号]` | 组级开关（省略组号时作用于当前会话所在组） | 创建者、组内管理员、模块管理员 |
| `/unichat direction <组号> both\|in\|out` | 转发方向 | 创建者、组内管理员、模块管理员 |
| `/unichat rm <组号>` | 删除互通组（别名 `/unichat delete`） | 创建者、模块管理员、主人 |
| `/unichat global on\|off` | 全局总开关 | 仅框架主人 |
| `/unichat admin add\|del\|list [platform:user_id]` | 模块管理员名单 | 仅框架主人 |
| `/unichat status` | 运行状态与转发统计 | 群主/管理员、模块管理员 |

一个会话同一时间只能属于一个互通组。加入新组前需要先 `/unichat leave`；待审批申请也会占用该会话的唯一归属。

方向语义（对组内每个会话生效）：

- `both`：双向转发（默认）
- `in`：只接收——本会话消息不外发，但能看到其他会话的消息
- `out`：只发送——本会话消息外发，但不接收其他会话的消息

## 配置

配置段 `[UniChat]`，由 `ConfigClass` 声明，全部支持热更新（转发时实时读取）。

| 配置项 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 模块级开关 |
| `rate_limit` | int | `30` | 每组每分钟最多转发条数，超限静默丢弃；0 不限制 |
| `max_groups` | int | `20` | 最多可创建的互通组数量 |
| `prefix_template` | str | `[{platform}\|{nickname}] ` | 来源前缀，可用 `{platform}` / `{nickname}` / `{user_id}` |
| `forward_segments` | list | `["text","image","audio","video","file"]` | 允许转发的消息段类型 |
| `drop_mentions` | bool | `true` | 剥离 `mention` / `reply` 段 |
| `max_text_len` | int | `2000` | 单条文本段最大长度（0 不截断） |
| `use_unibind` | bool | `true` | 尝试经 UniBind 解析统一身份/昵称 |
| `require_approve` | bool | `true` | 加入组是否需要创建者审批 |
| `msgmap_size` | int | `200` | 每组消息映射容量（编辑/撤回同步用，最小 10） |
| `dashboard_token` | str | `""` | Dashboard API 令牌；为空时借用 Dashboard 登录令牌（见下文） |

```toml
[UniChat]
enabled = true
rate_limit = 30
prefix_template = "[{platform}|{nickname}] "
require_approve = true
```

## 消息流转

```
收到群/频道消息
  → 全局开关 + 模块开关
  → 会话类型白名单（group / channel / guild / thread）
  → 稳定会话键 platform:target_id 命中组
  → 防回环（自身 user_id、已发出 message_id TTL 缓存）
  → 组级限流（默认 30/分钟）
  → 段白名单过滤（剥离 mention/reply、文本截断）
  → 来源前缀 [平台|统一昵称]
  → 逐目标 Send.Using(目标会话账户).To(type, id).Raw_ob12(segments)
      · 段级失败 → 纯文本回退 → 仍失败则跳过并计数
```

会话键刻意不包含 `detail_type`：不同平台的消息事件与撤回/编辑通知经常使用不同的 `detail_type`（例如 `channel` 与 `group_message_delete`），只有 `platform:target_id` 能跨事件稳定命中。

## 安全设计

1. **三层权限**：框架主人（`master.is_master`）→ 模块管理员名单（按统一身份比对，跨平台同权）→ 群内 `owner`/`admin` 仅能操作本群所在组。
2. **三重开关**：全局开关（仅主人）+ 组级开关 + 组方向；普通转发与编辑/撤回同步都受其约束。
3. **防回环**：过滤机器人自身消息，记录本模块发出的目标 `message_id`（TTL 600 秒）。
4. **限流**：组级滑动窗口（默认 30 条/分钟），超限静默丢弃、不打扰用户。
5. **段白名单**：默认仅 `text/image/audio/video/file`，剥离跨平台无效的 `mention`/`reply`，文本截断防刷屏；被过滤掉的消息不会用 `alt_message` 绕过白名单。
6. **来源标注**：`[平台|统一昵称]` 前缀；未安装 / 未命中 UniBind 时回退平台昵称。
7. **审批隔离**：待审批会话不属于组内成员，不能查看组详情、开关或方向。

## 编辑 / 撤回同步

- 撤回：识别 `group_message_delete` / `channel_message_delete` / `matrix_redaction` / 含 `recall`、`retract`、`delete`、`redaction` 的通知（含 Kook `sub_type`、旧版云湖适配器的 `unknown` 事件与云湖原始载荷），查消息映射后逐目标 `Recall`；Matrix 目标通过 redact API 删除并附带脱敏理由；也支持目标平台上撤回已转发消息时反向同步撤回原始消息；目标平台不支持时改发「（对方撤回了一条消息）」。
- 编辑：识别 `detail_type == message_edit` / `message_update`、事件 id 前缀 `MESSAGE_UPDATE:`、`matrix_edit: true`、平台 `is_edited_message()` / `is_edited()`，逐目标 `Edit`；不支持时「撤回 + 重发（带 *（已编辑）* 标记）」，Matrix 目标同样使用带脱敏理由的 redact API。编辑后的文本可从原始载荷（如云湖 `data.msg.content.text`）恢复，目标平台上编辑已转发消息也会反向同步。
- 源消息 ID 支持 `message_id`、`target_message_id`、`recall_message_id`、`msg_id`、`matrix_original_event_id`、`matrix_redacted_event_id`，并可从 `{platform}_raw` 原始载荷中的 `chatId`/`chat_id`、`msgId`/`msg_id` 恢复目标会话与源消息 ID。
- 消息映射表为**进程内内存**（每组上限 `msgmap_size`，FIFO 淘汰），**重启后失效**，重启前已发出的消息不再同步编辑/撤回。
- 编辑降级重发后会更新消息映射和防回环记录，后续编辑/撤回继续作用于新消息。

## 仪表板

安装并加载[仪表板模块](https://pypi.org/project/ErisPulse-Dashboard/)后，侧边栏「工具」分组会出现「网际互通管理」一栏，可以在这里设置组开关、全局开关、审批、删除。

HTTP 接口（实际路径带模块前缀）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/UniChat/api/groups` | 组列表 + 全局开关 |
| GET | `/UniChat/api/stats` | 转发统计 |
| POST | `/UniChat/api/global` | `{"enabled": bool}` |
| POST | `/UniChat/api/group/toggle` | `{"gid": str, "enabled": bool}` |
| POST | `/UniChat/api/group/approve` | `{"gid": str, "index": int}` |
| POST | `/UniChat/api/group/delete` | `{"gid": str}` |

鉴权：只接受 `Authorization: Bearer <token>`（不接受查询参数）。

- 配置了 `dashboard_token`：该令牌可执行读写；Dashboard 的 admin 令牌也可执行读写（方便内置视窗）。
- 未配置 `dashboard_token`：读取接受任意有效 Dashboard 令牌；写入仅接受 Dashboard admin 令牌。
- 没有仪表板可借力且未配置令牌时：读取接受非空 Bearer，写入拒绝。此时请显式配置 `dashboard_token`。
- 仪表板的 viewer 只读密钥只能读取，不能执行开关、审批或删除。
- 旧版仪表板如果没有角色解析接口，写操作请显式配置 `dashboard_token`。

## UniBind 集成

`use_unibind = true` 时，网际互通直接使用 UniBind 的公开接口：

```python
aid = sdk.UniBind.resolve(platform, user_id)   # 统一身份 ID
user = sdk.UniBind.get_user(aid)               # {"aid", "name", ...}
```

`aid` 会作为统一身份 `uid`，`user["name"]` 作为统一昵称。未安装、未绑定或查询失败时**自动降级**为平台昵称，不影响转发。

UniBind 的 `/bind.force` 会改写事件中的 `platform` / `user_id`，并把原始身份放进 `unibind_original`。网际互通使用原始平台做适配器路由和会话键，使用改写后的身份做展示，因此强制替换用户不会被丢弃。

需要自定义身份来源时，可在自己的模块里注册解析器：

```python
from UniChat.relay import register_identity_resolver

@register_identity_resolver
async def my_resolver(platform: str, user_id: str):
    return {"uid": my_lookup(platform, user_id), "nickname": "统一昵称"}
```

注册方模块卸载时，resolver 会通过 ErisPulse 的 `on_cleanup` 自动移除，不会阻止模块回收。

## 限制

- 仅转发群组 / 频道类会话，私聊不参与互通。
- 同平台跨群互通允许；平台账号能力差异（如某平台不支持 `Edit`/`Recall`）由降级策略兜底。
- 消息映射、限流计数、身份缓存均为进程内状态，重启后重置（组配置、管理员名单、开关持久化在 `sdk.storage`）。
- 线程会话的发送目标依赖适配器提供的 `thread_id`；未提供时可能退回父群/频道。
- 群内 `owner`/`admin` 识别依赖适配器的 `get_sender_role()` 或原始 `sender.role`；缺失时仅模块管理员和主人可执行管理命令。
- 媒体段会补齐跨平台 `file` / `url` / `filename` 别名；带请求头的受保护媒体会优先在本地下载后以字节转发。仍不可达时降级为不含链接的纯文本占位。
- 目标会话的发送账户在创建/加入组时记录；如果之后修改了 Bot 账户配置，需要重新加入组以刷新账户。

## 许可证

GNU 宽通用公共许可证第三版或任何以后版本。许可证副本见 [LICENSE](LICENSE) 和  [LICENSE-GPL](LICENSE-GPL)。
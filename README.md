# 五子棋 · AstrBot 插件

一个会自己下棋的 AstrBot 插件：用聊天就能开一局，棋盘由 Pillow 画成图片，战绩落在本地 sqlite。她还会在你不在的时候，自己跟自己下棋。

![棋盘预览](docs/screenshots/board.png)

## 有什么

- **对话式开局**：说「来下五子棋」「陪我玩一局」就开，不用记指令；你执黑先手。
- **自然语言落子**：`H8`、`8,8`、`8 8`、「我下 H8」都能识别。
- **不花 token 的棋力**：内置棋型判断（活四、冲四、活三、眠三……），从候选点里择优，不调用模型。
- **三档难度**：`easy` 会漏防，`normal` 有随机扰动不会每局走同一条路，`hard` 会多算一步对手反击。
- **完整对局操作**：悔棋（撤销双方各一手）、认输、重开、看盘；闲置超时会自动收局。
- **战绩落盘**：每局结束写入 sqlite，累计胜负、平局、当前连胜和最长连胜。
- **后台自战**：每隔一段时间检查一次，满足条件就自己跟自己下一局，只写记录不发消息，并留下第一人称的自战日记。
- **记忆注入**：每次 LLM 请求都会把「正在下的棋 / 最近 24 小时战绩 / 自己下过的棋」写进 system prompt，人格能自然地聊起下棋。
- **战绩面板**：`pages/gomoku` 提供一个 AstrBot 插件页面，能看最近对局、逐手记录、用户战绩和自战日记。

## 安装

1. 把仓库放进 AstrBot 的插件目录，目录名保持 `astrbot_plugin_gomoku`：

   ```text
   AstrBot/data/plugins/astrbot_plugin_gomoku/
   ```

2. 确认环境里有 Pillow（多数 AstrBot 环境自带）：

   ```bash
   pip install Pillow
   ```

3. 重启 AstrBot，或在 Dashboard 里重载插件。
4. 私聊机器人，或在群里 @ 它，说「陪我下一局五子棋」。

## 怎么玩

```text
你：来下五子棋吗
她：（发一张空棋盘）好啊，来一局。你执黑先手，落子直接发 H8 这种坐标就行。

你：H8
她：（发棋盘）我下 I9，该你了。

你：悔棋
你：认输
你：棋盘
你：重开
你：/战绩
```

群里需要 @ 机器人或使用唤醒词；私聊直接说话即可。

## 命令

| 命令 | 说明 |
| --- | --- |
| `/五子棋` / `/下棋` | 显式开局入口，也可以直接说「开始」 |
| `/战绩` | 查看与当前用户的胜负、连胜和最近几局 |

## LLM 工具

插件把这些能力注册成工具，由模型判断该不该调用，私聊里不写指令也能用：

| 工具 | 作用 |
| --- | --- |
| `gomoku_start` | 开始一局；只有用户明确邀请时才调用 |
| `gomoku_move` | 按坐标替用户落子 |
| `gomoku_board` | 查看当前棋盘 |
| `gomoku_undo` | 悔棋 |
| `gomoku_resign` | 认输 |
| `gomoku_status` | 查看战绩、最近对局和自己下过的棋 |

## 配置

在 AstrBot 的插件配置里修改，保存在 `_conf_schema.json`：

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `board_size` | `15` | 棋盘路数，支持 15 或 19，对新开的棋局生效 |
| `ai_difficulty` | `normal` | `easy` / `normal` / `hard` |
| `allow_undo` | `true` | 是否允许悔棋 |
| `idle_timeout_minutes` | `30` | 多久没落子自动收局，`0` 表示不清理 |
| `solo_enabled` | `true` | 是否开启后台自主对弈 |
| `solo_initial_delay_seconds` | `10` | 启动后第一次自战检查的延迟 |
| `solo_daily_limit` | `3` | 每天最多自战几局 |
| `solo_probability` | `0.25` | 每次检查触发自战的概率 |
| `solo_state_path` | 空 | 可选的生活状态文件；里面的 `sleep_state` 为 `awake` 时才自战，留空表示一直醒着 |

自战的其他条件：没有进行中的人机对局、距离上一局自战超过 3 小时、当天还没到上限。

## 数据与隐私

所有数据都在本地：

```text
data/plugin_data/astrbot_plugin_gomoku/
├── games.db            # 对局与累计战绩（sqlite）
├── boards/             # 渲染出来的棋盘图片，卸载时清理
└── solo_log_YYYY-MM-DD.md  # 自战日记
```

- 只记录平台会话标识（bot id / 用户 id）用于区分战绩，不采集聊天内容。
- 不联网，不上传任何数据；棋力判断完全在本地完成。
- 卸载插件时会停掉后台自战并清理棋盘图片，数据库保留。

## 可选联动

- **astrbot_plugin_livingmemory**：装了的话，每局结束和每次自战会尝试把结果写入长期记忆；没装则自动跳过，不影响使用。
- **生活状态**：如果你有维护「睡觉 / 醒着」的 JSON 状态文件，把路径填到 `solo_state_path`，自战只会在她醒着时发生；不填就一直允许自战。

## 目录结构

```text
astrbot_plugin_gomoku/
├── main.py                  # 插件入口、棋型判断、棋盘渲染、LLM 工具
├── solo.py                  # 后台自主对弈
├── store.py                 # sqlite 对局与战绩存储
├── metadata.yaml            # 插件元信息
├── _conf_schema.json        # 配置项定义
├── pages/gomoku/            # 战绩面板页面
└── .astrbot-plugin/i18n/    # 页面文案
```

## 说明

- 棋盘图片用的是系统字体（Windows 的微软雅黑 / 黑体，Linux 的 Noto CJK / 文泉驿），找不到时回退到 Pillow 默认字体。
- 对局状态只存在内存里，AstrBot 重启后进行中的棋局会清空；已结束的战绩不受影响。
- 群聊里默认不插嘴，需要 @ 或唤醒词；私聊直接响应。

## License

[MIT](LICENSE)

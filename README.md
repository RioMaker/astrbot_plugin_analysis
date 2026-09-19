# astrbot_plugin_analysis · 调用汇总分析

记录各群对本 bot 的使用情况，并用 LLM 把用量和群聊内容整理成可下载的报告文件。

- **调用汇总报告**：统计指定时间段 / 指定群的调用次数、调用率、活跃群与活跃人、时段分布、
  每日趋势、点名称呼、关键词命中与疑似报错样本，再由 LLM 写成带优化建议的报告。
- **群聊内容复盘**：把群聊原文交给 LLM 精读，按你指定的关注点（bug、报错、群友回应等）
  找出问题、需求与亮点，输出带优先级的问题清单。
- 两种报告都支持 **word（默认）/ pdf / md / txt**，作为文件直接发到会话里。

## 安装

1. 把 `astrbot_plugin_analysis` 目录放到 AstrBot 的 `data/plugins/` 下。
2. 在 WebUI「插件管理」中重载插件（或重启 AstrBot）。
3. 无需第三方依赖：Word 报告用内置 OOXML 写入器生成；PDF 依赖 AstrBot 环境里通常已有的
   `reportlab`（缺失时 PDF 会自动降级为 Word 并提示）。

## 指令

主指令 `/analysis`，别名 `/汇总`、`/调用汇总`。默认仅 AstrBot 管理员可用。

| 指令 | 说明 |
| --- | --- |
| `/analysis report [时间范围] [群范围] [格式] [focus=关注点]` | 统计用量并生成调用汇总报告 |
| `/analysis digest [时间范围] [群范围] [关注点] [格式]` | 精读群聊原文，生成复盘报告 |
| `/analysis groups` | 列出已记录的群、消息量、调用量与最后活跃时间 |
| `/analysis status` | 查看记录开关、保留天数、库大小、今日用量、待写入队列 |
| `/analysis export [时间范围] [群范围]` | 导出原始记录（JSONL），不经过 LLM |
| `/analysis record on\|off\|reset` | 临时暂停/恢复本群记录（重启后回到默认策略） |
| `/analysis help` | 使用说明 |

### 参数写法

- **时间范围**：`今天` / `昨天` / `前天` / `本周` / `上周` / `本月` / `上月` /
  `最近3天` / `近7天` / `最近6小时` / `2026-08-18` / `2026-08-01~2026-08-18` / `全部`
- **群范围**：留空 = 全部群聊；也可写 `123456789`、`123456789,987654321`、`当前`、`全部`
- **格式**：`word`（默认）/ `pdf` / `md` / `txt`
- **关注点**：`focus=bug,报错,群友吐槽`，或直接把关键词写在后面（`/analysis digest 最近3天 语音失败`）
- **其他**：`top=20` 控制明细条数；`notify=0` 关闭「正在生成」提示
- 位置式与键值式可以混用，例如
  `/analysis report 近7天 group=全部 format=pdf focus=调用率`

### 例子

```
/analysis report 最近7天
/analysis report 2026-08-01~2026-08-18 123456789 pdf
/analysis digest 最近3天 bug,报错,群友吐槽
/analysis digest 本周 group=全部 focus=语音转文字失败 format=pdf
/analysis export 最近30天
```

## 统计口径

- **只统计本 bot**：记录所有群消息，但「调用」以 bot 真实被唤醒为准——由 AstrBot 的
  `on_llm_request` 钩子标记，因此唤醒词过滤、限流、屏蔽等没有真正触发 LLM 的消息不会计入调用。
- **点名判定**：消息中出现「bot」「可可子」「kkz」「机器人」以及当前人格名即视为点名，
  称呼统计来自这里（可在配置里增删）。
- **调用率** = 调用次数 ÷ 群消息总数，用于判断唤醒门槛是否偏高。
- **消息类型**：图片、语音、文件、分享、表情等富媒体以 `[图片]`、`[语音]` 这类标记入库，
  便于看出哪个功能被用得最多。
- **报告范围与数据范围一致**：报告只覆盖仍在保留期内的数据。

## 配置项（WebUI 中可视化修改）

| 分组 | 关键项 | 默认 | 说明 |
| --- | --- | --- | --- |
| 记录设置 | `enabled` | 开 | 总开关 |
| | `record_bot_replies` | 开 | 记录 bot 回复，复盘时能配对上下文 |
| | `group_whitelist` / `group_blacklist` | 空 | 只记录/不记录哪些群 |
| | `retention_days` | 90 | 超期数据每日自动清理（0 = 永久保留） |
| | `max_content_chars` | 600 | 单条消息入库字数上限 |
| | `ignore_prefixes` | `#`, `//` | 不记录这些前缀开头的消息 |
| | `bot_aliases` | bot/可可子/kkz/机器人 | 点名称呼表 |
| 报告设置 | `default_format` | word | 默认格式 |
| | `send_mode` | current | `current` 发当前会话；`admin_pm` 私聊管理员 |
| | `extra_recipients` | 空 | 额外接收方（UMO 或群号） |
| | `keep_reports` | 20 | 报告文件保留份数 |
| | `max_llm_chars` | 12000 | 送入 LLM 的素材上限 |
| 模型设置 | `provider_id` | 空 | 汇总专用模型；留空跟随当前会话模型 |
| | `timeout_seconds` / `max_retries` | 120 / 2 | 超时与重试 |
| | `redact_sensitive` | 开 | 发送前脱敏（密钥、token、密码、手机号、群号式长数字） |
| 权限设置 | `admin_only` | 开 | 仅管理员可用 |
| | `extra_admins` | 空 | 额外授权用户 ID |
| | `notify_waiting` | 开 | 生成前先回一条「正在生成」 |
| | `allow_group_config` | 关 | 允许群内用指令临时开关记录 |
| 高级 | `timezone` | Asia/Shanghai | 统计时区（留空跟随 AstrBot 全局时区） |
| | `batch_flush_seconds` | 2.0 | 记录批量落盘间隔 |
| | `debug_log` | 关 | 调试日志 |

## 数据与隐私

- 数据落在 `data/plugin_data/astrbot_plugin_analysis/`：`analysis.sqlite3`（WAL 模式）、
  `reports/`、`exports/`。插件目录只放代码，重装不会丢数据。
- 报告可能包含群友原文与吐槽，**默认仅管理员可执行指令**，`send_mode=current` 时报告会发到
  触发指令的会话。若群里不适合展示，请改成 `admin_pm`。
- 送 LLM 前会做脱敏；入库的消息文本会保留原文（这是复盘质量的前提），请按需设置保留天数。

## 实现说明

```
main.py              指令入口、记录钩子、报告编排与发送
analysis_commands.py 参数解析（时间范围、群范围、格式、关注点）与帮助文本
usage_store.py       SQLite 表结构、写入、全部聚合查询、关键词与报错识别
recorder.py          消息链 → 记录、去重、写后即忘队列
aggregate.py         统计指标、报告章节、复盘素材与剧本渲染
llm_summary.py       提示词、模型调用（超时/重试/日志）、Markdown 解析
report_render.py     Word（内置 OOXML）/ PDF（reportlab）/ Markdown / 文本渲染
analysis_utils.py    配置读取、文本清洗、脱敏、格式化
tests/               单元测试（含 AstrBot 桩模块，不依赖真实框架）
```

- 记录完全异步：钩子只入队，后台任务批量写库，不阻塞消息处理。
- 主流程失败时有兜底：LLM 不可用仍会产出纯统计报告；平台不支持文件时退化为文本摘要。

## 测试

```bash
python -m pytest tests -q
```

# QDjob-Daily

每日自动更新 QDjob、读取私有数据仓库中的配置、执行任务，并将日志归档到私有仓库；Telegram 发送运行摘要，Email 对验证码和登录问题报警。

## 执行时间与时区

| 项目 | 约定 |
| --- | --- |
| GitHub Actions Cron | `17 16 * * *`（UTC） |
| 计划北京时间 | 每日 00:17（UTC+8，次日），另有 0–5 分钟随机等待 |
| QDjob 运行环境 | `TZ=Asia/Shanghai` |
| 未标注来源时区的历史日志 | 默认 UTC（`LEGACY_LOG_TZ`） |
| 新日志来源时区 | 每次运行归档时显式记录 `Asia/Shanghai` |
| 日期筛选、运行时间、章节卡过期时间、通知时间 | 北京时间 |

计划触发时间不等于实际开始时间。GitHub 的 `schedule` 可能延迟或漏触发。本方案不通过添加重复定时任务处理这一问题，也不强制 UTC 日期与北京时间日期相同。`workflow_dispatch` 保留，Keepalive 保留。定时表达式变更可用于重新注册调度，但需要观察真实 `schedule` 运行记录。

QDjob 上游 v1.4.3/v1.4.4 的文件日志使用 Python `logging.Formatter` 的本地时区，周日兑换使用 `time.strftime('%w')`，章节卡到期时间使用 `datetime.fromtimestamp()`。因此仅改变 Cron 或 Python 摘要脚本不足以修复业务日期；运行 QDjob 本身也需要统一时区。

## 工作流程

```text
UTC Cron / 手动触发
  → 运行环境使用北京时间（TZ）
  → 下载最新版或从版本分支提取 QDjob
  → 克隆私有 QDjob-Data，复制配置与 cookies（不复制历史 logs）
  → 在临时目录中运行 QDjob，生成全新的 qidian.log
  → 按顺序合并本次轮转日志与当前日志，追加到私有历史日志
  → 先提交原始日志，再处理所有尚未成功通知的实例（不限制日期）
  → Telegram 摘要 / Email 报警分别标记成功渠道
  → 将通知标记提交回私有数据仓库
```

同一仓库内的本工作流以 concurrency 串行化运行，防止多次手动或定时运行互相覆盖日志；保留正在执行的任务，最多允许 100 个等待任务（GitHub Actions 的 `queue: max`）。

## 仓库结构

```text
QDjob-Daily/
├── .qdjob_version              # 现有版本记录，保留
├── README.md
├── extract_logs.py             # 时区感知解析、摘要与通知
├── archive_logs.py             # 新日志归档，记录来源时区
├── notified_state.json         # 旧文件可保留，已不参与去重
├── tests/
│   └── test_timezones.py
└── .github/workflows/
    └── qdjob-daily.yml
```

版本分支仍用于保存 QDjob 可执行文件。主分支不存储私人配置和运行日志。私有数据仓库仍使用原有目录：

```text
QDjob-Data/
├── config.json
├── cookies/
└── logs/
    ├── qidian.log              # 累计日志（历史和新运行）
    └── qidian.log.YYYY-MM-DD   # 如存在的旧轮转文件，保持原样
```

运行时在 `/tmp/qdjob-run` 生成新日志；`/tmp/qdjob-data` 保存私有仓库克隆。程序自身的配置/cookies 回写策略保持不变：本工作流只提交日志，不提交运行目录内被程序修改的私人配置或 cookies。

## 配置和部署

1. 保留或建立私有数据仓库，存放 `config.json`、`cookies/` 等配置。
2. 创建 Fine-grained PAT，仅授权该数据仓库的 `Contents: Read and write` 权限，保存为主仓库的 `DATA_REPO_TOKEN` Secret。
3. 在主仓库 Settings → Secrets and variables → Actions 中配置现有 Secrets：`DATA_REPO_TOKEN`、`BOTTOKEN`、`CHATID`、`SMTPUSER`、`SMTPPASSWORD`、`EMAILTO`。邮件沿用 `smtp.163.com:465`。
4. 在 `.github/workflows/qdjob-daily.yml` 顶部维护 `QDJOB_REPO`、`QDJOB_ASSET`、`DATA_REPO`、`GIT_USER`、`GIT_EMAIL`、`TZ` 和 `LEGACY_LOG_TZ`。如果不需要某个通知渠道，从通知步骤删去对应的 `--send` 或 `--alert-email` 即可；不需要更改其他流程。
5. 对已有项目，把 `extract_logs.py`、`archive_logs.py`、`.github/workflows/qdjob-daily.yml`、`README.md` 和 `tests/` 一次性提交到 `main`，保留 `.qdjob_version` 和所有 Secrets。先备份私有数据仓库的日志；无需重写旧日志。可以先运行本地测试，再通过 Actions → QDjob Daily → Run workflow 验证新版本。

## 日志格式与迁移

旧日志没有时区字段：此项目提供的历史样本和上游源码支持将未标注的旧日志视作 UTC。若你曾用不同的系统时区生成未标注日志，必须先确认历史段的真实来源，不能直接套用 UTC。`--log-timezone` 或工作流的 `LEGACY_LOG_TZ` 用于指定无标注历史日志的来源；同一个无标注历史段中存在混合时区时，需先为各段补充正确的边界，程序不能仅从无时区的时间戳自动识别其来源。

新工作流不会改写旧时间戳，而是在追加新日志之前加入独立元数据行，例如：

```text
# QDJOB_RUN timezone=Asia/Shanghai id=123456-1
2026-12-01 00:17:00,123 - Qidian - INFO - QDjob程序启动，当前版本为: v1.4.4
```

标记作用于后续日志，直到下一条运行边界。按启动记录划分运行实例；按北京时间的启动日归属日期，而非按日志末尾日期。即使任务执行跨过 UTC 或北京时间午夜，整个实例仍保持完整。归档时将本次 `qidian.log.YYYY-MM-DD` 按日期排序，再追加当前 `qidian.log`，避免跨午夜轮转切断实例。旧轮转文件不自动导入累计文件，以免重复补发；若确认其中含漏通知且没有重复实例，可以单独用 `extract_logs.py` 处理。累计归档不主动删除历史；可按实际需要离线备份和维护大小。

通知状态存放于启动行之后：

- `[NOTIFIED:TG]`：Telegram 接口已接受消息。
- `[NOTIFIED:EMAIL]`：SMTP 服务已接受邮件。
- 旧 `[NOTIFIED]`：兼容历史标记，视为已处理，不自动重发；旧格式无法证明两个渠道都成功。没有实际发送的本地预览不会插入标记。

新通知按渠道独立发送和确认，缺少必要凭据或发送失败不记为成功。Email 仅在存在验证码或未登录失败任务时发送；普通成功任务不会生成邮件。任务最终重试成功时不会因中途失败而触发验证码报警。原始日志先推送到私有仓库，最后再推送通知标记，后续运行可补发未成功的渠道，不受日期限制。该机制提供可重试的去重，而不是网络故障下严格的 exactly-once：若服务已接受消息但进程或 Git push 在标记持久化前失败，仍可能重复发送；Telegram 超长摘要分片时也存在类似边界。

如果历史 `config.json` 内已有手工填写的、不带时区的 cookies 刷新时间（上游按本地时间做差），切换到北京时间后也应按该字段实际来源做一次性转换。不要把本来已经是北京时间的值再加八小时；本工作流不自动改写隐私配置。

## 手动预览与测试

以下预览不会发送通知，也不会写入标记。要求 Python 3.9+（推荐 3.11+），依赖均来自 Python 标准库和系统时区数据库。

```bash
# 预览指定北京时间日期（含历史已通知实例）
python extract_logs.py /path/to/qidian.log --date 2026-11-27 --include-notified

# 预览今天的所有运行（以北京时间启动日期为准）
python extract_logs.py /path/to/qidian.log --today-only --include-notified

# 无日期参数：预览所有待通知实例
python extract_logs.py /path/to/qidian.log

# 无标注的原始北京时间日志（非本项目默认历史日志）
python extract_logs.py /path/to/local-qidian.log --log-timezone Asia/Shanghai --include-notified

# 回归测试（模拟日志与通知服务，无网络请求）
python -m unittest discover -s tests -v
```

`--date` 从旧的“日志字面日期”改为“北京时间的启动日期”；同时指定 `--today-only` 时优先使用 `--date`。`--state-file` 仍可接受以兼容旧调用，但不使用该文件。

实际发送时 `--send` 使用 `BOTTOKEN`/`CHATID`，`--alert-email` 使用 `SMTP_USER`/`SMTP_PASSWORD`/`EMAIL_TO` 环境变量，也可通过旧的命令行参数传入。生产环境避免把凭据直接写进命令历史。

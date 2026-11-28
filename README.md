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
  → 先提交原始日志
  → 按北京时间的启动日切分周归档；周日运行结束后关闭本周
  → 提交周归档，然后处理活动日志和所有受管周归档中的待通知实例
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
├── archive_logs.py             # 合并本次日志、记录来源时区及跨周运行 ID 去重
├── weekly_logs.py              # 周归档、跨周通知重试
├── notified_state.json         # 旧文件可保留，已不参与去重
├── tests/
│   ├── test_timezones.py
│   └── test_weekly_logs.py
└── .github/workflows/
    └── qdjob-daily.yml
```

版本分支仍用于保存 QDjob 可执行文件。主分支不存储私人配置和运行日志。私有数据仓库仍使用原有目录：

```text
QDjob-Data/
├── config.json
├── cookies/
└── logs/
    ├── qidian.log              # 本周活动日志；周日结束后暂不存在
    ├── qidian.log.2026-11-22   # 周一至周日，日期为该周周日
    ├── qidian.log.2026-11-29
    └── legacy/                # 仅在旧日轮转文件与周归档同名时保留旧文件
```

运行时在 `/tmp/qdjob-run` 生成新日志；`/tmp/qdjob-data` 保存私有仓库克隆。程序自身的配置/cookies 回写策略保持不变：本工作流只提交日志，不提交运行目录内被程序修改的私人配置或 cookies。

## 配置和部署

1. 保留或建立私有数据仓库，存放 `config.json`、`cookies/` 等配置。
2. 创建 Fine-grained PAT，仅授权该数据仓库的 `Contents: Read and write` 权限，保存为主仓库的 `DATA_REPO_TOKEN` Secret。
3. 在主仓库 Settings → Secrets and variables → Actions 中配置现有 Secrets：`DATA_REPO_TOKEN`、`BOTTOKEN`、`CHATID`、`SMTPUSER`、`SMTPPASSWORD`、`EMAILTO`。邮件沿用 `smtp.163.com:465`。
4. 在 `.github/workflows/qdjob-daily.yml` 顶部维护 `QDJOB_REPO`、`QDJOB_ASSET`、`DATA_REPO`、`GIT_USER`、`GIT_EMAIL`、`TZ` 和 `LEGACY_LOG_TZ`。如果不需要某个通知渠道，从通知步骤删去对应的 `--send` 或 `--alert-email` 即可；不需要更改其他流程。
5. 对已有项目，把 `extract_logs.py`、`archive_logs.py`、`weekly_logs.py`、`.github/workflows/qdjob-daily.yml`、`README.md` 和 `tests/` 一次性提交到 `main`，保留 `.qdjob_version` 和所有 Secrets。先备份私有数据仓库的日志；无需重写旧日志。可以先运行本地测试，再通过 Actions → QDjob Daily → Run workflow 验证新版本。

## 日志格式与迁移

旧日志没有时区字段：此项目提供的历史样本和上游源码支持将未标注的旧日志视作 UTC。若你曾用不同的系统时区生成未标注日志，必须先确认历史段的真实来源，不能直接套用 UTC。`--log-timezone` 或工作流的 `LEGACY_LOG_TZ` 用于指定无标注历史日志的来源；同一个无标注历史段中存在混合时区时，需先为各段补充正确的边界，程序不能仅从无时区的时间戳自动识别其来源。

新工作流不会改写旧时间戳，而是在追加新日志之前加入独立元数据行，例如：

```text
# QDJOB_RUN timezone=Asia/Shanghai id=123456-1
2026-12-01 00:17:00,123 - Qidian - INFO - QDjob程序启动，当前版本为: v1.4.4
```

标记作用于后续日志，直到下一条运行边界。按启动记录划分运行实例；按北京时间的启动日归属日期，而非按日志末尾日期。即使任务执行跨过 UTC 或北京时间午夜，整个实例仍保持完整。归档时将本次 `qidian.log.YYYY-MM-DD` 按日期排序，再追加当前 `qidian.log`，避免跨午夜轮转切断实例。旧轮转文件不自动导入活动日志，以免重复补发；若确认其中含漏通知且没有重复实例，可以单独用 `extract_logs.py` 处理。不主动删除历史；可按实际需要离线备份和维护大小。

### 周归档约定

按北京时间周一 00:00 至周日 23:59:59 划分自然周，文件名后缀为该周周日（不是 UTC 日期、也不是归档执行当天）。按整个运行的**实际启动日**分配周；即使周日开始、周一结束，也将完整运行放入周日归档。周日有多次运行时依次追加到同一归档。若周日漏跑，下一次具有有效启动记录的运行自动关闭之前的周，不生成没有日志的空归档。周日有效运行完成后，`qidian.log` 被移除，周一新运行自动创建新的 `qidian.log`。

首次启用时，已有累计 `qidian.log` 会按各实例的北京时间启动日分到相应周，已结束的周分别归档，本周仍继续累积直至周日结束。原日志行不改时间、不删除通知标记；为搬迁的未标注历史段增加 `# QDJOB_RUN timezone=UTC id=legacy-...`（实际使用 `LEGACY_LOG_TZ`）。缺少启动行的诊断段以首个可解析时间归属，完全没有时间的段保留并归入本次运行的周。新运行仍使用实际 `GITHUB_RUN_ID-GITHUB_RUN_ATTEMPT`。同一运行 ID 已经存在于活动文件或受管周归档时，不重复追加。

受管归档第一行是 `# QDJOB_WEEK ending=YYYY-MM-DD`，用于区分旧版 Python 按日轮转留下的同名文件。若周归档与旧日文件同名，旧文件原样移到 `logs/legacy/`，遇到重名继续加数字后缀；其他旧日轮转文件保持不变。不自动合并或补发旧日文件，避免与累计日志中重复的实例造成重复通知。所有受管周归档及活动日志均纳入自动通知扫描；周归档不会因为通知失败而阻止关闭，后续运行可以更新历史周文件中的未成功渠道标记。

原始日志、周归档和通知标记分别持久化。周归档步骤成功后才提交该步骤的所有文件变化；若归档过程中出现错误，已提交的原始日志仍留在远端，后续成功运行可重试。上述流程以本工作流的并发组串行化写入；不要让其他工作流或客户端同时改写私有仓库的日志。建议部署前备份私有仓库。归档不删除任何旧日志，通知扫描成本随保留历史增长。

通知状态存放于启动行之后：

- `[NOTIFIED:TG]`：Telegram 接口已接受消息。
- `[NOTIFIED:EMAIL]`：SMTP 服务已接受邮件。
- 旧 `[NOTIFIED]`：兼容历史标记，视为已处理，不自动重发；旧格式无法证明两个渠道都成功。没有实际发送的本地预览不会插入标记。

新通知按渠道独立发送和确认，缺少必要凭据或发送失败不记为成功。Email 仅在存在验证码或未登录失败任务时发送；普通成功任务不会生成邮件。任务最终重试成功时不会因中途失败而触发验证码报警。原始日志和周归档先推送到私有仓库，最后再推送通知标记，后续运行可跨周补发未成功的渠道，不受日期限制。该机制提供可重试的去重，而不是网络故障下严格的 exactly-once：若服务已接受消息但进程或 Git push 在标记持久化前失败，仍可能重复发送；Telegram 超长摘要分片时也存在类似边界。

如果历史 `config.json` 内已有手工填写的、不带时区的 cookies 刷新时间（上游按本地时间做差），切换到北京时间后也应按该字段实际来源做一次性转换。不要把本来已经是北京时间的值再加八小时；本工作流不自动改写隐私配置。

## 手动预览与测试

以下预览不会发送通知，也不会写入标记。要求 Python 3.9+（推荐 3.11+），依赖均来自 Python 标准库和系统时区数据库。

```bash
# 预览指定北京时间日期（含历史已通知实例）
python extract_logs.py /path/to/qidian.log --date 2026-11-27 --include-notified

# 预览今天的所有运行（以北京时间启动日期为准）
python extract_logs.py /path/to/qidian.log --today-only --include-notified

# 无日期参数：预览目录内活动日志和所有受管周归档中的待通知实例
python weekly_logs.py notify /path/to/logs

# 预览指定北京时间日期（跨周归档）
python weekly_logs.py notify /path/to/logs --date 2026-11-27 --include-notified

# 无标注的原始北京时间日志（非本项目默认历史日志）
python extract_logs.py /path/to/local-qidian.log --log-timezone Asia/Shanghai --include-notified

# 回归测试（模拟日志与通知服务，无网络请求）
python -m unittest discover -s tests -v
```

`--date` 从旧的“日志字面日期”改为“北京时间的启动日期”；同时指定 `--today-only` 时优先使用 `--date`。`--state-file` 仍可接受以兼容旧调用，但不使用该文件。

实际发送时 `--send` 使用 `BOTTOKEN`/`CHATID`，`--alert-email` 使用 `SMTP_USER`/`SMTP_PASSWORD`/`EMAIL_TO` 环境变量，也可通过旧的命令行参数传入。生产环境避免把凭据直接写进命令历史。

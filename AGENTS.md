# ReplayCoach 开发交接

ReplayCoach 是本地 MTG Arena 复盘工具，主要覆盖 Standard 排位 BO1。它从 Arena 日志重建对局，在本地 Web 界面展示时间线和场面，并导出供外部 AI 复盘的 Coach Packet。运行时使用 Python 3.11+、标准库 WSGI 和 SQLite。HTML、JavaScript、CSS 随 Python 服务提供，无需前端构建。

## 启动与诊断

macOS 桌面版可以在 Finder 双击 `dist/mac-arm64/ReplayCoach.app`（Intel 芯片为 `dist/mac/ReplayCoach.app`）。构建命令见 [README.md](README.md)。Electron 入口在 `desktop/main.cjs`，它启动随应用打包的 `desktop/server.py`，后者复用现有 WSGI 应用。桌面服务使用随机的本地端口，仅接受 Electron 窗口的请求，并随窗口退出。

macOS 可在 Finder 双击 [Open Replay Coach.command](Open%20Replay%20Coach.command)。脚本会查找 Python 3.11+，启动服务并打开浏览器。也可以从项目根目录手动运行。

```sh
export PYTHONPATH="$PWD/src"
python3.11 -m mtga_replay_coach app --open-browser
```

Windows 可双击 [Open Replay Coach.cmd](Open%20Replay%20Coach.cmd)，它会调用 [Start-ReplayCoach.cmd](Start-ReplayCoach.cmd) 选择 Python 3.11+。也可以在 PowerShell 手动启动。

```powershell
$env:PYTHONPATH = Join-Path $PWD 'src'
py -3.11 -m mtga_replay_coach app --open-browser
```

- 默认地址为 `http://127.0.0.1:8765/`，用 `--port` 切换端口。`/classic` 是旧版界面。`/api/runtime` 可确认进程加载的源码及是否需要重启，`/api/readiness` 可检查启动条件。
- 在 MTG Arena 的 Settings → Account 中打开 **Detailed Logs**，然后重启 Arena 并打一局。ReplayCoach 自动从 macOS 的 `~/Library/Logs/Wizards Of The Coast/MTGA` 或 Windows 的 `%USERPROFILE%\AppData\LocalLow\Wizards Of The Coast\MTGA` 查找 `Player.log` 和 `Player-prev.log`。界面和 CLI 也接受自定义日志路径。
- 可用 `python3.11 -m mtga_replay_coach --help` 查看命令。`doctor` 检查本地卡库、数据库和日志条件。`validate` 默认汇报 Standard 排位 BO1 败局的解析覆盖，使用 `--include-wins` 纳入胜局。

## 按任务找代码

以下模块都位于 [`src/mtga_replay_coach/`](src/mtga_replay_coach/) 下。

| 任务 | 入口与职责 |
| --- | --- |
| 命令、页面和 API | `cli.py` 注册命令。`web_app.py` 的 `ReplayCoachApp` 处理 WSGI 路由和导入。文件后半段内嵌新版及旧版页面资源。 |
| 原始日志和对局解析 | Web 导入先由 `archiver.py` 生成带 SHA-256 的 gzip 归档，再从归档解析。`log_parser.py` 的 `ArenaLogParser` 拆分日志，`GameGrouper` 按 match ID 关联 Arena 游戏引擎（GRE）消息。`card_catalog.py` 用 Arena ID 补充卡名和规则文字。 |
| 时间线、场面与规则分析 | `reducer.py` 生成事件时间线，`snapshots.py` 还原盘面，`fidelity.py` 补充开局信息和证据缺口。`evidence.py`、`validation.py` 统计覆盖，`analysis.py` 找关键决策，`serializers.py` 组织 API 数据结构。 |
| SQLite、重解析和维护 | `storage.py` 的 `ReviewStore` 管理 schema、对局详情、缓存及版本。`versioning.py` 比较新旧证据覆盖，供重跑时决定是否提升为当前版本。`maintenance.py` 处理压缩和重复数据整理。 |
| 外部数据 | `untapped.py` 发现并匹配外部回放。`knowledge.py` 维护环境快照，`meta_match.py` 做套牌匹配。 |
| 报告和 AI 导出 | `reporting.py` 输出 Markdown 报告。`coach_packet.py` 生成脱敏 JSON 和 ZIP，`privacy.py` 提供预览，`release_gates.py` 校验 ZIP 可复现性、脱敏、文件哈希、快照往返和决策证据覆盖。 |

处理对局复盘时遵循 [复盘分析规范](docs/coach/analysis-standard.md)。应用内 AI 和 Coach ZIP 共用 `coach_review.py` 中的分析流程。

## 数据与维护

- [paths.py](src/mtga_replay_coach/paths.py) 集中定义默认路径。`.cache/cards-arena.json` 是可重建卡库，`.data/replay-coach.sqlite3` 是数据库，`.data/raw-logs/`、`.data/exports/`、`.data/backups/` 分别存放原始归档、导出和应用备份。日志与数据库可能包含玩家身份或本机路径，回归样本优先使用合成或脱敏数据。
- [card_catalog.py](src/mtga_replay_coach/card_catalog.py) 在 macOS 的 Steam 默认安装路径和 Windows 的既有安装路径发现 Arena SQLite 卡库。导入时按源路径、文件大小和修改时间判断是否刷新，刷新失败时继续使用上一次可用缓存。本地卡库和可用缓存都缺失时，自动构建才会下载 MTGJSON Standard。自定义安装目录可用 `python3.11 -m mtga_replay_coach build-card-db /path/to/Raw_CardDatabase_xxx.mtga` 手动构建。
- 在临时目录下使用 `create_app(store=ReviewStore(temp_db))` 做 API 验证。`compact-store` 和 `compress-store` 默认是预演，`--apply` 会改动数据库或归档文件，并默认在项目上一级的 `.dev-backups/` 下备份数据库。
- 原始归档用于重解析。修改解析器或存储时，用旧日志或已有 SQLite 副本验证兼容性。保留观察到的局内证据与环境数据的区别，证据缺失时保留缺失标记。

## 改动后怎么验证

界面文案的默认语言为简体中文。静态 Web 文案在 `locale_zh_cn.py` 的 `WEB_MESSAGES` 中维护，HTML 使用 `@@nav.review@@`，共享 JavaScript 使用 `t("nav.review")`。动态值通过具名参数传入，并在写入 HTML 前转义。新版和经典版共用模板和目录，组件判断使用 ID、类或数据属性。

`localization.py` 在呈现旧复盘时识别解析器写出的摘要格式，再按语言目录填入回合、区域和原始卡名。新增语言时沿用现有键和格式参数，并补齐目前仍在页面动态文案、CLI、桌面菜单和导出模块中的文字。解析器、数据库、原始 API 和复盘包证据继续使用原始事件值，卡名、卡牌类别和规则文字使用英文。

```sh
python3.11 -m mtga_replay_coach doctor
python3.11 -m mtga_replay_coach parse /path/to/Player.log --redact-names
python3.11 -m mtga_replay_coach validate /path/to/Player.log --include-wins
python3.11 -m unittest discover -s tests
```

- 卡库更新的回归测试位于 `tests/`。解析改动可先用一个脱敏或合成对局检查结果、时间线、快照和证据警告。修改导入或存储时，再用临时库验证重复导入和重启后读取。
- 导出改动可调用 `validate_coach_packet_release(...)`，检查实际 ZIP 的 `START-HERE.json`、`arena-log-replay.json` 和 `packet-manifest.json`。改 Web 页面时同时冒烟测试 `/` 和 `/classic`。

## 已知接手事项

- 源码启动可读取卡库。当前构建出的 wheel 缺少卡库和 `data/removal_classifier_seed.json`。若走安装包发布，需验证安装后的数据文件与默认路径。
- Coach ZIP 的 GET 路由会写入导出，环境快照过期或缺失时还会尝试刷新 Untapped。改路由或做离线测试时覆盖这两条行为。
- Windows 的 `Restart-ReplayCoach.cmd` 会把回退命令 `py -3` 整体加引号。`Stop-ReplayCoach.ps1` 会按端口终止监听进程树。验证这些脚本前，先核对端口归属。

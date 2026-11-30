# ReplayCoach

**ReplayCoach 是面向 MTG Arena 标准排位 BO1 的本地复盘工具。** 导入 Arena 日志后，可以沿时间线查看每个关键时刻的场面，回顾攻防、施法和选目标等决策，也可以把单局证据导出成 Coach Packet，交给 AI 辅助复盘。

界面、命令行和复盘报告默认使用简体中文。卡名、卡牌类别和规则文字使用英文。

## 快速开始

**macOS 桌面版** 在 Finder 双击 `ReplayCoach.app`。应用自带 Python，在独立窗口里运行。关闭窗口即可退出。

从源码运行需要 **Python 3.11 或更新版本**。应用使用 Python 标准库和 SQLite，无需构建前端。

```sh
git clone https://github.com/xiaomingyu-git/mtgacoach.git
cd mtgacoach
```

- **macOS** 在 Finder 双击 [Open Replay Coach.command](Open%20Replay%20Coach.command)，或在项目目录运行 `./Open\ Replay\ Coach.command`。
- **Windows** 双击 [Open Replay Coach.cmd](Open%20Replay%20Coach.cmd)。

启动脚本会打开浏览器。也可以手动访问 `http://127.0.0.1:8765/`。

## 复盘一局

1. 在 Arena 主界面打开 **齿轮 → View Account → Detailed Logs**，开启后重启 Arena，再打一局标准排位。[Arena 官方说明](https://mtgarena-support.wizards.com/hc/en-us/articles/360000726823-Creating-Log-Files-on-PC-Mac-Steam)
2. 保持 ReplayCoach 和 Arena 开启。新打完的标准排位 BO1 对局会自动出现在 **对局** 首页，按对局时间从新到旧排列。补录旧对局时，点首页的 **导入 Arena 日志**。自定义路径填在 **设置 → Arena 日志路径**。
3. 点击一条对局记录直接打开复盘。点击时间线事件可以跳到对应的场面快照，查看当时的信息和关键决策。
4. 在复盘页点 **开始分析**，用本机已登录的 Codex CLI 复盘这一局。Codex 会读取脱敏的对局证据、教练提示词和规则与策略资料。页面会显示分析进度，逐段呈现中文报告，完成后自动保存到对应对局。刷新页面或重启应用后，打开这局即可看到已保存的报告。

鼠标移到报告内带点状下划线的卡名上，可以离线查看 Arena 客户端已下载的插画和本地牌文。桌面版内置图片解码器，源码启动时可用 `python3.11 -m pip install '.[arena-art]'` 安装。插画缺失时仍会显示已有的卡牌资料。

也可以在 **导出** 下载脱敏的 Coach Packet ZIP，解压后从 `START-HERE.json` 开始，把相关资料交给你使用的 AI。Codex CLI 可通过 `codex login` 登录，命令安装在自定义位置时可用 `REPLAYCOACH_CODEX_PATH` 指定。

可在 **设置** 刷新 Untapped 环境快照，也可在 **导出** 关联该局的 Untapped 回放，补充复盘上下文。

## 日志和卡库位置

| 平台 | Arena 默认日志目录 | Arena 卡库自动发现 |
| --- | --- | --- |
| macOS | `~/Library/Logs/Wizards Of The Coast/MTGA/` | Steam 默认安装目录 |
| Windows | `%USERPROFILE%\AppData\LocalLow\Wizards Of The Coast\MTGA\` | Steam、Epic Games 和官方客户端的默认安装目录 |

导入时会检查本地卡库是否变化。更新失败时，继续使用上一次可用的缓存。本地卡库和可用缓存均缺失时，应用会尝试用 MTGJSON Standard 建立卡库。

原始日志归档、对局数据库、导出和备份保存在 `.data/`，卡库缓存位于 `.cache/`。源码版将这两个目录保存在项目根目录。macOS 桌面版默认保存在 `~/Library/Application Support/ReplayCoach/`。如需沿用已有项目里的复盘记录，在该位置创建 `data-root.txt`，填入原项目目录的绝对路径，再打开桌面版。Untapped 回放、环境数据和 MTGJSON 卡库下载需要联网。可在 **设置** 中创建和还原本地备份。

## 构建 macOS 桌面版

在 macOS 上用 Node.js 22+ 和 Python 3.11 构建，产物位于 `dist/mac-arm64/ReplayCoach.app`（Apple 芯片）或 `dist/mac/ReplayCoach.app`（Intel 芯片）。构建使用本机架构，并采用供本机运行的临时签名。

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python3.11 -m pip install '.[arena-art]' pyinstaller==6.22.3
npm ci
npm run desktop:build
```

## 命令行与开发

以下命令从项目根目录运行。Windows PowerShell 使用 `$env:PYTHONPATH = 'src'` 并将 `python3.11` 换成你的 Python 3.11+ 命令，例如 `py -3.11`。

```sh
export PYTHONPATH=src
python3.11 -m mtga_replay_coach doctor
python3.11 -m mtga_replay_coach parse --list-defaults
python3.11 -m mtga_replay_coach validate --include-previous-logs --include-wins
python3.11 -m unittest discover -s tests
```

代码入口、数据维护和开发约定见 [AGENTS.md](AGENTS.md)。

应用内 AI 与 Coach ZIP 共用一套[复盘分析规范](docs/coach/analysis-standard.md)，包含共享对话样本的核对结果和回归要求。

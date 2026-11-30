# ReplayCoach

**ReplayCoach 是面向 MTG Arena 标准排位 BO1 的本地复盘工具。** 导入 Arena 日志后，可以沿时间线查看每个关键时刻的场面，回顾攻防、施法和选目标等决策，也可以把单局证据导出成 Coach Packet，交给 AI 辅助复盘。

## 快速开始

需要 **Python 3.11 或更新版本**。应用从源码目录启动，使用 Python 标准库和 SQLite，无需构建前端。

```sh
git clone https://github.com/xiaomingyu-git/mtgacoach.git
cd mtgacoach
```

- **macOS** 在 Finder 双击 [Open Replay Coach.command](Open%20Replay%20Coach.command)，或在项目目录运行 `./Open\ Replay\ Coach.command`。
- **Windows** 双击 [Open Replay Coach.cmd](Open%20Replay%20Coach.cmd)。

启动脚本会打开浏览器。也可以手动访问 `http://127.0.0.1:8765/`。

## 复盘一局

1. 在 Arena 主界面打开 **齿轮 → View Account → Detailed Logs**，开启后重启 Arena，再打一局标准排位。[Arena 官方说明](https://mtgarena-support.wizards.com/hc/en-us/articles/360000726823-Creating-Log-Files-on-PC-Mac-Steam)
2. 在 ReplayCoach 点 **Import → Import Arena logs**。支持自动查找 `Player.log` 和 `Player-prev.log`，自定义安装可在 **Settings → Arena log path** 填写完整日志路径。
3. 在 **Review** 选择一局。点击时间线事件可以跳到对应的场面快照，查看当时的信息和关键决策。
4. 在 **Download** 查看复盘包预览，点 **Export** 下载脱敏的 Coach Packet ZIP。解压后可从 `START-HERE.json` 开始，把相关资料交给你使用的 AI。

**Removal** 根据已导入的对局统计解牌。可在 **Settings** 刷新 Untapped 环境快照，也可在 **Download** 关联该局的 Untapped 回放，补充复盘上下文。

## 日志和卡库位置

| 平台 | Arena 默认日志目录 | Arena 卡库自动发现 |
| --- | --- | --- |
| macOS | `~/Library/Logs/Wizards Of The Coast/MTGA/` | Steam 默认安装目录 |
| Windows | `%USERPROFILE%\AppData\LocalLow\Wizards Of The Coast\MTGA\` | Steam、Epic Games 和官方客户端的默认安装目录 |

导入时会检查本地卡库是否变化。更新失败时，继续使用上一次可用的缓存。本地卡库和可用缓存均缺失时，应用会尝试用 MTGJSON Standard 建立卡库。

原始日志归档、对局数据库、导出和备份保存在本机 `.data/`，卡库缓存位于 `.cache/`。Untapped 回放、环境数据和 MTGJSON 卡库下载需要联网。可在 **Settings** 中创建和还原本地备份。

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

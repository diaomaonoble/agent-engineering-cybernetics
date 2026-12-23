# Agent Engineering Cybernetics (工程控制论多 Agent 闭环控制系统)

<!-- DIRECT_DOWNLOAD_START -->
## 📦 官方免 Git 直链下载（国内朋友可直接下载压缩包，带防篡改 SHA-256 校验）

- **Release 发布页**：https://github.com/diaomaonoble/agent-engineering-cybernetics/releases/tag/v1.0.0
- **压缩包直链（75 KB）**：https://github.com/diaomaonoble/agent-engineering-cybernetics/releases/download/v1.0.0/Agent-Engineering-Cybernetics-v1.0.0.zip
- **校验文件直链**：https://github.com/diaomaonoble/agent-engineering-cybernetics/releases/download/v1.0.0/CHECKSUMS.sha256
- **整包 SHA-256**：`DDFFF629583D275589804B5AD8A5FC8520C5789C7ECC9787699F7768EB1E5F89`

> **免折腾提示**：不需要会用 `git`！直接点上方压缩包直链下载（若网络访问 GitHub 较慢，可开代理或用常用下载器拉取），**落盘后先核对 SHA-256 严格等于 `DDFFF629583D275589804B5AD8A5FC8520C5789C7ECC9787699F7768EB1E5F89`** 再解压；然后把整个解压目录交给你的本机 AI（Claude Code / Antigravity / Cursor / Codex / Hermes / Trae）并复制下方提示词即可全自动跑通！
<!-- DIRECT_DOWNLOAD_END -->


> **Stop letting multi-agent swarms hallucinate "Task Complete!" on half-finished work.**  
> **Inspired by Qian Xuesen's *Engineering Cybernetics* — turn fragile multi-agent prompts into a real closed-loop control system with persistent blackboards, budget/safety governors, independent script sensors, and evidence-gated acceptance.**
>
> **受钱学森《工程控制论》启发的多 Agent 工程闭环控制系统：持久黑板状态机 + 预算与安全执行策略 + 独立脚本传感器 + 证据链门禁，专治多 Agent 长程任务跑飞、虚报完成和断点丢失！**

```text
                    ┌────────────────────────────────────────┐
                    │   Persistent Blackboard & State Engine │
                    │   (blackboard.py + state.py, 66 KB)    │
                    └───────────────────┬────────────────────┘
                                        │
          ┌─────────────────────────────┼─────────────────────────────┐
          ▼                             ▼                             ▼
  Execution Governor            Wave / Leaf Slicer           Independent Sensors
(execution_policy.py)          (ops_scripts/slice_targets)   (ops_scripts/verify_leaf)
 • Budget & retry caps         • Idempotent leaf IDs         • Real byte/schema/hash check
 • Authorization boundaries    • Resumable X/Y manifests     • Quarantines degraded items
 • Fail-closed escalation      • Zero chat-memory reliance   • Re-judges & recuts evidence
```

## What's Inside
- **`cybernetics/state.py` & `blackboard.py`**: Full persistent multi-agent engineering state machine and shared blackboard (checkpointing, continuity recovery, acceptance states).
- **`cybernetics/execution_policy.py`**: Deterministic policy governor enforcing budget ceilings, authorization boundaries, and retry limits.
- **`cybernetics/dashboard/plugin_api.py`**: REST API surface for live control-loop status & human-in-the-loop webhook notifications (configured cleanly via `AEC_NOTIFY_WEBHOOK` / `AEC_NOTIFY_TARGET` env vars).
- **`ops_scripts/`**: Standalone closed-loop wave scripts (`slice_targets.py`, `verify_leaf.py`, `dedupe_corpus.py`, `rejudge_downgraded.py`, `recut_evidence.py`).
- **`tests/`**: Comprehensive automated test suite covering state transitions, blackboard persistence, execution policy, budget safety, continuity, acceptance gates, and API endpoints.

## Quick Start

```bash
git clone https://github.com/diaomaonoble/agent-engineering-cybernetics.git
cd agent-engineering-cybernetics

# Run the built-in test suite
python -m unittest discover -s tests -p "test_state.py" -v
python -m unittest discover -s tests -p "test_blackboard.py" -v
```

> **想让你的 AI 直接套用这套闭环控制系统跑大型多波次任务？** 复制 [PROMPTS_FOR_AI.md](./PROMPTS_FOR_AI.md) 里的提示词即可！

## ⭐ 支持与交流

如果这个工具帮你省下了时间，欢迎顺手点一下右上角的 **⭐ Star** 收藏防走丢，也让更多有需要的朋友看到！  
遇到问题或有改进想法，欢迎直接提 [Issue](https://github.com/diaomaonoble/agent-engineering-cybernetics/issues) 或 PR。

## License
MIT

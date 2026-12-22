# 给 AI 的精准接手提示词（PROMPTS_FOR_AI）

> 适用对象：Claude Code、Antigravity、Hermes、Cursor、Codex 等支持多步骤/子 Agent 编排的 AI。

---

## 场景一：部署并运行工程控制论控制系统自检

```text
请帮我克隆并验证开源项目 Agent Engineering Cybernetics（工程控制论多 Agent 闭环控制系统）：
- 仓库地址：https://github.com/diaomaonoble/agent-engineering-cybernetics

请按以下顺序执行：
1. 克隆仓库，阅读 `README.md` 与 `skills/engineering-cybernetics-ops/SKILL.md`。
2. 对 `cybernetics/` 与 `ops_scripts/` 下全部 Python 文件运行 `python -m py_compile` 确认零语法错误。
3. 运行核心单元测试（`tests/test_state.py`、`tests/test_blackboard.py`、`tests/test_execution_policy.py`、`tests/test_budget_safety.py`）并向我汇报通过率。
```

---

## 场景二：启动一个大型多波次/长程无人值守工程（强制闭环验收）

```text
接下来这个任务体量大、容易中途跑偏或虚报完成，请严格加载 `agent-engineering-cybernetics` 的工程控制论闭环规范来总控执行：
- 任务目标：<描述你的多文件/批量采集/大规模重构目标>
- 预算与安全红线：<如最大重试次数、禁止删除原数据、每波并发上限>

【强制闭环铁律】
1. 动手前先建立落盘的状态黑板（记录目标切片清单与 X/Y 实测进度），绝不靠聊天上下文记进度。
2. 每个子任务完成后，必须用真实脚本探针（参考 `ops_scripts/verify_leaf.py`）校验字节数/结构/哈希，绝不接受子 Agent 口头宣称“已完成”。
3. 发现降级/缺损项立刻隔离进重跑队列（参考 `ops_scripts/rejudge_downgraded.py`），不丢弃、不凑数。
4. 只有当全局验收脚本输出 0 缺失、0 损坏、全部证据落盘时，才能向我宣告项目收尾。
```

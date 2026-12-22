---
name: engineering-cybernetics-ops
description: Closed-loop multi-agent engineering control system inspired by Qian Xuesen's Engineering Cybernetics — blackboard state machine, budget/safety gates, real-script leaf sensors, and evidence-gated acceptance.
---

# Agent Engineering Cybernetics Skill

## Core Control Loop
1. **Plan & Authorize**: Define explicit target slices, budget/step ceilings, and machine-checkable acceptance criteria in `state.py` / `blackboard.py`.
2. **Real Script Sensors (`ops_scripts/verify_leaf.py`)**: Never trust self-reported "looks good" text from subagents. Every leaf task must pass an independent script sensor.
3. **Budget & Safety Policy (`cybernetics/execution_policy.py`)**: Enforce hard ceilings on retries, runaway loops, and risky write scopes.
4. **Quarantine & Continuity (`ops_scripts/rejudge_downgraded.py`, `recut_evidence.py`)**: Persist exact `X/Y` checkpoints to disk so interrupted multi-wave runs resume cleanly without losing completed work.

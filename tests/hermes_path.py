"""Resolve candidate Hermes imports without a machine-specific absolute path."""
import os
import sys
from pathlib import Path


def ensure_hermes_agent_path(plugin_root: Path) -> Path:
    candidates = []
    workspace = os.environ.get("WORKSPACE_ROOT")
    if workspace:
        root = Path(workspace).expanduser().resolve()
        candidates.extend((root, root / "hermes-agent"))
        candidates.extend(parent / "hermes-agent" for parent in root.parents)
    candidates.append(plugin_root.resolve().parents[1] / "hermes-agent")
    for candidate in candidates:
        if (candidate / "hermes_cli").is_dir():
            resolved = str(candidate)
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            return candidate
    raise RuntimeError("Cannot locate hermes-agent; set WORKSPACE_ROOT or install beside the plugin")

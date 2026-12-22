# -*- coding: utf-8 -*-
"""证据窗口重切：把 level=A 且 evidence 偏短的条目，用现有 raw 按引句位置
重切「前后各 pad 字」的连续原文窗口。只读 raw、不联网；默认 dry-run。

用法：
  python recut_evidence.py <采集根>                 # 只报告
  python recut_evidence.py <采集根> --apply         # 写回（先备份）
  python recut_evidence.py <采集根> --apply --wave wave23 --min-ev 1600 --pad 800

约定：
- 只处理 level=A；B/C 不动（降档判断留给人）。
- 写回前把原 items.json 复制到 <leaf>/_bak_<时间戳>/items.json，绝不无备份覆盖。
- 保留原文件缩进（不同波次有 indent=1 与 indent=2 两种）。
- 原件本身短于窗口目标时不硬凑，计入 too_short_source，交人工全录。
- 空 raw_file / 指向目录的条目按 is_file() 跳过，不要把目录当文件读。
"""
import json, sys, shutil, re, collections, datetime
from pathlib import Path

args = sys.argv[1:]
ROOT = Path(args[0]) if args and not args[0].startswith("--") else Path(".")
APPLY = "--apply" in args
ONLY_WAVE = args[args.index("--wave") + 1] if "--wave" in args else None
MIN_EV = int(args[args.index("--min-ev") + 1]) if "--min-ev" in args else 1600
PAD = int(args[args.index("--pad") + 1]) if "--pad" in args else 800
TS = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

stats = collections.Counter()
changed = []


def detect_indent(text: str) -> int:
    m = re.search(r"\n(\s+)\{", text)
    return max(1, len(m.group(1))) if m else 2


for items_path in sorted(ROOT.glob("wave*/leaf_*/items.json")):
    leaf = items_path.parent
    if ONLY_WAVE and leaf.parent.name != ONLY_WAVE:
        continue
    text = items_path.read_text(encoding="utf-8-sig")
    try:
        items = json.loads(text)
    except Exception:
        stats["json_error"] += 1
        continue
    indent, touched = detect_indent(text), 0
    for x in items:
        if x.get("level") != "A":
            continue
        ev = x.get("evidence") or ""
        if len(ev) >= MIN_EV:
            stats["skip_ok"] += 1
            continue
        rf = x.get("raw_file") or ""
        raw_path = leaf / rf if rf else None
        if raw_path is None or not raw_path.is_file():
            stats["raw_missing"] += 1
            continue
        raw = raw_path.read_text(encoding="utf-8", errors="replace")
        q = x.get("quote") or ""
        pos = raw.find(q)
        if pos < 0:  # 换行归一后再试：items.json 多为 LF，raw 常是 CRLF
            raw = raw.replace("\r\n", "\n").replace("\r", "\n")
            pos = raw.find(q.replace("\r\n", "\n"))
        if pos < 0:
            stats["quote_not_found"] += 1
            continue
        window = raw[max(0, pos - PAD): min(len(raw), pos + len(q) + PAD)]
        if len(window) < MIN_EV:
            stats["too_short_source"] += 1  # 原件就短，全录即合规
            continue
        if APPLY:
            x["evidence_prev_len"] = len(ev)
            x["evidence"] = window
            x["evidence_recut"] = {"at": TS, "pad": PAD, "window": len(window)}
            touched += 1
        stats["recut"] += 1
    if APPLY and touched:
        bak = leaf / f"_bak_{TS}"
        bak.mkdir(exist_ok=True)
        shutil.copy2(items_path, bak / "items.json")
        items_path.write_text(json.dumps(items, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
        changed.append((leaf.parent.name, leaf.name, touched))

print("mode:", "APPLY" if APPLY else "DRY-RUN", "| stats:", dict(stats))
if changed:
    print("已写回（含 _bak_%s 备份）:" % TS, changed)
print("下一步：重跑项目验收器，并对照备份确认打回项不是本次重切引入的。")

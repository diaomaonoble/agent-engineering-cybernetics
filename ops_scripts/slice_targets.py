# -*- coding: utf-8 -*-
"""把候选池按主题轮转切片成若干 leaf（零网络、不改已有波次）。

用法：
    python slice_targets.py --candidates wave13_candidates.json --outdir 第二轮/H_怠速采集/wave13 \
        --leaf-size 12 --per-topic 4 [--id-prefix W13] [--dedupe-title] [--force]

为什么要轮转：按查询顺序「捞满 36 条就停」会让第一个查询独吞整波（实测 36 条里 35 条同主题），
主题覆盖等于没做。轮转 = 每轮每个主题最多取 per-topic 条，直到凑满或候选耗尽。

安全：outdir 已存在且里面有 items.json 时直接拒绝（那是已采完的波次，不许覆盖）；
      只有 targets.json 的空壳波次需要 --force 才重切。
"""
import argparse
import json
import pathlib
import re
import sys
from collections import defaultdict, OrderedDict


def dedupe_by_title(cands):
    """同题名（归一化后前 38 字）只留一条，优先非 google 扫描、identifier 较短者。

    IA 一个题名下常有十几个扫描或分卷，不去重直接切波 = 派一整叶重复。
    实测 75 条「未用候选」归一后只剩 44 部作品，单是《Collection des mémoires…》
    一个题名就占 19 个扫描。
    """
    groups = {}
    for c in cands:
        t = re.sub(r"[^a-zà-ÿ ]", " ", (c.get("title") or "").lower())
        key = re.sub(r"\s+", " ", t).strip()[:38]
        groups.setdefault(key, []).append(c)
    picked = []
    for v in groups.values():
        v = sorted(v, key=lambda y: ("google" in (y.get("ia_id") or ""), len(y.get("ia_id") or "")))
        picked.append(v[0])
    return picked, len(cands), len(groups)


def interleave(cands, per_topic):
    buckets = OrderedDict()
    for c in cands:
        buckets.setdefault(c.get("topic") or "NA", []).append(c)
    out = []
    while any(buckets.values()):
        for topic in list(buckets):
            for _ in range(per_topic):
                if buckets[topic]:
                    out.append(buckets[topic].pop(0))
    return out


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", required=True)
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--leaf-size", type=int, default=12)
    ap.add_argument("--per-topic", type=int, default=4)
    ap.add_argument("--id-prefix", default="")
    ap.add_argument("--dedupe-title", action="store_true",
                    help="按题名归一去重，同一部作品只留一个扫描（IA 必需）")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)

    outdir = pathlib.Path(a.outdir)
    if outdir.exists():
        done = list(outdir.glob("leaf_*/items.json"))
        if done:
            print(f"拒绝：{outdir} 下已有 {len(done)} 个 items.json（已采完的波次不许重切）")
            return 2
        if not a.force:
            print(f"拒绝：{outdir} 已存在；确要重切空壳波次请加 --force")
            return 2

    cands = json.loads(pathlib.Path(a.candidates).read_text(encoding="utf-8-sig"))
    if a.dedupe_title:
        cands, hits, works = dedupe_by_title(cands)
        print(f"dedupe-title: {hits} 条命中 -> {works} 部作品（切波按部数，不按命中数）")
    ordered = interleave(cands, a.per_topic)
    topics = defaultdict(int)
    for c in ordered:
        topics[c.get("topic") or "NA"] += 1
    if a.id_prefix:
        for i, c in enumerate(ordered, 1):
            c["id"] = f"{a.id_prefix}-{i:03d}"

    leaves = 0
    for i in range(0, len(ordered), a.leaf_size):
        leaf = outdir / f"leaf_{i // a.leaf_size + 1:02d}"
        (leaf / "raw").mkdir(parents=True, exist_ok=True)
        (leaf / "targets.json").write_text(
            json.dumps(ordered[i:i + a.leaf_size], ensure_ascii=False, indent=1), encoding="utf-8")
        leaves += 1
    print(f"candidates {len(cands)} -> sliced {len(ordered)} in {leaves} leaves "
          f"({a.leaf_size}/leaf) topics {dict(sorted(topics.items()))}")
    if len(ordered) < a.leaf_size:
        print("注意：不足一个叶，别为凑满放宽关键词；候选见底就转写作支撑")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

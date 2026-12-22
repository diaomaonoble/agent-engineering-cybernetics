# -*- coding: utf-8 -*-
"""跨波全库判重：按 ia_id（主键）+ 题名归一（辅键）统计「条数 vs 部数」。只读、零网络。

用法：
    python scripts/dedupe_corpus.py <采集根>
    python scripts/dedupe_corpus.py <采集根> --glob "wave*/leaf_*/items.json" --by-title

判读：
    items      = 全部条目数（不等于文献数）
    unique_keys= 按 ia_id（空则退化为 url 末段）归并后的文献数 → 就是「M 部」
    dup_groups = 同一键出现在多个条目里；extra_copies = 多出来的副本数
    空 ia_id 很高时，先补键再判重，别直接当新增。
"""
import argparse
import collections
import glob
import json
import os
import re
import sys


def norm_title(t):
    t = (t or "").lower()
    t = re.sub(r"[^0-9a-z\u00e0-\u00ff ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:60]


def load_items(path):
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", help="采集根目录（含 wave*/leaf_*/items.json）")
    ap.add_argument("--glob", default="wave*/leaf_*/items.json")
    ap.add_argument("--by-title", action="store_true", help="同时打印题名重复簇")
    ap.add_argument("--limit", type=int, default=20, help="每组最多打印几条")
    a = ap.parse_args()

    pattern = os.path.join(a.root, a.glob)
    files = sorted(glob.glob(pattern))
    if not files:
        print("no items.json matched:", pattern)
        return 2

    by_key = collections.defaultdict(list)
    by_title = collections.defaultdict(list)
    total = empty_ia = 0

    for p in files:
        rel = os.path.relpath(p, a.root)
        try:
            items = load_items(p)
        except Exception as e:  # noqa: BLE001
            print("SKIP", rel, repr(e))
            continue
        for x in items:
            total += 1
            iid = (x.get("ia_id") or "").strip()
            if not iid:
                empty_ia += 1
                iid = "url:" + (x.get("url") or "").strip().rstrip("/").rsplit("/", 1)[-1]
            by_key[iid].append((rel, x.get("id")))
            by_title[norm_title(x.get("title"))].append((rel, x.get("id")))

    dups = {k: v for k, v in by_key.items() if len(v) > 1}
    extra = sum(len(v) - 1 for v in dups.values())
    print("files", len(files), "items", total, "unique_keys", len(by_key),
          "dup_groups", len(dups), "extra_copies", extra, "empty_ia_id", empty_ia)
    for k, v in list(dups.items())[:a.limit]:
        print("  DUP", k, [f"{r}:{i}" for r, i in v][:6])

    if a.by_title:
        td = {k: v for k, v in by_title.items() if k and len(v) > 1}
        print("title_groups", len(td))
        for k, v in list(td.items())[:a.limit]:
            print("  TITLE", k[:50], [f"{r}:{i}" for r, i in v][:6])

    print("NOTE 汇报写「N 条 / M 部」，M = unique_keys；DUP 组按 1 部计")
    return 0


if __name__ == "__main__":
    sys.exit(main())

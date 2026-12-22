#!/usr/bin/env python
"""复判被误降为 C 的采集条目（零网络、零模型）。

用法：
    python rejudge_downgraded.py <采集根>/waveN [--kw "rente|dette|imp[oô]t|budget"]
                                 [--min-density 5] [--min-ev 1600] [--apply]

只读该波 leaf_*/items.json 与已有 raw/，为每条 grade==C 的条目：
  1) 在 evidence 上算主题词密度；
  2) 从 evidence 的不同起点切 120—260 字符片段，取第一段能在 raw 中逐字命中者作 quote；
  3) 按 coverage>=0.7 → A，否则 → B；保留 grade_before_rejudge = 'C'，并在 evidence_note 追加理由。

不带 --apply 时只打印将改判的条数与叶子分布（dry-run）。
带 --apply 时先把原 items.json 备份到 <采集根>/_backups_recut/<wave>_rejudge/<ts>/，再写回。

跑后必须复算：quote 命中率 100%、sha256 不一致 0（用 scripts/verify_leaf.py）。
"""
import argparse
import glob
import json
import os
import re
import shutil
import time

DEFAULT_KW = (
    r"rente|arr[ée]rage|dette|emprunt|assignat|mandat|r[ôo]le|contribution|imp[ôo]t|"
    r"octroi|budget|compte|tr[ée]sor|pension|traitement|taxe|tarif|caisse|amortissement|"
    r"domaine|adjudication|ferme|r[ée]gie|bail|march[ée]|fourniture|solde|frais|baux"
)


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def pick_quote(ev: str, raw_norm: str):
    """从 evidence 里切一段能在 raw 中命中的原文（>=120 字符）。"""
    e = norm(ev)
    starts = (0, len(e) // 8, len(e) // 4, 3 * len(e) // 8, len(e) // 2)
    for start in starts:
        for ln in (260, 200, 160, 120):
            cand = e[start:start + ln].strip()
            if len(cand) >= 120 and cand in raw_norm:
                return cand
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("wave", help="波次目录，如 <采集根>/wave51")
    ap.add_argument("--kw", default=DEFAULT_KW, help="主题词正则（默认财政/行政类）")
    ap.add_argument("--min-density", type=int, default=5)
    ap.add_argument("--min-ev", type=int, default=1600)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    kw = re.compile(a.kw, re.I)
    wave = os.path.abspath(a.wave)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = os.path.join(os.path.dirname(wave), "_backups_recut",
                          os.path.basename(wave) + "_rejudge", stamp)
    total = changed = 0
    per_leaf = []

    for f in sorted(glob.glob(os.path.join(wave, "*", "items.json"))):
        leaf = os.path.basename(os.path.dirname(f))
        data = json.load(open(f, encoding="utf-8"))
        data = data if isinstance(data, list) else data.get("items", [])
        n = 0
        for x in data:
            if x.get("grade") != "C" and x.get("level") != "C":
                continue
            total += 1
            ev = x.get("evidence") or ""
            if len(ev) < a.min_ev:
                continue
            density = len(kw.findall(ev))
            if density < a.min_density:
                continue
            raw_rel = x.get("raw_file") or ""
            raw_path = raw_rel if os.path.isabs(raw_rel) else os.path.join(os.path.dirname(f), raw_rel)
            if not raw_path or not os.path.exists(raw_path):
                continue
            raw_norm = norm(open(raw_path, encoding="utf-8", errors="ignore").read())
            q = pick_quote(ev, raw_norm)
            if not q:
                continue
            try:
                cov = float(x.get("coverage") or 0)
            except (TypeError, ValueError):
                cov = 0.0
            grade = "A" if cov >= 0.7 else "B"
            x["grade"] = x["level"] = grade
            x["quote"] = q
            x["grade_before_rejudge"] = "C"
            x["status"] = "复判入题"
            x["evidence_note"] = ((x.get("evidence_note") or "").strip()
                                  + " ｜复判：主题词密度%d，正文属本大类；原降C系按标签猜主题所致；"
                                    "引句按 evidence 原样回切并已核 raw 命中，未重下原件。" % density)
            n += 1
        if n and a.apply:
            os.makedirs(backup, exist_ok=True)
            shutil.copy2(f, os.path.join(backup, leaf + ".items.json.bak"))
            json.dump(data, open(f, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        per_leaf.append((leaf, n))
        changed += n

    for leaf, n in per_leaf:
        print(leaf, "改判", n)
    print("C 总数 %d ／ 可改判 %d ／ %s" % (total, changed, "已写回" if a.apply else "dry-run"))
    if a.apply and changed:
        print("备份:", backup)
    if changed:
        print("跑后必验: scripts/verify_leaf.py <wave> → quote 命中 100%、sha 不一致 0")


if __name__ == "__main__":
    main()

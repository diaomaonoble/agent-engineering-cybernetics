# -*- coding: utf-8 -*-
"""按金标准口径复算一批 leaf（零网络）。

用法：
    python verify_leaf.py <leaf_dir> [<leaf_dir> ...] [--http N] [--merged <合并候选.json>]

输出每个 leaf 一行摘要：条数 / A·B·C / 字段缺项 / sha 不一致 / 引句未命中 /
占位作者 / 重复题名簇。`--http N` 时再抽 N 条查 archive.org metadata（需联网）。

exit code：任何 sha 不一致或引句未命中断言失败即 1，可当门禁用。

四个固定修正（改脚本时不许退化）：
  1. 引句比对前把 CRLF/CR 归一成 LF（否则真引句会被判未命中）。
  2. evidence 剥掉首部纯中文注释行后再比，另算 200 字切块命中率。
  3. 占位作者（未署名 / Auteur non indiqué 等）与 author_verified=false 单列。
  4. 同题名+同作者归为一个簇，提醒 N 条同篇不代表 N 部独立文献。
  5. A 档但 evidence<1600 单列 ev_short：验收器的 A 判据不含窗口宽度，这条只报警、不改 PASS/FAIL。
  6. 字段名兼容：level/grade、raw_sha256/sha256 视为同义（不同项目的 items.json 两种写法都出现过）。
  7. --merged 查撞库：与合并候选库比 id 与 ia_id，撞车即 FAIL——平行会话各编各号时这是最先咬人的一项。
"""
import hashlib
import json
import pathlib
import re
import sys
import urllib.request

FIELDS = ["id", "title", "author", "year", "url", "status", "quote", "locator", "evidence"]
PLACEHOLDER = ("未署名", "不详", "佚名", "无署名", "未核", "auteur non indiqué", "anonymous")
LEVEL_KEYS = ("level", "grade")
SHA_KEYS = ("raw_sha256", "sha256")


def lvl(x: dict) -> str:
    for k in LEVEL_KEYS:
        if x.get(k):
            return str(x[k]).upper()
    return ""


def sha_of(x: dict) -> str:
    for k in SHA_KEYS:
        if x.get(k):
            return str(x[k])
    return ""
EV_MIN = 1600  # A 档证据窗口下限（引句前后各约 800 字）；低于此值只报警不改 PASS/FAIL
CJK = re.compile(r"[\u4e00-\u9fff]")


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def strip_annotation(evidence: str) -> str:
    lines = norm(evidence).split("\n")
    i = 0
    while i < len(lines) and (not lines[i].strip() or CJK.search(lines[i])):
        i += 1
    return "\n".join(lines[i:])


def chunk_hit_ratio(body: str, raw: str, size: int = 200) -> float:
    chunks = [body[i:i + size] for i in range(0, len(body), size) if body[i:i + size].strip()]
    if not chunks:
        return 0.0
    return sum(1 for c in chunks if c in raw) / len(chunks)


def check_leaf(leaf: pathlib.Path, http: int = 0, merged=None) -> bool:
    items_path = leaf / "items.json"
    if not items_path.exists():
        print(f"{leaf}  MISSING items.json")
        return False
    items = json.loads(items_path.read_text(encoding="utf-8-sig"))
    gaps = {k: sum(1 for x in items if not x.get(k)) for k in FIELDS}
    gaps = {k: v for k, v in gaps.items() if v}
    levels = {}
    for x in items:
        key = lvl(x) or "?"
        levels[key] = levels.get(key, 0) + 1

    sha_bad, quote_bad, ev_weak, ev_short, placeholders, clusters, no_level = [], [], [], [], [], {}, []
    for x in items:
        raw_file = x.get("raw_file") or ""
        raw_path = (leaf / raw_file)
        if not raw_path.exists():
            sha_bad.append(f"{x.get('id')}:raw_missing")
            continue
        blob = raw_path.read_bytes()
        if hashlib.sha256(blob).hexdigest() != sha_of(x):
            sha_bad.append(x.get("id"))
        raw = norm(blob.decode("utf-8", "replace"))
        quote = norm(x.get("quote") or "")
        if quote and quote not in raw:
            quote_bad.append(x.get("id"))
        evidence = x.get("evidence") or ""
        if evidence:
            body = strip_annotation(evidence)
            if body.strip() and body.strip() not in raw and chunk_hit_ratio(body, raw) < 0.9:
                ev_weak.append(x.get("id"))
        ev_len = len(norm(x.get("evidence") or ""))
        if lvl(x) == "A" and ev_len < EV_MIN:
            ev_short.append(f"{x.get('id')}:{ev_len}")
        author = (x.get("author") or "").lower()
        if any(p in author for p in PLACEHOLDER) or x.get("author_verified") is False:
            placeholders.append(x.get("id"))
        if not lvl(x):
            no_level.append(x.get("id"))
        key = ((x.get("title") or "")[:60].lower(), (x.get("author") or "")[:20].lower())
        clusters.setdefault(key, []).append(x.get("id"))
    dups = [v for v in clusters.values() if len(v) > 1]

    net = ""
    if http:
        codes = []
        for x in items[:http]:
            iid = (x.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
            url = f"https://archive.org/metadata/{iid}"
            try:
                with urllib.request.urlopen(url, timeout=40) as r:
                    codes.append(f"{iid}={r.status}")
            except Exception as exc:  # 网络问题只报不判死
                codes.append(f"{iid}=ERR({type(exc).__name__})")
        net = " http[" + ", ".join(codes) + "]"

    id_col, ia_col = [], []
    if merged:
        mids, mias = merged
        for x in items:
            if str(x.get("id")) in mids:
                id_col.append(x.get("id"))
            if str(x.get("ia_id")) in mias:
                ia_col.append(x.get("id"))

    ok = not sha_bad and not quote_bad and not id_col and not ia_col
    print(
        f"{leaf}  n={len(items)} "
        f"A{levels.get('A', 0)}/B{levels.get('B', 0)}/C{levels.get('C', 0)} "
        f"gaps={gaps or 0} sha_bad={len(sha_bad)} quote_bad={len(quote_bad)} "
        f"ev_weak={len(ev_weak)} ev_short={len(ev_short)} author_placeholder={len(placeholders)} "
        f"dup_clusters={len(dups)} id_collision={len(id_col)} ia_collision={len(ia_col)} no_level={len(no_level)}"
        f"{net}  -> {'PASS' if ok else 'FAIL'}"
    )
    for label, bad in (("sha_bad", sha_bad), ("quote_bad", quote_bad), ("ev_weak", ev_weak), ("ev_short", ev_short),
                       ("author_placeholder", placeholders), ("dup_clusters", dups),
                       ("id_collision", id_col), ("ia_collision", ia_col), ("no_level", no_level)):
        if bad:
            print(f"    {label}: {bad if len(bad) <= 12 else str(bad[:12]) + ' ...'}")
    return ok


def load_merged(path: str):
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8-sig"))
    rows = data if isinstance(data, list) else data.get("items", [])
    mids = {str(r.get("id")) for r in rows if r.get("id")}
    mias = {str(r.get("ia_id")) for r in rows if r.get("ia_id")}
    return mids, mias


def main(argv: list) -> int:
    http = 0
    merged = None
    if "--merged" in argv:
        i = argv.index("--merged")
        merged = load_merged(argv[i + 1])
        del argv[i:i + 2]
    if "--http" in argv:
        i = argv.index("--http")
        http = int(argv[i + 1])
        del argv[i:i + 2]
    dirs = [pathlib.Path(a) for a in argv]
    if not dirs:
        print(__doc__)
        return 2
    results = [check_leaf(d, http, merged) for d in dirs]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

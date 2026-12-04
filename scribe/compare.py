"""和会议软件自己的转录比对：补回本地断音段、列出本地可能漏掉的话。只读文字，不调 AI、不花钱。

来源：腾讯会议录制转写、飞书妙记自动取（`fetch`）；Teams 给录制页链接（scribe/stream.py）或下载的 .vtt（`scribe compare <meta> <链接或文件>`）。
ponytail: Teams 不按会议自动找——录制在各组织者网盘、跨组织的会 Recap 拒绝访问（11-04 实测），要人给链接；只收 VTT，要 docx 时再加。
"""
import json
import re

CUE = re.compile(r"(\d+):(\d\d):(\d\d)[.,]\d+\s*-->\s*(\d+):(\d\d):(\d\d)[.,]\d+[^\n]*\n(.+?)(?:\n\s*\n|\Z)", re.S)
WINDOW = 25  # 两边时间轴和断句都不齐，前后这么多秒内找得到就算本地有
MIN_BIGRAMS = 6  # 太短的（嗯、对对）不判漏
MISS_BELOW = 0.25
MATCH_AT = 0.15  # 整体重合低于这个数，说明对不上（不是这场会，或 Teams 转成了另一种语言）


def fetch(cfg: dict, m) -> dict | None:
    """{"source", "cues"}，有缓存用缓存；还没出转录返回 None，不缓存（`scribe compare` 再取）。"""
    from . import config, feishu, tencent
    if m.f("compare.json").exists():
        return json.loads(m.f("compare.json").read_text())
    if m.f("teams.vtt").exists():
        got = {"source": "Teams 转录", "cues": parse_vtt(m.f("teams.vtt").read_text())}
    elif tencent.is_tencent(m) and config.get_key("tencent"):
        got = {"source": "腾讯会议转写", "cues": tencent.transcript(cfg, m)}
    elif feishu.is_feishu(m):
        got = {"source": "飞书妙记", "cues": feishu.transcript(m)}
    else:
        return None
    if not got["cues"]:
        return None
    m.f("compare.json").write_text(json.dumps(got, ensure_ascii=False))
    return got


def parse_vtt(text: str) -> list[dict]:
    out = []
    for g in CUE.findall(text.replace("\r\n", "\n") + "\n\n"):
        body = " ".join(g[6].split("\n"))
        who = re.search(r"<v\s+([^>]+)>", body)
        out.append({"t": int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]),
                    "who": who.group(1).strip() if who else "",
                    "text": re.sub(r"<[^>]+>", "", body).strip()})
    return [x for x in out if x["text"]]


def bigrams(s: str) -> set[str]:
    s = re.sub(r"[\W_]+", "", s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _near(index: dict[int, set[str]], t: float) -> set[str]:
    b = int(t) // WINDOW
    return index.get(b - 1, set()) | index.get(b, set()) | index.get(b + 1, set())


def _best_offset(cues: list[dict], index: dict[int, set[str]]) -> tuple[int, float]:
    """Teams 时间轴从开始转录算，录音从开录算：平移到文字重合最多。±1 小时、5 秒一档。"""
    grams = [(c["t"], bigrams(c["text"])) for c in cues]
    total = sum(len(g) for _, g in grams) or 1
    best, score = 0, -1
    for off in range(-3600, 3601, 5):
        s = sum(len(g & index.get(int(t + off) // WINDOW, set())) for t, g in grams)
        if s > score:
            best, score = off, s
    return best, sum(len(g & _near(index, t + best)) for t, g in grams) / total


def _refine(cues: list[dict], lines: list[dict], off: int, matched: float) -> tuple[int, float]:
    """桶粒度只能定到 ±WINDOW 秒，断音段要按秒归属：用文字几乎一样的句子对，取时间差中位数。"""
    grams = [(x["t"], bigrams(x["text"])) for x in lines]
    diffs = []
    for c in cues:
        g = bigrams(c["text"])
        if len(g) < MIN_BIGRAMS:
            continue
        hits = [(len(g & lg) / len(g), t) for t, lg in grams if abs(t - c["t"] - off) <= 2 * WINDOW]
        if hits and (top := max(hits))[0] >= 0.5:
            diffs.append(top[1] - c["t"])
    return (round(sorted(diffs)[len(diffs) // 2]) if diffs else off), matched


def run(cues: list[dict], lines: list[dict], dead: list) -> dict:
    if not lines:
        return {"cues": len(cues), "matched": 0, "offset": 0, "error": "本地逐字稿是空的", "gap_fill": [], "missing": []}
    index: dict[int, set[str]] = {}
    for x in lines:
        index.setdefault(int(x["t"]) // WINDOW, set()).update(bigrams(x["text"]))
    off, _ = _refine(cues, lines, *_best_offset(cues, index))
    lo, hi = min(x["t"] for x in lines) - WINDOW, max(x["t"] for x in lines) + WINDOW
    cues = [c for c in cues if lo <= c["t"] + off <= hi]  # 对方录得比本地长（11-03 录制早 2 小时开始），本地没录的时段不算漏
    grams = [(c["t"] + off, bigrams(c["text"])) for c in cues]
    matched = sum(len(g & _near(index, t)) for t, g in grams) / (sum(len(g) for _, g in grams) or 1)
    res = {"cues": len(cues), "matched": round(matched, 2), "offset": off}
    if matched < MATCH_AT:
        return {**res, "error": "文字对不上，可能不是这场会，或转录成了另一种语言", "gap_fill": [], "missing": []}
    fill, miss = [], []
    for c in cues:
        t = c["t"] + off
        item = {"t": t, "who": c["who"], "text": c["text"]}
        g = bigrams(c["text"])
        if any(a - 2 <= t <= b + 2 for a, b in dead):
            fill.append(item)
        elif len(g) >= MIN_BIGRAMS and len(g & _near(index, t)) / len(g) < MISS_BELOW:
            miss.append(item)
    return {**res, "gap_fill": fill, "missing": miss}

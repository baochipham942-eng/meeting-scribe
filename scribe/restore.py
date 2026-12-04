"""录音和处理结果没了、只剩 Obsidian 纪要的会，从纪要补回网页列表（用户 11-30：10-23～10-29 那批记录文件丢了）。

只补做过 AI 分析的（纪要里有「一句话结论」）。补出来的会 meta.restored=true：没有录音、没有转写，
不能重新处理或重新分析（pipeline.process 会拒绝），AI 分析页直接显示纪要原文。"""
import json
import re
from datetime import datetime
from pathlib import Path

from . import config

LINK = re.compile(r"\[\[#\^t\d+\\?\|([\d:]+)\]\]")  # [[#^t1524\|15:24]] → 15:24
SKIP = ("参会人", "发言分布", "逐字稿", "未归入的截图", "会中截图")  # 不是 AI 分析的段


def _sections(text: str) -> list[tuple[str, str]]:
    parts = re.split(r"^## ", text, flags=re.M)
    return [(p.split("\n", 1)[0].strip(), p.split("\n", 1)[1] if "\n" in p else "") for p in parts[1:]]


def _bullets(body: str) -> list[str]:
    return [LINK.sub(r"[\1]", x[2:]).removeprefix("[ ] ").removeprefix("[x] ").strip()
            for x in body.splitlines() if x.startswith("- ")]


def parse(md: Path) -> dict | None:
    """纪要 → {meta, result}；没有 frontmatter 或没做过 AI 分析返回 None。"""
    text = md.read_text()
    fm = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not fm:
        return None
    head = dict(re.findall(r"^(\w+): (.*)$", fm.group(1), re.M))
    secs = _sections(text)
    if not any(h == "一句话结论" for h, _ in secs):
        return None
    start = datetime.strptime(head["date"], "%Y-%m-%d %H:%M").astimezone()
    stop = start.timestamp() + int(head.get("duration_min") or 0) * 60
    h1 = re.search(r"^# (.*?) · \d{4}-\d{2}-\d{2} \d{2}:\d{2}", text, re.M)
    tags = json.loads(head.get("tags") or "[]") if head.get("tags", "").startswith("[") and '"' in head["tags"] else []
    keep = [(h, b) for h, b in secs if not h.startswith(SKIP)]
    by = dict(keep)
    todos = [{"text": t, "mine": True} for t in _bullets(by.get("我的待办", ""))]
    todos += [{"text": t.split(" —— ")[0], "owner": t.split(" —— ")[1] if " —— " in t else ""}
              for t in _bullets(by.get("待办", ""))]
    summary = {
        "title": h1.group(1) if h1 else head.get("title", "").strip('"'),
        "types": [t.removeprefix("会议类型/") for t in tags if t.startswith("会议类型/")],
        "tldr": _bullets(by.get("一句话结论", "")),
        "decisions": [{"text": t} for t in _bullets(by.get("已定", ""))],
        "open_questions": [{"text": t} for t in _bullets(by.get("没定 / 待确认", ""))],
        "todos": todos,
        "md": LINK.sub(r"[\1]", "\n".join(f"## {h}\n{b.rstrip()}\n" for h, b in keep)),
    }
    meta = {"appName": head.get("app", ""), "title": head.get("title", "").strip('"'),
            "participants": json.loads(head.get("participants") or "[]"),
            "startedAt": start.isoformat(), "stoppedAt": datetime.fromtimestamp(stop).astimezone().isoformat(),
            "files": {}, "restored": True, "restored_from": str(md)}
    return {"meta": meta, "result": {"mode": "ai", "restored": True, "tags": [], "names": {}, "summary": summary}}


def run(cfg: dict, dry: bool = False) -> list[str]:
    rec = config.path(cfg, "recordings_dir")
    have = {p.read_text().strip() for p in rec.glob("*_meta.done")}
    out = []
    for md in sorted(config.out_dir(cfg).glob("*.md")):
        if str(md) in have or not (got := parse(md)):
            continue
        t = datetime.fromisoformat(got["meta"]["startedAt"])
        base = f"{t:%Y%m%d_%H%M}00"
        while (rec / f"{base}_meta.json").exists():  # 同一分钟已有一场（切开的会）：秒数顺延
            base = base[:-2] + f"{int(base[-2:]) + 1:02d}"
        out.append(f"{base}  {md.name}")
        if dry:
            continue
        (rec / f"{base}_result.json").write_text(json.dumps(got["result"], ensure_ascii=False))
        (rec / f"{base}_meta.done").write_text(str(md))
        (rec / f"{base}_meta.json").write_text(  # 最后写：列表只认 meta.json，写一半不会冒出半场会
            json.dumps(got["meta"], ensure_ascii=False, indent=2))
    return out

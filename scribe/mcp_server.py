"""会议 MCP：让 WorkBuddy 等客户端读本机的会议逐字稿和纪要来回答问题。

挂在管理页同一个服务上（http://127.0.0.1:8767/mcp），只读、只听本机。
分工：录音、转写、认人在本工具里闭环；问问题、跨会分析交给接入它的 AI 客户端。
"""
import re
from datetime import datetime, timedelta

from mcp.server.mcpserver import MCPServer

from . import config, pipeline

mcp = MCPServer("meeting-scribe", instructions=(
    "本机会议录音转出的逐字稿和纪要（带说话人姓名、结论、待办）。先用 list_meetings 或 search_meetings 找到会，"
    "再用 get_meeting 读全文。引用时注明会议名、日期和发言时间点。"))


def _done(days: int):
    since = datetime.now().astimezone() - timedelta(days=days)
    for m in pipeline.meetings(config.load()):
        if m.start < since:
            break  # meetings() 从新到旧
        if (p := m.transcript_path()) and p.exists():
            yield m, p


def _row(m) -> dict:
    return {"id": m.base, "title": m.meta.get("title", ""), "date": f"{m.start:%Y-%m-%d %H:%M}",
            "minutes": m.minutes, "app": m.meta.get("appName", ""), "attendees": m.attendees[:30]}


@mcp.tool()
def list_meetings(days: int = 14, keyword: str = "") -> list[dict]:
    """列出最近 days 天已转写的会议（从新到旧）。keyword 只按会议名和参会人过滤，查内容用 search_meetings。"""
    k = keyword.lower()
    return [_row(m) for m, _ in _done(days)
            if not k or k in m.meta.get("title", "").lower() or any(k in a.lower() for a in m.attendees)]


SPELLED = re.compile(r"(?<![A-Za-z])[A-Za-z](?: [A-Za-z](?![A-Za-z]))+")


@mcp.tool()
def search_meetings(query: str, days: int = 90, max_hits: int = 40) -> list[dict]:
    """在最近 days 天的会议全文（纪要 + 逐字稿）里找含 query 的行，返回会议 id、会议名、日期和命中的行（前后各带一行）。
    多个词用空格分开，行里全部出现才算命中。"""
    # 英文/数字按整词（搜 UAT 别命中 evaluate），中文按子串
    pats = [re.compile(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])" if w.isascii() else re.escape(w), re.I)
            for w in query.split() if w]
    hits = []
    for m, p in _done(days):
        lines = p.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            flat = SPELLED.sub(lambda g: g[0].replace(" ", ""), line)  # 转写常把缩写拆成「U A T」
            if pats and all(x.search(flat) for x in pats):
                hits.append({"id": m.base, "title": m.meta.get("title", ""), "date": f"{m.start:%Y-%m-%d}",
                             "text": "\n".join(lines[max(0, i - 1):i + 2])})
                if len(hits) >= max_hits:
                    return hits
    return hits


@mcp.tool()
def get_meeting(id: str, offset: int = 0, limit: int = 30000) -> dict:
    """读一场会的全文 Markdown（参会人、发言分布、纪要、待办、逐字稿）。太长时按字符分页：
    返回 next_offset 不为空就用它接着读。"""
    for m in pipeline.meetings(config.load()):
        if m.base == id:
            p = m.transcript_path()
            if not p or not p.exists():
                return {"error": "这场会还没转写完"}
            text = p.read_text(encoding="utf-8")
            end = offset + limit
            return {**_row(m), "text": text[offset:end], "next_offset": end if end < len(text) else None}
    return {"error": f"没有会议 {id}，先用 list_meetings 查 id"}


# ---------- 接入引导：写进 WorkBuddy 的 MCP 配置 ----------

NAME = "meeting-scribe"


def wb_config_path():
    from pathlib import Path
    return Path.home() / ".workbuddy" / "mcp.json"


def entry(port: int = 8767) -> dict:
    return {"type": "streamableHttp", "url": f"http://127.0.0.1:{port}/mcp", "timeout": 120000}


def wb_status(port: int = 8767) -> dict:
    import json
    p = wb_config_path()
    cur = (json.loads(p.read_text(encoding="utf-8")).get("mcpServers") or {}).get(NAME) if p.exists() else None
    return {"workbuddy": p.parent.exists(), "path": str(p), "installed": bool(cur and cur.get("url") == entry(port)["url"]
                                                                              and not cur.get("disabled")),
            "snippet": {"mcpServers": {NAME: entry(port)}}}


def wb_install(port: int = 8767) -> dict:
    """把本工具加进 WorkBuddy 的 MCP 配置；先备份原文件，只增改自己这一项，别的不动。"""
    import json
    import shutil
    p = wb_config_path()
    if not p.parent.exists():
        raise RuntimeError("没找到 WorkBuddy（~/.workbuddy 不存在），先安装并登录 WorkBuddy")
    cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if p.exists():
        shutil.copy2(p, p.with_name(f"mcp.json.bak-scribe-{datetime.now():%Y%m%d%H%M%S}"))
    cfg.setdefault("mcpServers", {})[NAME] = entry(port)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return wb_status(port)

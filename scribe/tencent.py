"""腾讯会议：按录音时间找到那场会，拉元宝纪要里的发言人和分段，给认人当证据。

走腾讯会议官方 MCP（个人令牌，钥匙串 meeting-scribe / tencent）。参会成员、受邀人接口只对会议创建者开放
（10-26 实测别人发起的会报 9042 无权限），元宝纪要不受限：概览里有「发言人：A、B、C」，
滚动纪要每约 2 分钟一段，带这段的发言人。
"""
import json
import re
from datetime import datetime, timedelta

from . import config
from .pipeline import Meeting, http

URL = "https://mcp.meeting.tencent.com/mcp/wemeet-open/v1"
SKILL_VERSION = "v1.0.15"  # 官方 Skill 包 config.json 里的版本，服务端按它判断兼容


def is_tencent(m: Meeting) -> bool:
    return m.meta.get("appName") == "Tencent Meeting"


def call(cfg: dict, name: str, args: dict) -> dict:
    tok = config.get_key("tencent")
    if not tok:
        raise RuntimeError("没配腾讯会议令牌：scribe set-key tencent（在 meeting.tencent.com/ai-skill.html 复制）")
    r = http(cfg).post(URL, timeout=30, headers={"X-Tencent-Meeting-Token": tok, "X-Skill-Version": SKILL_VERSION},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    r.raise_for_status()
    res = r.json().get("result", {})
    if "error" in res:  # 外层 JSON-RPC 包着一层，参数错在里面
        raise RuntimeError(res["error"].get("message", str(res["error"])))
    d = json.loads(res["content"][0]["text"])
    d = d.get("data", d)  # 11 月起多包一层 {_meta, data:{body}}，没拆时列表永远是空的、纪要一直拿不到
    body = d.get("body", d)
    body = json.loads(body) if isinstance(body, str) else body
    if "error_info" in body:
        raise RuntimeError(f"{name}: {body['error_info'].get('message')}")
    return body


def _stop(m: Meeting) -> datetime:
    return datetime.fromisoformat(m.meta["stoppedAt"].replace("Z", "+00:00")).astimezone()


def find(cfg: dict, m: Meeting) -> dict | None:
    """录音时间段和哪场腾讯会议重叠最多就是哪场。"""
    a, b = m.start, _stop(m)
    body = call(cfg, "get_user_ended_meetings", {"start_time": (a - timedelta(hours=2)).isoformat(timespec="seconds"),
                                                 "end_time": (b + timedelta(hours=2)).isoformat(timespec="seconds"),
                                                 "page_size": 20})
    best, best_ov = None, 0.0
    for x in body.get("meeting_info_list", []):
        spans = [(datetime.fromisoformat(x["start_time"]), datetime.fromisoformat(x["end_time"]))]
        for r in x.get("records") or []:  # 列表给的是预定时间：11-03 那场订到 19:30，实际开到 21:42，要看录制的真实时段
            s = datetime.fromisoformat(r["media_start_time"])
            spans.append((s, s + timedelta(seconds=_secs(r["duration"]))))
        ov = max((min(b, e) - max(a, s)).total_seconds() for s, e in spans)
        if ov > best_ov:
            best, best_ov = x, ov
    return best


def _secs(ts: str) -> int:
    parts = [int(p) for p in ts.split(":")]
    return sum(p * 60 ** i for i, p in enumerate(reversed(parts)))


def speakers_from_overview(text: str) -> list[str]:
    hit = re.search(r"发言人[：:](.*?)(?:会议摘要|\n|$)", text or "")
    return [n.strip() for n in re.split(r"[、,，/]", hit.group(1)) if n.strip()] if hit else []


def notes(cfg: dict, m: Meeting) -> dict | None:
    """{"subject", "meeting_id", "speakers": [...], "segments": [{"t": 本逐字稿秒数, "speakers": [...], "text"}]}；
    找不到会或还没出纪要返回 None（不缓存，下次重跑再找）。"""
    cache = m.f("tencent.json")
    if cache.exists():
        return json.loads(cache.read_text())
    mt = find(cfg, m)
    if not mt or not mt.get("minutes"):
        return None
    ov = call(cfg, "get_minutes", {"meeting_id": mt["meeting_id"], "overview": True})
    speakers = []
    for x in ov.get("minutes", []):
        speakers += [n for n in speakers_from_overview(x.get("overview", "")) if n not in speakers]
    segments = []
    for mi in mt["minutes"]:
        t0 = datetime.strptime(mi["minute_start_time"], "%Y-%m-%d %H:%M").astimezone()
        token = None
        while True:  # 滚动纪要分页，拉全
            args = {"minute_id": mi["minute_id"], "short_summary": True, "page_size": 100}
            if token:
                args["page_token"] = token
            body = call(cfg, "get_minutes", args)
            for it in body.get("items", []):
                t = (t0 + timedelta(seconds=_secs(it["timestamp"])) - m.start).total_seconds()
                segments.append({"t": round(t), "speakers": it.get("speakers", []), "text": it.get("content", "")})
                speakers += [n for n in it.get("speakers", []) if n not in speakers]
            token = body.get("next_page_token")
            if not body.get("has_more") or not token:
                break
    out = {"subject": mt.get("subject", ""), "meeting_id": mt["meeting_id"], "speakers": speakers,
           "segments": sorted(segments, key=lambda s: s["t"])}
    cache.write_text(json.dumps(out, ensure_ascii=False))
    return out


def transcript(cfg: dict, m: Meeting) -> list[dict]:
    """云录制/文字转写的逐句转写，t 已换算到本录音时间轴。元宝纪要只有摘要，比对要用这个；没录制或没权限返回空。"""
    mt = find(cfg, m)
    out = []
    for r in (mt or {}).get("records") or []:
        if r.get("permission_status") != "can_view" or not r.get("record_file_id"):
            continue
        t0 = (datetime.fromisoformat(r["media_start_time"]) - m.start).total_seconds()
        pid = "0"
        while pid is not None:  # 每页若干段，more 为真就从下一段接着拉
            body = call(cfg, "get_transcripts_details", {"meeting_id": mt["meeting_id"], "record_file_id": r["record_file_id"],
                                                         "pid": pid, "limit": 100})
            paras = body.get("minutes", {}).get("paragraphs") or []
            for p in paras:
                text = "".join(w["text"] for s in p.get("sentences", []) for w in s.get("words", []))
                out.append({"t": round(t0 + p["start_time"] / 1000), "who": (p.get("speaker") or {}).get("user_name", ""), "text": text})
            pid = str(int(paras[-1]["pid"]) + 1) if body.get("more") and paras else None
    return out


def prompt_text(n: dict) -> str:
    """喂给认人那一步的证据：分段时间已换算到本逐字稿时间轴（约 2 分钟一段，时间是粗的）。"""
    segs = "\n".join(f"[{max(s['t'], 0) // 60:02d}:{max(s['t'], 0) % 60:02d}] {'、'.join(s['speakers'])}：{s['text'][:80]}"
                     for s in n["segments"])
    return f"腾讯会议「{n['subject']}」元宝纪要，发言人：{'、'.join(n['speakers'])}\n分段（时间已换算到本逐字稿，每段约 2 分钟）：\n{segs}"

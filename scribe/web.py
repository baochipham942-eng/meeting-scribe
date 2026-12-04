"""本地管理页：只监听 127.0.0.1。"""
import hashlib
import json
import shutil
from datetime import datetime
import sys
import threading
import wave
from pathlib import Path

from fastapi import FastAPI, HTTPException
import numpy as np
from fastapi.responses import FileResponse

import contextlib

from . import config, doctor, pipeline, record, recorder, store
from .mcp_server import mcp

PORT = 8767  # cli web 启动时改成实际端口，MCP 接入引导里要用
_mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)


@contextlib.asynccontextmanager
async def _lifespan(_):
    async with mcp.session_manager.run():  # 挂在子应用上的 MCP 不会自己跑 lifespan，由管理页带起来
        yield


app = FastAPI(lifespan=_lifespan)
STATIC = Path(__file__).parent / "static"
_lock = threading.Lock()  # ponytail: 一次只处理一场，够单人用；要并发再换队列


def _meeting(base: str) -> pipeline.Meeting:
    p = config.path(config.load(), "recordings_dir") / f"{base}_meta.json"
    if Path(base).name != base or not p.exists():  # Windows 上反斜杠也能跳目录
        raise HTTPException(404, "没有这场会")
    return pipeline.Meeting(p)


def _bg(m: pipeline.Meeting, enroll: tuple[str, str] | None = None, ai: bool | None = None) -> None:
    if m.meta.get("restored"):
        raise HTTPException(409, "这场的录音和转写已经没了，只留了纪要，不能重新处理或分析")
    def job():
        with _lock:
            cfg = config.load()
            if enroll:
                pipeline.enroll_tag(cfg, m, *enroll)
            try:
                pipeline.process(cfg, m, log=lambda s: None, ai=ai)
            except Exception:
                pass  # 错误已写进 <base>_error.txt，列表里能看到
    m.f("meta.running").write_text("queued")
    threading.Thread(target=job, daemon=True).start()


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/version")
def version():
    # 单页应用不会整页刷新：页面拿它和自己加载时的版本比，变了就自动刷新，免得一直跑旧代码
    return {"v": int((STATIC / "index.html").stat().st_mtime)}


@app.get("/api/doctor")
def api_doctor():
    return doctor.run(config.load())


# ---------- 设置 ----------

@app.get("/api/config")
def get_config():
    cfg = config.load()
    keys = {n: (f"…{k[-4:]}" if (k := config.get_key(n)) else "") for n in config.KEY_NAMES}
    return {"config": cfg, "keys": keys, "key_names": config.KEY_NAMES}


@app.post("/api/config")
def set_config(body: dict):
    for n, v in (body.pop("keys", None) or {}).items():
        if n in config.KEY_NAMES and v.strip():
            config.set_key(n, v.strip())
    if body.get("config"):
        config.save(body["config"])
    return get_config()


# ---------- 会议 ----------

def _live(cfg: dict) -> list[dict]:
    """正在录的会：录音 App 散会后才把文件搬进录音目录，之前只有临时目录里的 marker 和探针的 _ax.jsonl。"""
    from . import axwatch, tiles
    out = []
    for mk in axwatch.MARKERS.glob("*_recording.marker"):
        base = mk.name.removesuffix("_recording.marker")
        start = datetime.strptime(base, "%Y%m%d_%H%M%S")
        ax = config.path(cfg, "recordings_dir") / f"{base}_ax.jsonl"
        title, names = "", set()
        if ax.exists():
            for line in ax.open():
                for w in json.loads(line)["windows"]:
                    title = title or w["title"].split("|")[0].strip()
                    names |= set(tiles.names_in(w["items"]))
        out.append({"base": base, "title": title or "录音中的会议", "orig_title": title or "录音中的会议", "app": "",
                    "start": f"{start:%Y-%m-%d %H:%M}", "minutes": round((datetime.now() - start).total_seconds() / 60),
                    "participants": sorted(names), "status": "录音中", "error": "", "names": {}, "tags": [],
                    "ai": False, "live": True})
    return out


@app.get("/api/live")
def live_state():
    from . import live
    cfg = config.load()
    base = live.current()
    if not base:
        return {"active": False, "status": live.status}
    st = live.load(cfg, base)
    return {"active": True, "status": live.status, "base": base, "title": st.get("title", ""),
            "minutes": round((datetime.now().timestamp() - st["start"]) / 60),
            "upto": live._ts(min(st["done"].values())), "asks": st["asks"][::-1], "qa": st["qa"][::-1],
            "lines": st["lines"][-40:], "usage": st["usage"], "md": str(live.md_path(cfg)), "skipped": st.get("skipped", ""),
            "notes": st.get("notes", [])}


@app.post("/api/live/note")
def live_note(body: dict):
    from . import live
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "速记是空的")
    try:
        return live.note(config.load(), text)
    except Exception as e:
        raise HTTPException(400, str(e)[:200])


@app.get("/api/ask")
def ask_all_history():
    from . import live
    return live.ask_all_history(config.load())


@app.post("/api/ask")
def ask_all(body: dict):
    """跨会问答：「上周和 Mia 定了什么」。"""
    from . import live
    q = (body.get("q") or "").strip()
    if not q:
        raise HTTPException(400, "问题是空的")
    try:
        return live.ask_all(config.load(), q)
    except Exception as e:
        raise HTTPException(500, str(e)[:300])


@app.post("/api/live/force")
def live_force():
    from . import live
    try:
        live.force(config.load())
    except Exception as e:
        raise HTTPException(400, str(e)[:200])
    return {"ok": True}


@app.post("/api/live/ask")
def live_ask(body: dict):
    from . import live
    q = (body.get("q") or "").strip()
    if not q:
        raise HTTPException(400, "问题是空的")
    try:
        return live.ask(config.load(), q)
    except Exception as e:
        raise HTTPException(500, str(e)[:300])


@app.post("/api/meetings/{base}/ask")
def meeting_ask(base: str, body: dict):
    from . import live
    q = (body.get("q") or "").strip()
    if not q:
        raise HTTPException(400, "问题是空的")
    try:
        return live.ask_meeting(config.load(), _meeting(base), q)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e)[:300])


@app.post("/api/meetings/{base}/asks")
def meeting_scan_asks(base: str):
    from . import live
    try:
        return live.scan_meeting(config.load(), _meeting(base))
    except Exception as e:
        raise HTTPException(500, str(e)[:300])


@app.get("/api/meetings")
def list_meetings():
    out = _live(config.load())
    for m in pipeline.meetings(config.load()):
        res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
        out.append({"base": m.base, "title": res.get("summary", {}).get("title") or m.meta.get("title", ""),
                    "orig_title": m.meta.get("title", ""), "app": m.meta.get("appName", ""),
                    "start": f"{m.start:%Y-%m-%d %H:%M}", "minutes": m.minutes,
                    "participants": m.meta.get("participants") or [], "status": m.status(),
                    "error": m.f("error.txt").read_text() if m.f("error.txt").exists() else "",
                    "names": res.get("names", {}), "tags": res.get("tags", []), "ai": pipeline.analyzed(m),
                    "types": pipeline.meeting_types(m, res)})
    return out


@app.get("/api/meetings/{base}")
def meeting_detail(base: str):
    m = _meeting(base)
    res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
    lines = pipeline.labeled_lines(m, res) if m.f("asr.json").exists() else []
    tp = m.transcript_path()
    cfg = config.load()
    lv = json.loads(m.f("live.json").read_text()) if m.f("live.json").exists() else {}  # 会中的 @我/提问，散会后留在详情里
    paras = pipeline.paragraphs(cfg, pipeline.named_lines(cfg, m, res)) if lines else []
    names = res.get("names", {})
    groups: dict[str, list[str]] = {}  # 显示名 → 标签；合并后的几个标签放一张卡片
    if any(x["who"] == "我" for x in lines):  # 「我」不在 tags 里（麦克风主讲人自动认），说话人列表也要有自己
        groups[names.get("我") or cfg["me_name"]] = ["我"]
    for tag in res.get("tags", []):
        groups.setdefault(names.get(tag, tag), []).append(tag)
    labels = []
    for shown, tags in groups.items():
        said = [x["text"] for x in lines if x["who"] in tags]
        if not said:  # 句子全被逐句归属拆成子标签（对方F·Mia）后，母标签是空壳：没句子也没音频，不该待确认
            continue
        main = max(tags, key=lambda t: sum(x["who"] == t for x in lines))
        named = shown not in tags  # 显示名不是标签本身 ⇒ 认出了人
        sp = res.get("speakers", {}).get(main) or ({"name": shown, "confidence": "high", "evidence": "麦克风主讲人"} if main == "我" else {})
        labels.append({"tag": "+".join(tags), "tags": tags, "name": shown if named else "",
                       "speaker": sp,
                       "voice": res.get("voice", {}).get(main, []),
                       "lines": len(said),  # 试听播的就是这几句，按时间排，看到的=听到的
                       "sample": " / ".join(x["text"] for x in pipeline.clip_lines(lines, main, max_s=8, min_seg=2))[:160]})
    known = store.known_terms(cfg)
    return {"base": base, "title": res.get("summary", {}).get("title") or m.meta.get("title", ""),
            "orig_title": m.meta.get("title", ""), "status": m.status(), "ai": pipeline.analyzed(m),
            "restored": bool(m.meta.get("restored")),
            "est_tokens": round(m.minutes * 3400, -3),  # 10-23 实测：10 分钟会两次调用约 3.4 万 tokens
            "suspects": res.get("suspects", []),
            "new_terms": [n for n in res.get("summary", {}).get("new_terms", []) if n.get("term") not in known],
            "start": f"{m.start:%Y-%m-%d %H:%M}", "minutes": m.minutes, "app": m.meta.get("appName", ""),
            "participants": [store.canonical(cfg, p) for p in m.attendees], "paras": paras,
            "attendees": pipeline.attendee_groups(cfg, m, res),
            "has_audio": bool(m.wav("mix") and m.wav("mix").exists()),
            "labels": labels, "same": res.get("voice", {}).get("_same", []),
            "talk": pipeline.talk_stats(pipeline.named_lines(cfg, m, res) if lines else [],
                                        [store.canonical(cfg, a) for a in [cfg["me_name"]] + m.attendees]),
            "terms": res.get("terms", []), "new_people": res.get("new_people", []),
            "error": res.get("error", ""), "summary": res.get("summary", {}),
            "summary_error": res.get("summary_error", ""), "usage": res.get("usage", []),
            "transcript": tp.read_text() if tp and tp.exists() else "",
            "transcript_path": str(tp) if tp else "",
            "live": {k: lv.get(k, []) for k in ("asks", "qa", "notes")} | {"usage": lv.get("usage", {})}}


@app.get("/api/meetings/{base}/audio")
def meeting_audio(base: str):
    """整场混音，支持 Range（拖进度、点逐字稿跳播）。"""
    m = _meeting(base)
    w = m.wav("mix")
    if not w or not w.exists():
        raise HTTPException(404, "这场没有混音文件")
    return FileResponse(w, media_type="audio/mp4" if w.suffix == ".m4a" else "audio/wav")


@app.get("/api/meetings/{base}/clip/{tag}")
def meeting_clip(base: str, tag: str):
    m = _meeting(base)
    res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
    lines = pipeline.labeled_lines(m, res)  # 子标签（对方A·Max Yu）只在拆分后的句子里有，读原始转写就是空音频
    tags = tag.split("+")
    # 合并组每个标签各取一点拼起来，总长 8 秒左右够认人
    pcm = np.concatenate([pipeline.clip(m, lines, t, max_s=8 / len(tags), min_seg=2) for t in tags])
    p = m.f(f"clip_{hashlib.md5(tag.encode()).hexdigest()[:8]}.wav")
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.astype(np.int16).tobytes())
    # 落成文件交给 FileResponse：支持 Range 请求，浏览器拖进度/续播不会断
    return FileResponse(p, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.post("/api/meetings/{base}/process")
def reprocess(base: str):
    _bg(_meeting(base))
    return {"ok": True}


@app.post("/api/meetings/{base}/analyze")
def analyze(base: str):
    """重要会议手动点：AI 认人校对 + 统一词 + 纪要 + 校验。"""
    _bg(_meeting(base), ai=True)
    return {"ok": True}


@app.get("/api/record")
def record_status():
    st = record.current()
    return {"recording": bool(st), "started": st and st["started"], "title": st and st["title"],
            "win": sys.platform == "win32"}  # Windows 没有自动录会，这个按钮线上线下都用


@app.post("/api/record")
def record_toggle(body: dict):
    if body.get("action") == "stop":
        meta = record.stop()
        return {"recording": False, "base": meta and meta.name.removesuffix("_meta.json")}
    record.start(body.get("title") or "线下会议")
    return record_status()


@app.get("/api/recorder")
def recorder_status():
    return recorder.status()


@app.post("/api/recorder")
def recorder_set(body: dict):
    try:
        return recorder.set_auto(bool(body.get("auto")), bool(body.get("wechat")))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/meetings/{base}/enroll")
def enroll(base: str, body: dict):
    tag, name = body.get("tag", ""), body.get("name", "").strip()
    if not name:
        raise HTTPException(400, "名字不能为空")
    _bg(_meeting(base), (tag, name))
    return {"ok": True}


# ---------- 人员名单 / 声纹库 ----------

@app.get("/api/people")
def get_people():
    cfg = config.load()
    header, rows = store.people(cfg)
    return {"header": header, "rows": rows, "path": str(config.people_file(cfg))}


@app.post("/api/people")
def set_people(body: dict):
    store.save_people(config.load(), [r for r in body["rows"] if any(c.strip() for c in r)])
    return get_people()


@app.get("/api/wordbanks")
def get_wordbanks():
    cfg = config.load()
    banks = store.wordbanks(cfg)
    return {"banks": [{"name": n, "count": len(ws), "enabled": n in cfg.get("wordbanks", []),
                       "path": str(config.wordbank_dir(cfg) / f"{n}.md")} for n, ws in banks.items()],
            "hotwords": len(pipeline.hotword_list(cfg)), "cap": pipeline.HOTWORD_CAP}


@app.post("/api/terms")
def add_term(body: dict):
    term, meaning = body.get("term", "").strip(), body.get("meaning", "").strip()
    if not term:
        raise HTTPException(400, "名词不能为空")
    store.add_term(config.load(), term, meaning, body.get("source", ""))
    return {"ok": True}


@app.get("/api/voiceprints")
def get_voiceprints():
    cfg = config.load()
    return {"enabled": cfg["voice"]["enabled"],
            "people": [{"name": n, "samples": [{"id": e["id"], "src": e["src"], "at": e["at"],
                                                "audio": bool(e["id"]) and store.sample_wav(cfg, e["id"]).exists()}
                                               for e in v]}
                       for n, v in sorted(store.voiceprints(cfg).items())]}


@app.get("/api/voiceprints/sample/{sid}")
def voiceprint_sample(sid: str):
    p = store.sample_wav(config.load(), sid)
    if not sid.isalnum() or not p.exists():
        raise HTTPException(404, "没有这段音频")
    return FileResponse(p, media_type="audio/wav")


@app.delete("/api/voiceprints/{name}")
def del_voiceprint(name: str, sid: str | None = None):
    store.forget(config.load(), name, sid)
    return get_voiceprints()


@app.delete("/api/meetings/{base}")
def delete_meeting(base: str):
    """删一场会：录音目录里同 base（含拼进来的续录段）的全部文件 + Obsidian 逐字稿 + 截图附件 + 这场自动收录的声纹。
    只删本机；已归档到 storage.archive 的录音不动。"""
    m = _meeting(base)
    cfg = config.load()
    if m.status() == "处理中" or any(x.get("base") == base for x in _live(cfg)):
        raise HTTPException(409, "这场正在录音或处理中，结束后再删")
    tp = m.transcript_path()
    out = config.path(cfg, "output_dir").resolve()
    if tp and tp.resolve().is_relative_to(out):  # 只删逐字稿目录里的，done 里写了别的路径不碰
        tp.unlink(missing_ok=True)
    src = f"{m.meta.get('title', '')} {m.start:%m-%d %H:%M}"  # 同 pipeline 收录声纹时的 src 前缀
    for name, es in store.voiceprints(cfg).items():
        for e in es:
            if e.get("src", "").startswith(src):
                store.forget(cfg, name, e["id"])
    from . import shots
    att = shots.folder(cfg, m)
    if att.is_dir() and att.resolve().is_relative_to(out):
        shutil.rmtree(att)
    # 断线续录拼进来的各段（meta.segments）原录音带的是各段自己的 base，一起删；拆会前的原录音（uncut）就是本 base 的文件
    for b in {base, *(s["base"] for s in m.meta.get("segments") or [])}:
        for p in m.dir.glob(f"{b}_*"):
            p.unlink()
    return {"ok": True}


# ---------- 接入 WorkBuddy（MCP） ----------

@app.get("/api/mcp")
def mcp_status():
    from . import mcp_server
    return mcp_server.wb_status(PORT)


@app.post("/api/mcp/install")
def mcp_install():
    from . import mcp_server
    try:
        return mcp_server.wb_install(PORT)
    except RuntimeError as e:
        raise HTTPException(409, str(e))



# ---------- 模型：检测和下载（开始使用引导） ----------

@app.get("/api/models")
def models():
    from . import local_asr
    cfg = config.load()
    return {"items": [{k: v for k, v in x.items() if k != "dest"} | {"path": str(x["dest"])} for x in local_asr.items(cfg)],
            "progress": local_asr.PROGRESS, "mirror": local_asr.mirror(cfg), "default_mirror": local_asr.REL}


@app.post("/api/models/download")
def models_download():
    from . import local_asr
    if not local_asr.PROGRESS["running"]:
        local_asr.PROGRESS["running"] = True  # 先占住，连点两下不会起两个下载
        threading.Thread(target=lambda: _quiet(local_asr.fetch, config.load()), daemon=True).start()
    return local_asr.PROGRESS


def _quiet(f, *a):
    try:
        f(*a, log=lambda s: None)
    except Exception:
        pass  # 错误在 PROGRESS["error"]，页面会显示



@app.get("/api/wb")
def wb_status():
    cfg = config.load()
    return {"key": bool(config.get_key("workbuddy")), "cli": " ".join(pipeline.codebuddy_cmd(cfg) or [])}


@app.post("/api/wb/test")
def wb_test():
    """用公司密钥真调一次（免费模型），十几秒。"""
    cfg = config.load()
    if not config.get_key("workbuddy"):
        raise HTTPException(409, "还没填公司 WorkBuddy 密钥")
    try:
        r, u = pipeline._codebuddy_once(cfg, '只输出 JSON：{"ok": true}', (cfg["llm"].get("models") or ["hy4flash-free"])[0])
        return {"ok": bool(r.get("ok")), "detail": f"{u.get('model', '')} 回复正常，消耗积分 {u.get('credit', 0)}"}
    except Exception as e:
        return {"ok": False, "detail": str(e)[-300:]}


app.mount("/", _mcp_app)  # 放最后：上面的路由优先，剩下的 /mcp 交给 MCP

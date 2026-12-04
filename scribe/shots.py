"""会中截图：录音时段里截的图归到这场会；点「AI 分析」时用看图模型读原图，判断跟会议有没有关系。

截图有两个来源：存成文件的（截图存放位置，默认桌面）和只复制到剪贴板的（系统临时目录
TemporaryItems/NSIRD_screencaptureui_*，会被系统清掉，所以先拷进会议附件）。
"""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from . import config

NAMES = ("Screenshot", "截屏", "屏幕快照")
EXTS = {".png", ".jpg", ".jpeg"}


def _sources() -> list[Path]:
    if sys.platform != "darwin":  # Windows 截图默认存「图片\屏幕截图」
        return [Path.home() / "Pictures" / "Screenshots", Path.home() / "Pictures" / "屏幕截图"]
    r = subprocess.run(["defaults", "read", "com.apple.screencapture", "location"], capture_output=True, text=True)
    saved = Path(r.stdout.strip()).expanduser() if r.returncode == 0 and r.stdout.strip() else Path.home() / "Desktop"
    tmp = Path(tempfile.gettempdir()) / "TemporaryItems"
    from .axwatch import SHOT_DIR  # 会中共享屏幕自动截的
    return [saved, SHOT_DIR, *tmp.glob("NSIRD_screencaptureui_*")]


def folder(cfg: dict, m) -> Path:
    return config.out_dir(cfg) / "_附件" / f"{m.start:%Y-%m-%d %H%M}"


def collect(cfg: dict, m) -> list[dict]:
    """把录音时段内截的图拷进附件文件夹，返回 [{file, t}]（t=会议开始后的秒数，按文件修改时间）。

    手动丢进附件文件夹的图也算。"""
    start = m.start
    stop = start + timedelta(minutes=m.minutes, seconds=60)  # ponytail: 散会后 1 分钟内的截图也算这场
    dest = folder(cfg, m)
    for src in _sources():
        for p in src.glob("*") if src.is_dir() else []:
            if p.suffix.lower() not in EXTS or not p.name.startswith(NAMES):
                continue
            at = datetime.fromtimestamp(p.stat().st_mtime).astimezone()
            if start <= at <= stop and not (dest / p.name).exists():
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest / p.name)
    if not dest.exists():
        return []
    out = [{"file": p.name, "t": round(datetime.fromtimestamp(p.stat().st_mtime).astimezone().timestamp() - start.timestamp())}
           for p in dest.iterdir() if p.suffix.lower() in EXTS]
    return sorted(out, key=lambda s: s["t"])


PROMPT = """这是会议「{title}」进行到 {ts} 时，参会人{me}截的一张屏幕截图。截图前后大家在说：
{context}

1. 用中文逐项写出截图里能看清的内容：哪个系统/页面、表格的列名和关键数据、选中或高亮的地方。抄原文，看不清就写看不清，不要编。
2. 判断它跟这场会有没有关系：截的是会议共享的屏幕、或跟正在讨论的内容相关 → 相关；{me}同时在做的别的事 → 无关。
只输出 JSON：{{"desc": "内容", "relevant": true/false, "reason": "判断依据，一句话"}}"""


def _ask(cfg: dict, img: Path, prompt: str) -> tuple[dict, dict]:
    """看图模型读原图。10-27 实测 deepseek-flash 缩到 1024 宽会编经销商名，原图（1892 宽）才抄得准；
    deepseek-v4-pro 不收图（静默丢掉，回「图片未能加载」）。思考一张要 2~4k token，上限给 4000 时 9/32 张被截断成空回答；
    关掉思考 4 秒出结果但抄错数字（6.4.5.4→6.5.4.64），对账要数字准，所以留着思考。"""
    from .pipeline import http
    llm = cfg["llm"]
    model = llm.get("vision_model", "deepseek-flash")
    mime = "image/png" if img.suffix.lower() == ".png" else "image/jpeg"
    data = base64.b64encode(img.read_bytes()).decode()
    r = http(cfg).post(f"{llm['base_url'].rstrip('/')}/chat/completions", timeout=300,
                       headers={"Authorization": f"Bearer {config.get_key('llm')}"},
                       json={"model": model, "max_tokens": 16000, "messages": [{"role": "user", "content": [
                           {"type": "text", "text": prompt},
                           {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}", "detail": "high"}}]}]})
    r.raise_for_status()
    body = r.json()
    text = body["choices"][0]["message"]["content"].strip()
    text = text[text.find("{"):text.rfind("}") + 1]  # 看图接口不保证 JSON 模式，从回答里抠
    u = body.get("usage", {})
    return json.loads(text), {"model": model, "in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)}


def sharing(m) -> list[tuple[float, str]]:
    """会议窗口探针里「Content shared by X」的变化点：[(会议开始后秒数, 共享人或空)]。"""
    f, out = m.f("ax.jsonl"), []
    if not f.exists():
        return out
    for line in f.open():
        d = json.loads(line)
        who = next((i[1].removeprefix("Content shared by ").split(" External")[0].split(" Unverified")[0]
                    for w in d["windows"] for i in w["items"] if i[1].startswith("Content shared by ")), "")
        if not out or out[-1][1] != who:
            out.append((d["t"] - m.start.timestamp(), who))
    return out


def sharer_at(spans: list[tuple[float, str]], t: float) -> str:
    who = ""
    for at, w in spans:
        if at > t:
            break
        who = w
    return who


def describe(cfg: dict, m, shots: list[dict], lines: list[dict], log=print, call: bool = True) -> tuple[list[dict], dict]:
    """逐张读图，结果缓存在 <base>_shots.json（读过的不再花钱）；手标的相关/无关（<base>_shots_manual.json）优先。
    call=False 只套缓存不调接口（没点「AI 分析」的重跑）。"""
    cache_f, manual_f = m.f("shots.json"), m.f("shots_manual.json")
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    manual = json.loads(manual_f.read_text()) if manual_f.exists() else {}
    usage = {"model": "", "in": 0, "out": 0}
    d, spans = folder(cfg, m), sharing(m)

    def one(s):
        near = [f"{x['who']}：{x['text']}" for x in lines if s["t"] - 120 <= x["t"] <= s["t"] + 60]
        mm, ss = divmod(s["t"], 60)
        log(f"读截图 {s['file']}…")
        return _ask(cfg, d / s["file"], PROMPT.format(
            title=m.meta.get("title", ""), ts=f"{mm:02d}:{ss:02d}", me=cfg["me_name"],
            context="\n".join(near)[-1500:] or "（这段没人说话）"))

    todo = [s for s in shots if s["file"] not in cache] if call else []
    with ThreadPoolExecutor(4) as pool:  # ponytail: 4 并发，一张 20~40 秒；撞限流再降
        for s, fut in [(s, pool.submit(one, s)) for s in todo]:
            try:
                res, u = fut.result()
            except Exception as e:  # 一张读不了不挡别的，下次点「AI 分析」再读
                log(f"截图 {s['file']} 跳过：{e}")
                continue
            cache[s["file"]] = res
            usage = {"model": u["model"], "in": usage["in"] + u["in"], "out": usage["out"] + u["out"]}
    cache_f.write_text(json.dumps(cache, ensure_ascii=False))
    for s in shots:
        s.update(cache.get(s["file"], {}))
        if who := sharer_at(spans, s["t"]):  # 有人在共享屏幕时截的就是会议内容，比看图猜可靠（10-27 DeltaMaster 4 张被看图判成无关）
            s["relevant"], s["reason"], s["sharer"] = True, f"{who} 正在共享屏幕", who
        if s["file"] in manual:
            s["relevant"], s["reason"] = manual[s["file"]], "手动标记"
    return shots, usage


def prompt_text(shots: list[dict]) -> str:
    """相关截图的内容，给纪要提炼当材料。"""
    rows = [f"[{s['t'] // 60:02d}:{s['t'] % 60:02d}] {s['desc']}" for s in shots if s.get("relevant") and s.get("desc")]
    return "\n".join(rows)

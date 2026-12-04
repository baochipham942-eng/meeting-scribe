"""本机转写：录音不出电脑（合规版默认）。

VAD 切句 → 本机识别 → 说话人分段，输出和百炼 Paraformer 一样的句子：
[{"begin_time": 毫秒, "end_time": 毫秒, "text": ..., "speaker_id": int}]，后面的认人/校对/逐字稿不用改。
模型放 <voice.dir>/models/asr/，scribe fetch-model 下载。
"""
import threading
import time
from pathlib import Path

import numpy as np

from . import config

RATE = 16000
REL = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
# 名字 → (下载包, 目录)
ENGINES = {
    "funasr-nano": ("asr-models/sherpa-onnx-funasr-nano-int8-2025-12-30.tar.bz2", "sherpa-onnx-funasr-nano-int8-2025-12-30"),
    "qwen3-asr": ("asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2", "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"),
    "sense-voice": ("asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2",
                    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"),
}
VAD = "asr-models/silero_vad_v5.onnx"

_cache: dict = {}
_lock = threading.Lock()  # ponytail: 识别器一次只跑一路；管理页和会后处理撞上就排队


def model_dir(cfg: dict) -> Path:
    return config.voice_dir(cfg) / "models/asr"


PROGRESS = {"running": False, "item": "", "done": 0, "total": 0, "error": ""}  # 管理页轮询看下载进度


def mirror(cfg: dict) -> str:
    """模型下载地址前缀；公司网络连 GitHub 慢就在设置里换成内网镜像（目录结构和 GitHub releases 一样）。"""
    return (cfg.get("model_mirror") or REL).rstrip("/")


def items(cfg: dict) -> list[dict]:
    """要下的模型和在不在。声纹模型总要；本机转写时再加识别模型和断句模型。"""
    from . import pipeline
    d = model_dir(cfg)
    eng = cfg["asr"].get("local_model", "qwen3-asr")
    out = [{"key": "voice", "name": "声纹模型（分说话人、认人）", "mb": 27, "rel": pipeline.VOICE_MODEL_URL.removeprefix(REL + "/"),
            "dest": pipeline.voice_model(cfg)}]
    if pipeline.local_engine(cfg):
        out += [{"key": "asr", "name": f"本机转写模型（{eng}）", "mb": {"qwen3-asr": 840, "funasr-nano": 800}.get(eng, 160),
                 "rel": ENGINES[eng][0], "dest": d / ENGINES[eng][1]},
                {"key": "vad", "name": "断句模型（Silero VAD）", "mb": 2, "rel": VAD, "dest": d / Path(VAD).name}]
    for x in out:
        x["ok"] = x["dest"].exists()
    return out


def _download(url: str, part: Path, tries: int = 5) -> None:
    """断点续传下到 part：断了按已有大小接着下（12-04 实测 GitHub 下到一半读超时）；再点一次下载也从这里接着。"""
    import requests
    for i in range(tries):
        have = part.stat().st_size if part.exists() else 0
        try:
            with requests.get(url, stream=True, timeout=60, headers={"Range": f"bytes={have}-"} if have else {}) as r:
                if r.status_code == 416:  # 已经下全了
                    return
                r.raise_for_status()
                if have and r.status_code != 206:  # 服务器不认续传，从头来
                    part.unlink()
                    have = 0
                PROGRESS.update(done=have, total=have + int(r.headers.get("content-length") or 0) or PROGRESS["total"])
                with part.open("ab") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                        PROGRESS["done"] += len(chunk)
            return
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
            if i == tries - 1:
                raise
            time.sleep(3)


def fetch(cfg: dict, log=print) -> None:
    """下载缺的模型。先完整下到 .part（可续传），压缩包解到临时目录、完整了再挪到位：中途断了不会留下半个目录被当成已下载。"""
    import shutil
    import tarfile
    import tempfile
    PROGRESS.update(running=True, error="")
    try:
        for x in items(cfg):
            if x["ok"]:
                continue
            PROGRESS.update(item=x["name"], done=0, total=x["mb"] << 20)
            log(f"下载 {x['name']} …")
            dest = x["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.parent / (Path(x["rel"]).name + ".part")
            _download(f"{mirror(cfg)}/{x['rel']}", part)
            if x["rel"].endswith(".tar.bz2"):
                with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                    with tarfile.open(part, "r:bz2") as t:
                        t.extractall(tmp, filter="data")
                    shutil.move(str(Path(tmp) / dest.name), dest)
                part.unlink()
            else:
                part.rename(dest)
    except Exception as e:
        PROGRESS["error"] = f"{PROGRESS['item']}：{str(e)[:200]}"
        raise
    finally:
        PROGRESS["running"] = False


def missing(cfg: dict, engine: str) -> list[str]:
    """本机转写还缺的模型（下载地址相对 REL）。分说话人要用声纹模型，声纹功能关着也要它（只在内存里算，不存）。"""
    return [x["rel"] for x in items({**cfg, "asr": {**cfg["asr"], "local_model": engine, "engine": "local"}}) if not x["ok"]]


def _threads() -> int:
    import os
    return max(2, min(8, (os.cpu_count() or 4) - 2))


def _recognizer(cfg: dict, engine: str):
    """不传热词：Qwen3/FunASR 给了热词会把词表原样念进逐字稿、成段漏字（12-04 实测），同词异写交给 AI 校对统一。"""
    import sherpa_onnx as so
    key = engine
    if key in _cache:
        return _cache[key]
    d = model_dir(cfg) / ENGINES[engine][1]
    n = _threads()
    if engine == "funasr-nano":
        r = so.OfflineRecognizer.from_funasr_nano(
            encoder_adaptor=str(d / "encoder_adaptor.int8.onnx"), llm=str(d / "llm.int8.onnx"),
            embedding=str(d / "embedding.int8.onnx"), tokenizer=str(d / "Qwen3-0.6B"), num_threads=n)
    elif engine == "qwen3-asr":
        r = so.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=str(d / "conv_frontend.onnx"), encoder=str(d / "encoder.int8.onnx"),
            decoder=str(d / "decoder.int8.onnx"), tokenizer=str(d / "tokenizer"), num_threads=n,
            max_new_tokens=384, max_total_len=1024)  # 默认 128 字，20 秒的快语速长句会被截断
    else:
        r = so.OfflineRecognizer.from_sense_voice(model=str(d / "model.int8.onnx"), tokens=str(d / "tokens.txt"),
                                                  num_threads=n, use_itn=True)
    _cache.clear()  # 只留一个，模型几百 MB
    _cache[key] = r
    return r


def speech_segments(cfg: dict, pcm: np.ndarray) -> list[tuple[int, np.ndarray]]:
    """Silero VAD 切句：[(起点采样号, float32 采样)]，单句最长 20 秒。"""
    import sherpa_onnx as so
    c = so.VadModelConfig()
    c.silero_vad.model = str(model_dir(cfg) / Path(VAD).name)
    c.silero_vad.min_silence_duration = 0.4
    c.silero_vad.min_speech_duration = 0.25
    c.silero_vad.max_speech_duration = 20
    c.sample_rate = RATE
    vad = so.VoiceActivityDetector(c, buffer_size_in_seconds=60)
    x = pcm.astype(np.float32) / 32768
    out = []
    win = c.silero_vad.window_size
    for i in range(0, len(x) - win + 1, win):
        vad.accept_waveform(x[i:i + win])
        while not vad.empty():
            out.append((vad.front.start, np.array(vad.front.samples, dtype=np.float32)))
            vad.pop()
    vad.flush()
    while not vad.empty():
        out.append((vad.front.start, np.array(vad.front.samples, dtype=np.float32)))
        vad.pop()
    return out


def cluster(embs: np.ndarray, at: float = 0.45) -> list[int]:
    """逐句声纹自底向上合并，两簇的相似度 = 句子两两相似度的平均（和 pipeline.seg_sim 同一把尺子：
    同一人 0.61~0.83，同设备两人 0.55，不同人 <0.4）。不用质心：簇一大质心就只剩会议声道的音色，整场会被并成两个人（12-04）。"""
    n = len(embs)
    if n == 0:
        return []
    sums = embs.astype(np.float64).copy()
    cnt = np.ones(n)
    owner = np.arange(n)
    alive = list(range(n))
    while len(alive) > 1:
        S = sums[alive]
        sim = (S @ S.T) / np.outer(cnt[alive], cnt[alive])
        np.fill_diagonal(sim, -1)
        i, j = np.unravel_index(np.argmax(sim), sim.shape)
        if sim[i, j] < at:
            break
        x, y = alive[i], alive[j]
        sums[x] += sums[y]
        cnt[x] += cnt[y]
        owner[owner == y] = x
        alive.remove(y)
    ids = {o: k for k, o in enumerate(dict.fromkeys(owner.tolist()))}
    return [ids[o] for o in owner.tolist()]


def speakers(cfg: dict, segs: list[tuple[int, np.ndarray]], min_sec: float = 1.0, at: float = 0.45) -> list[int]:
    # 12-04 整场 29 分钟实测：0.45 分出和百炼一致的 4 个主要说话人、碎簇最少；0.4 会把两人并一起
    """每句一个说话人编号。够长的句子算声纹聚类；太短的（声纹不准）跟时间上最近的长句。"""
    from . import pipeline
    ex = pipeline.extractor(cfg)
    long_i = [i for i, (_, x) in enumerate(segs) if len(x) >= min_sec * RATE]
    if not long_i:
        return [0] * len(segs)
    embs = np.array([pipeline.emb1(ex, segs[i][1] * 32768) for i in long_i])
    lab = dict(zip(long_i, cluster(embs, at)))
    starts = np.array([segs[i][0] for i in long_i])
    return [lab[i] if i in lab else lab[long_i[int(np.argmin(abs(starts - st)))]] for i, (st, _) in enumerate(segs)]


def sentences(cfg: dict, pcm: np.ndarray, engine: str | None = None, log=print) -> list[dict]:
    engine = engine or cfg["asr"].get("local_model", "qwen3-asr")
    if miss := missing(cfg, engine):
        raise RuntimeError(f"本机转写模型没下载（{', '.join(Path(x).name for x in miss)}）：scribe fetch-model")
    with _lock:
        t0 = time.time()
        segs = speech_segments(cfg, pcm)
        rec = _recognizer(cfg, engine)
        out = []
        for start, x in segs:
            st = rec.create_stream()
            st.accept_waveform(RATE, x)
            rec.decode_stream(st)
            out.append({"begin_time": int(start / RATE * 1000), "end_time": int((start + len(x)) / RATE * 1000),
                        "text": st.result.text.strip()})
        t1 = time.time()
        for s, k in zip(out, speakers(cfg, segs)):
            s["speaker_id"] = k
        out = [s for s in out if s["text"]]
        log(f"本机转写 {engine}：{len(pcm) / RATE / 60:.1f} 分钟音频，识别 {t1 - t0:.0f} 秒，分说话人 {time.time() - t1:.0f} 秒")
    return out

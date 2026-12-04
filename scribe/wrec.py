"""Windows 录音子进程：同时录麦克风（我）和系统声音回环（对方，即会议软件放出来的声音）。

record.py 起它；建 <mic.wav>.stop 文件让它收尾。线下会对方轨是静音，pipeline.silent 会自动按线下会处理。
用法：python -m scribe.wrec <mic.wav> <app.wav> <mix.wav>
"""
import subprocess
import sys
import wave
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from scribe import config

RATE, BLOCK = 16000, 1600  # 0.1 秒一块


def pcm(data: np.ndarray) -> bytes:
    """soundcard 给的 float32 [-1,1]（帧×声道）→ 单声道 16 位。"""
    return (np.clip(data.mean(axis=1), -1, 1) * 32767).astype("<i2").tobytes()


def _wav(stack: ExitStack, path: str) -> wave.Wave_write:
    w = stack.enter_context(wave.open(path, "wb"))
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(RATE)
    return w


def main(mic: str, app: str, mix: str) -> None:
    import soundcard as sc  # 只在 Windows 装

    stop = Path(mic + ".stop")
    spk = sc.default_speaker()
    loop = sc.get_microphone(str(spk.name), include_loopback=True)
    silence = np.zeros((BLOCK, 1), dtype="float32")
    with ExitStack() as s:
        mr = s.enter_context(sc.default_microphone().recorder(samplerate=RATE, blocksize=BLOCK))
        lr = s.enter_context(loop.recorder(samplerate=RATE, blocksize=BLOCK))
        # 没东西在放时 WASAPI 回环不出数据，对方轨会比麦克风短、两条对不上时间；一直放静音让它按真实时间走
        pl = s.enter_context(spk.player(samplerate=RATE, channels=1, blocksize=BLOCK))
        mw, aw = _wav(s, mic), _wav(s, app)
        # ponytail: 单线程轮流读两路，两路都是实时流所以天然对齐；漂移明显再改成按时间戳对齐
        while not stop.exists():
            pl.play(silence)
            mw.writeframes(pcm(mr.record(numframes=BLOCK)))
            aw.writeframes(pcm(lr.record(numframes=BLOCK)))
    # 管理页试听用混音轨
    subprocess.run([config.ffmpeg(), "-loglevel", "error", "-y", "-i", mic, "-i", app,
                    "-filter_complex", "amix=inputs=2:normalize=0", mix], check=False)
    stop.unlink(missing_ok=True)


if __name__ == "__main__":
    main(*sys.argv[1:4])

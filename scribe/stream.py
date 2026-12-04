"""从 Teams/SharePoint Stream 录制页取转录：复用 Chrome 登录态（opencli），走 media/transcripts 接口。

不要抄页面「转录」面板：09-07 PI20 会议抄出来 110 条、中间缺 84 分钟，真实 765 条。
说话人只对线上参会者可信，现场麦会挂在会议所有者或会议室账号名下。
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

SESSION = "scribe-stream"
JS = r"""(async()=>{
 const id=new URLSearchParams(location.search).get('id');
 if(!id||!/sharepoint\.com$/.test(location.hostname)) return {error:'没打开录制页（可能要先登录）：'+location.hostname};
 const b64=btoa(unescape(encodeURIComponent(location.origin+id))).replace(/=+$/,'').replace(/\//g,'_').replace(/\+/g,'-');
 const get=async u=>{const r=await fetch(u,{credentials:'include',headers:{accept:'application/json'}});if(!r.ok)throw new Error(r.status+' '+u.split('?')[0].split('/').slice(-2).join('/'));return r};
 try{
  const it=await (await get(location.origin+'/_api/v2.1/shares/u!'+b64+'/driveItem?select=id,name,parentReference')).json();
  const ts=await (await get(location.origin+'/_api/v2.1/drives/'+it.parentReference.driveId+'/items/'+it.id+'/media/transcripts')).json();
  if(!ts.value.length) return {error:'这个录制没有转录',name:it.name};
  const t=ts.value.find(x=>x.isDefault)||ts.value[0]; const u=t.temporaryDownloadUrl; const q=u.includes('?')?'&':'?';
  const vtt=await (await fetch(u+q+'format=vtt',{credentials:'include'})).text();
  const js=await (await fetch(u+q+'format=json',{credentials:'include',headers:{accept:'application/json'}})).json();
  return {name:it.name,language:t.languageTag,vtt,entries:js.entries||[]};
 }catch(e){return {error:String(e.message||e)}}
})()"""


def _cli(*args: str, timeout: int = 90) -> str:
    exe = shutil.which("opencli") or str(Path.home() / ".npm-global/bin/opencli")
    r = subprocess.run([exe, "browser", "--session", SESSION, "--window", "background", *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return r.stdout


def merge(vtt: str, entries: list[dict]) -> str:
    """给 VTT 每条加上说话人。cue id 去掉 -N 后缀才是 entryId；条数不等，按顺序对齐会整段挂错人。"""
    who = {e.get("id"): e.get("speakerDisplayName") or "" for e in entries}
    out, cur = [], ""
    for line in vtt.replace("\r\n", "\n").lstrip("﻿").split("\n"):
        if "-->" in line or line.startswith("WEBVTT") or not line.strip():
            out.append(line)
        elif re.fullmatch(r"\S+/\d+(-\d+)?", line.strip()):
            cur = who.get(re.sub(r"-\d+$", "", line.strip()), "")
            out.append(line)
        else:
            out.append(f"<v {cur}>{line}</v>" if cur and not line.startswith("<v ") else line)
    return "\n".join(out)


def fetch(url: str) -> dict:
    """{"name", "language", "vtt"}，vtt 已带说话人。"""
    if not re.match(r"https://[\w.-]+\.sharepoint\.com/", url):
        raise ValueError("要 SharePoint 录制页链接")
    _cli("open", url)
    try:
        _cli("wait", "time", "6")
        raw = _cli("eval", JS).strip()
        env = json.loads(raw)
        got = env.get("data")
        if not env.get("ok") or not isinstance(got, dict):
            raise RuntimeError(f"页面脚本没跑通：{raw[:200]}")
        if got.get("error"):
            raise RuntimeError(got["error"])
        return {"name": got["name"], "language": got.get("language", ""), "vtt": merge(got["vtt"], got.get("entries") or [])}
    finally:
        try:
            _cli("close")
        except Exception:  # 收尾失败不盖掉真正的错误
            pass

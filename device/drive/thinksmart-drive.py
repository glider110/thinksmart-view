#!/usr/bin/env python3
"""ThinkSmart 云盘: browse Google Drive (read-only via rclone), read PDF/text, play audio.
Port 8099, stdlib only. Files download to local cache on first open, then served with Range.
"""
import hashlib, html, json, mimetypes, os, re, subprocess, threading, time, urllib.parse, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
CACHE = BASE / "cache"
CACHE.mkdir(exist_ok=True)
REMOTE = os.environ.get("TS_DRIVE_REMOTE", "gdrive")
PORT = 8099
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".aiff"}
TEXT_EXT = {".txt", ".md", ".markdown", ".log"}
DOC_EXT = {".pdf", ".epub"} | TEXT_EXT
SHOW_EXT = DOC_EXT | AUDIO_EXT

_state = {"focus": {"mode": "none", "reason": ""}, "playing": False, "title": "", "pos": 0, "dur": 0, "at": 0}
_index = {"at": 0, "files": [], "building": False, "error": ""}
_list_cache = {}
_dl_lock = threading.Lock()
_progress_path = BASE / "progress.json"


def kind_of(name):
    ext = Path(name).suffix.lower()
    if ext == ".pdf": return "pdf"
    if ext == ".epub": return "epub"
    if ext in AUDIO_EXT: return "audio"
    if ext in TEXT_EXT: return "text"
    return "other"


def rclone_lsjson(path, recursive=False):
    cmd = ["rclone", "lsjson", f"{REMOTE}:{path}", "--max-depth", "1" if not recursive else "-1",
           "--fast-list", "--no-mimetype"]
    if recursive:
        cmd += ["--recursive", "--files-only"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "rclone failed")[-400:])
    return json.loads(out.stdout or "[]")


def build_index():
    if _index["building"]:
        return
    _index["building"] = True
    try:
        items = rclone_lsjson("", recursive=True)
        files = []
        for it in items:
            name = it.get("Name", "")
            if Path(name).suffix.lower() not in SHOW_EXT:
                continue
            files.append({"name": name, "path": it.get("Path", name), "size": it.get("Size", 0),
                          "mtime": it.get("ModTime", ""), "kind": kind_of(name), "dir": False})
        files.sort(key=lambda f: f["mtime"], reverse=True)
        _index.update(at=time.time(), files=files, error="")
        (BASE / "index.json").write_text(json.dumps({"at": _index["at"], "files": files}), encoding="utf-8")
    except Exception as e:
        _index["error"] = str(e)[-300:]
    finally:
        _index["building"] = False


def load_index():
    p = BASE / "index.json"
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            _index.update(at=d.get("at", 0), files=d.get("files", []))
        except Exception:
            pass
    if time.time() - _index["at"] > 21600:
        threading.Thread(target=build_index, daemon=True).start()


def cache_path(path):
    h = hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]
    return CACHE / f"{h}_{Path(path).name}"


def ensure_cached(path):
    dest = cache_path(path)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    with _dl_lock:
        if dest.exists() and dest.stat().st_size > 0:
            return dest
        tmp = dest.with_suffix(dest.suffix + ".part")
        out = subprocess.run(["rclone", "copyto", f"{REMOTE}:{path}", str(tmp),
                              "--retries", "3", "--low-level-retries", "5",
                              "--multi-thread-streams", "4", "--multi-thread-cutoff", "8M"],
                             capture_output=True, text=True, timeout=3600)
        if out.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            raise RuntimeError((out.stderr or "download failed")[-400:])
        tmp.replace(dest)
    return dest


_bg_lock = threading.Lock()
_bg_active = set()

def _bg_cache(path):
    with _bg_lock:
        if path in _bg_active:
            return
        _bg_active.add(path)
    try:
        ensure_cached(path)
    except Exception:
        pass
    finally:
        with _bg_lock:
            _bg_active.discard(path)


def epub_chapters(path):
    dest = ensure_cached(path)
    chapters = []
    with zipfile.ZipFile(dest) as z:
        names = [n for n in z.namelist() if n.lower().endswith((".xhtml", ".html", ".htm"))]
        # order by OPF spine when available (filename sort scrambles chapters)
        try:
            container = z.read("META-INF/container.xml").decode("utf-8", "replace")
            opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
            opf = z.read(opf_path).decode("utf-8", "replace")
            base_dir = str(Path(opf_path).parent)
            manifest = dict(re.findall(r'<item[^>]+id="([^"]+)"[^>]+href="([^"]+)"', opf))
            manifest.update({v: k for k, v in re.findall(r'<item[^>]+href="([^"]+)"[^>]+id="([^"]+)"', opf)})
            spine = re.findall(r'<itemref[^>]+idref="([^"]+)"', opf)
            ordered = []
            for idref in spine:
                href = manifest.get(idref, "")
                full = href if base_dir in (".", "") else f"{base_dir}/{href}"
                full = urllib.parse.unquote(full)
                if full in names and full not in ordered:
                    ordered.append(full)
            if ordered:
                names = ordered + [n for n in names if n not in ordered]
            else:
                names.sort()
        except Exception:
            names.sort()
        for n in names[:300]:
            try:
                raw = z.read(n).decode("utf-8", "replace")
            except Exception:
                continue
            title_m = re.search(r"(?is)<h[1-3][^>]*>(.*?)</h[1-3]>", raw)
            title = ""
            if title_m:
                title = html.unescape(re.sub(r"(?s)<[^>]+>", "", title_m.group(1))).strip()
            raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
            raw = re.sub(r"(?i)</(p|div|h[1-6]|li|br)>", "\n", raw)
            text = html.unescape(re.sub(r"(?s)<[^>]+>", "", raw))
            text = "\n".join(l.strip() for l in text.splitlines() if l.strip())
            if text:
                if not title:
                    title = text.splitlines()[0][:40]
                chapters.append({"title": title[:80], "text": text})
    return chapters


# ---- audio focus: mirror podcast behaviour ----
def _post(url, payload):
    try:
        import urllib.request
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "X-TS-Internal": "1"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass


def watch_client():
    import urllib.request
    while True:
        try:
            req = urllib.request.Request("http://127.0.0.1:8090/events?keepalive=1&brief=1&nolevel=1")
            with urllib.request.urlopen(req, timeout=90) as r:
                event = ""
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        try:
                            d = json.loads(line[5:])
                        except Exception:
                            continue
                        st = ""
                        ringing = False
                        if event == "state":
                            st = d.get("state", "")
                        elif event == "snapshot":
                            st = (d.get("status") or {}).get("state", "")
                            ringing = bool((d.get("alarms") or {}).get("ringing"))
                        elif event == "alarms":
                            ringing = bool(d.get("ringing"))
                        if ringing or st in ("connecting", "thinking", "speaking"):
                            _state["focus"] = {"mode": "pause", "reason": st or "alarm"}
                        elif st == "listening":
                            _state["focus"] = {"mode": "duck", "reason": st}
                        elif st:
                            _state["focus"] = {"mode": "none", "reason": ""}
        except Exception:
            time.sleep(5)


def watch_qqmusic():
    import urllib.request
    was = False
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8091/api/music/status", timeout=3) as r:
                d = json.loads(r.read())
            playing = bool(d.get("playing") or (d.get("status") or {}).get("playing"))
            if playing and not was and _state["playing"]:
                _state["focus"] = {"mode": "pause", "reason": "music"}
                _state["playing"] = False
            was = playing
        except Exception:
            pass
        time.sleep(1)


PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>云盘</title><script src="/pdf.min.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#10141c;color:#e8edf5;height:100vh;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:12px;padding:14px 18px;background:linear-gradient(180deg,#1a2233,#151c29)}
h1{font-size:26px;margin:0}button{background:#232c3d;color:#e8edf5;border:0;border-radius:12px;padding:10px 16px;font-size:17px}
button.on{background:#2f6fed}.tabs{display:flex;gap:8px;padding:10px 18px;background:#141a26;flex-wrap:wrap}
#search{flex:1;min-width:160px;background:#232c3d;border:0;border-radius:12px;color:#fff;padding:10px 14px;font-size:17px}
#crumb{padding:8px 18px;color:#9fb0c7;font-size:16px}
#listwrap{flex:1;display:flex;min-height:0;position:relative}
#list{flex:1;overflow-y:auto;padding:6px 10px 120px 14px;scrollbar-width:none;-webkit-overflow-scrolling:touch}
#list::-webkit-scrollbar{display:none}
#sbar{width:34px;flex:none;position:relative;background:#141a26;border-left:1px solid #232c3d;touch-action:none}
#sthumb{position:absolute;left:5px;right:5px;background:#3d5a8a;border-radius:12px;min-height:56px;box-shadow:0 2px 8px rgba(0,0,0,.4)}
#sthumb:active{background:#2f6fed}
#spos{position:absolute;right:42px;top:50%;transform:translateY(-50%);background:#232c3d;color:#cfe0f5;
  padding:6px 12px;border-radius:10px;font-size:15px;display:none;white-space:nowrap;z-index:3}
.row{display:flex;align-items:center;gap:14px;padding:15px 12px;margin:4px 0;background:#161d2a;border:1px solid #212b3d;border-radius:14px;cursor:pointer}
.row:active{background:#1c2536}.ic{font-size:30px;width:42px;text-align:center}
.nm{font-size:19px;word-break:break-all}.mt{color:#8fa1ba;font-size:14px;margin-top:3px}
#viewer{position:fixed;inset:0;background:#0b0e14;display:none;flex-direction:column;z-index:5}
#vbar{display:flex;align-items:center;gap:10px;padding:12px 16px;background:#171d29}
#vtitle{flex:1;font-size:18px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#vmain{flex:1;display:flex;min-height:0}
#toc{width:340px;flex:none;overflow:auto;background:#141a26;padding:10px;display:none}
#toc.open{display:block}
.toc-item{padding:11px 10px;border-bottom:1px solid #232c3d;font-size:17px;cursor:pointer;line-height:1.4}
.toc-item:active{background:#1c2536}.toc-item.cur{color:#6db3ff}
#vbody{flex:1;overflow:auto;display:flex;justify-content:center;padding:12px;min-width:0}
#vtext{max-width:900px;width:100%;white-space:pre-wrap;font-size:21px;line-height:1.75}
canvas{background:#fff;max-width:100%}
#player{position:fixed;left:12px;right:12px;bottom:12px;background:#1d2739;border:1px solid #2c3a54;border-radius:18px;padding:14px 18px;display:none;z-index:6;box-shadow:0 8px 30px rgba(0,0,0,.5)}
#ptitle{font-size:18px;margin-bottom:8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#prow{display:flex;align-items:center;gap:12px}#seek{flex:1}
#msg{padding:18px;color:#9fb0c7;font-size:17px}
</style></head><body>
<header><button onclick="closePage()">‹ 返回</button><h1>云盘</h1><span id="sync" style="color:#8fa1ba"></span>
<button onclick="refresh()" style="margin-left:auto">刷新</button></header>
<div class="tabs" id="tabs">
<button data-t="recent" class="on">最近</button><button data-t="folder">文件夹</button>
<button data-t="pdf">PDF</button><button data-t="audio">音频</button><button data-t="text">笔记</button>
<input id="search" placeholder="搜索文件名">
</div>
<div id="crumb"></div><div id="listwrap"><div id="list"><div id="msg">正在读取云盘…</div></div><div id="sbar"><div id="sthumb"></div><div id="spos"></div></div></div>
<div id="viewer"><div id="vbar"><button onclick="closeViewer()">‹ 返回</button>
<button id="tocBtn" onclick="toggleToc()">目录</button><div id="vtitle"></div>
<button id="prev" onclick="pageGo(-1)">上一页</button><span id="pinfo"></span>
<button id="next" onclick="pageGo(1)">下一页</button>
<button onclick="zoomGo(-1)">A-</button><button onclick="zoomGo(1)">A+</button></div>
<div id="vmain"><div id="toc"></div><div id="vbody"></div></div></div>
<div id="player"><div id="ptitle"></div><div id="prow">
<button id="playBtn" onclick="togglePlay()">⏸</button><span id="cur">0:00</span>
<input id="seek" type="range" min="0" max="1000" value="0"><span id="dur">0:00</span>
<button onclick="speedGo()" id="spd">1.0x</button><button onclick="stopAudio()">✕</button></div></div>
<audio id="au"></audio>
<script>
const $=id=>document.getElementById(id);
let tab='recent',folder='',allFiles=[],curList=[],pdfDoc=null,pdfPage=1,pdfScale=1.4,textSize=21,curPath='',curTitle='',focusPaused=false,tocItems=[];
function toggleToc(){$('toc').classList.toggle('open')}
function setToc(items){
  tocItems=items;
  $('tocBtn').style.display=items.length?'':'none';
  if(!items.length){$('toc').classList.remove('open');$('toc').innerHTML='';return}
  $('toc').innerHTML=items.map((t,i)=>'<div class="toc-item" style="padding-left:'+(10+(t.level||0)*18)+'px" onclick="tocGo('+i+')">'+esc(t.title)+(t.page?' <span style="color:#8fa1ba">'+t.page+'</span>':'')+'</div>').join('');
}
async function tocGo(i){
  const t=tocItems[i];if(!t)return;
  if(t.page&&pdfDoc){pdfPage=t.page;renderPage()}
  else if(t.anchor){const el=document.getElementById(t.anchor);if(el)el.scrollIntoView()}
}
try{parent.postMessage({ts:'sub',cmd:'ready'},'http://127.0.0.1:8090')}catch(e){}
function closePage(){try{parent.postMessage({ts:'sub',cmd:'close'},'http://127.0.0.1:8090')}catch(e){}}
const ICON={pdf:'📕',epub:'📗',audio:'🎵',text:'📝',dir:'📁',other:'📄'};
const fmtSize=s=>!s?'':s>1048576?(s/1048576).toFixed(1)+' MB':Math.round(s/1024)+' KB';
const fmtDate=s=>s?s.slice(0,10):'';
async function api(u){const r=await fetch(u);return r.json()}
async function loadIndex(){
  const d=await api('/api/index');allFiles=d.files||[];
  $('sync').textContent=d.building?'正在同步目录…':(d.at?'共 '+allFiles.length+' 个文件':'');
  render();
  if(d.building)setTimeout(loadIndex,3000);
}
function render(){
  const q=$('search').value.trim().toLowerCase();
  let items=[];
  if(tab==='folder'){renderFolder(q);return}
  if(tab==='recent')items=allFiles.slice(0,120);
  else if(tab==='pdf')items=allFiles.filter(f=>f.kind==='pdf'||f.kind==='epub');
  else if(tab==='audio')items=allFiles.filter(f=>f.kind==='audio');
  else if(tab==='text')items=allFiles.filter(f=>f.kind==='text');
  if(q)items=allFiles.filter(f=>f.name.toLowerCase().includes(q));
  $('crumb').textContent=q?'搜索：'+q:'';
  draw(items);
}
function upFolder(){folder=folder.includes('/')?folder.slice(0,folder.lastIndexOf('/')):'';render()}
async function renderFolder(q){
  $('crumb').innerHTML='云盘'+(folder?' / '+esc(folder)+' <button style="padding:4px 12px;font-size:15px" onclick="upFolder()">‹ 上一级</button>':'');
  $('list').innerHTML='<div id="msg">读取中…</div>';
  const d=await api('/api/list?path='+encodeURIComponent(folder));
  let items=d.items||[];
  if(q)items=items.filter(f=>f.name.toLowerCase().includes(q));
  draw(items,true);
}
let shown=0,inFolderCur=false;
function rowHtml(f,i){
  return '<div class="row" onclick="openItem('+i+')"><div class="ic">'+
    ICON[f.dir?'dir':f.kind]+'</div><div><div class="nm">'+esc(f.name)+'</div><div class="mt">'+
    (inFolderCur?'':esc(dirOf(f.path))+' · ')+fmtSize(f.size)+' '+fmtDate(f.mtime)+(f.cached?' · 已缓存':'')+'</div></div></div>';
}
function draw(items,inFolder){
  curList=items;inFolderCur=!!inFolder;shown=0;
  if(!items.length){$('list').innerHTML='<div id="msg">这里没有可阅读或播放的文件</div>';return}
  $('list').innerHTML='';$('list').scrollTop=0;moreRows();syncThumb();
}
function moreRows(){
  const next=curList.slice(shown,shown+50);
  if(!next.length)return;
  const html=next.map((f,j)=>rowHtml(f,shown+j)).join('');
  shown+=next.length;
  const old=$('more');if(old)old.remove();
  $('list').insertAdjacentHTML('beforeend',html+
    (shown<curList.length?'<div id="more" class="row" style="justify-content:center;color:#8fa1ba" onclick="moreRows()">加载更多（'+shown+'/'+curList.length+'）</div>':''));
  syncThumb();
}
function syncThumb(){
  const el=$('list'),bar=$('sbar'),th=$('sthumb');
  const ratio=el.clientHeight/Math.max(1,el.scrollHeight);
  const h=Math.max(56,bar.clientHeight*ratio);
  const maxTop=bar.clientHeight-h;
  const frac=el.scrollHeight>el.clientHeight?el.scrollTop/(el.scrollHeight-el.clientHeight):0;
  th.style.height=h+'px';th.style.top=(frac*maxTop)+'px';
  th.style.display=ratio>=1?'none':'block';
}
$('list').onscroll=()=>{const el=$('list');syncThumb();
  if(el.scrollTop+el.clientHeight>el.scrollHeight-400)moreRows()};
(function(){
  const bar=$('sbar'),el=$('list'),pos=$('spos');let drag=false;
  function jump(e){
    const r=bar.getBoundingClientRect();
    const frac=Math.min(1,Math.max(0,(e.clientY-r.top)/r.height));
    el.scrollTop=frac*(el.scrollHeight-el.clientHeight);
    // ensure rows rendered up to there
    while(shown<curList.length&&el.scrollTop+el.clientHeight>el.scrollHeight-800)moreRows();
    el.scrollTop=frac*(el.scrollHeight-el.clientHeight);
    pos.style.display='block';
    pos.textContent=Math.round(frac*100)+'% · '+curList.length+' 个';
    syncThumb();
  }
  bar.addEventListener('pointerdown',e=>{drag=true;bar.setPointerCapture(e.pointerId);jump(e)});
  bar.addEventListener('pointermove',e=>{if(drag)jump(e)});
  bar.addEventListener('pointerup',()=>{drag=false;setTimeout(()=>pos.style.display='none',600)});
})();
const esc=s=>s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const dirOf=p=>p.includes('/')?p.slice(0,p.lastIndexOf('/')):'根目录';
function openItem(i){
  const f=curList[i];
  if(f.dir){folder=f.path;render();return}
  curPath=f.path;curTitle=f.name;
  if(f.kind==='audio')playAudio(f);
  else if(f.kind==='pdf')openPdf(f);
  else openText(f);
}
async function refresh(){await fetch('/api/refresh',{method:'POST'});$('sync').textContent='正在同步目录…';
  setTimeout(loadIndex,4000);setTimeout(loadIndex,15000)}
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('#tabs button').forEach(x=>x.classList.remove('on'));b.classList.add('on');
  tab=b.dataset.t;if(tab!=='folder')folder='';render()});
$('search').oninput=render;
// ---- audio ----
const au=$('au');
async function playAudio(f){
  $('player').style.display='block';$('ptitle').textContent=(f.cached?'':'⏳ 正在连接云盘… ')+f.name;
  au.oncanplay=()=>{$('ptitle').textContent=f.name};
  au.src='/api/stream?size='+f.size+'&path='+encodeURIComponent(f.path);
  const p=await api('/api/progress?path='+encodeURIComponent(f.path));
  au.onloadedmetadata=()=>{if(p.pos&&p.pos<au.duration-5)au.currentTime=p.pos};
  au.play();report(true);
}
function report(started){fetch('/api/report',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({started:!!started,playing:!au.paused,title:curTitle,pos:au.currentTime||0,dur:au.duration||0})})}
function togglePlay(){au.paused?au.play():au.pause();report(!au.paused)}
function stopAudio(){au.pause();au.removeAttribute('src');au.load();$('player').style.display='none';report(false)}
let speeds=[1,1.25,1.5,2,0.75],sp=0;
function speedGo(){sp=(sp+1)%speeds.length;au.playbackRate=speeds[sp];$('spd').textContent=speeds[sp]+'x'}
const fmtT=s=>isNaN(s)?'0:00':Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0');
au.ontimeupdate=()=>{$('cur').textContent=fmtT(au.currentTime);$('dur').textContent=fmtT(au.duration);
  if(au.duration)$('seek').value=au.currentTime/au.duration*1000;
  if(Math.floor(au.currentTime)%5===0){saveProgress(curPath,au.currentTime);report(false)}};
au.onplay=()=>{$('playBtn').textContent='⏸'};au.onpause=()=>{$('playBtn').textContent='▶'};
$('seek').oninput=e=>{if(au.duration)au.currentTime=e.target.value/1000*au.duration};
function saveProgress(path,pos){fetch('/api/progress',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({path,pos})})}
// audio focus polling
setInterval(async()=>{try{const s=await api('/api/state');const m=s.focus.mode;
  if(m==='duck')au.volume=0.2;else au.volume=1;
  if(m==='pause'&&!au.paused){au.pause();focusPaused=true}
  else if(m==='none'&&focusPaused){focusPaused=false;au.play()}
}catch(e){}},800);
// ---- pdf / text ----
async function openPdf(f){
  showViewer(f.name);$('vbody').innerHTML='<div id="msg">正在打开 PDF…</div>';
  pdfjsLib.GlobalWorkerOptions.workerSrc='/pdf.worker.min.js';
  pdfDoc=await pdfjsLib.getDocument({url:'/api/stream?size='+f.size+'&path='+encodeURIComponent(f.path),rangeChunkSize:262144}).promise;
  const p=await api('/api/progress?path='+encodeURIComponent(f.path));
  pdfPage=Math.min(Math.max(1,p.pos||1),pdfDoc.numPages);renderPage();
  loadPdfOutline();
}
async function renderPage(){
  if(!pdfDoc)return;
  const page=await pdfDoc.getPage(pdfPage);
  const vp=page.getViewport({scale:pdfScale});
  $('vbody').innerHTML='<canvas id="cv"></canvas>';
  const cv=$('cv');cv.width=vp.width;cv.height=vp.height;
  await page.render({canvasContext:cv.getContext('2d'),viewport:vp}).promise;
  $('pinfo').textContent=pdfPage+' / '+pdfDoc.numPages;
  $('vbody').scrollTop=0;saveProgress(curPath,pdfPage);
}
function pageGo(d){if(pdfDoc){pdfPage=Math.min(Math.max(1,pdfPage+d),pdfDoc.numPages);renderPage()}}
async function loadPdfOutline(){
  setToc([]);
  try{
    const outline=await pdfDoc.getOutline();
    if(!outline||!outline.length){
      const items=[];
      for(let p=1;p<=pdfDoc.numPages;p+=10)items.push({title:'第 '+p+' 页',level:0,page:p});
      setToc(items);return;
    }
    const items=[];
    async function walk(list,level){
      for(const o of list){
        let page=null;
        try{
          let dest=o.dest;
          if(typeof dest==='string')dest=await pdfDoc.getDestination(dest);
          if(dest&&dest[0])page=(await pdfDoc.getPageIndex(dest[0]))+1;
        }catch(e){}
        if(o.title)items.push({title:o.title,level,page});
        if(o.items&&o.items.length)await walk(o.items,level+1);
      }
    }
    await walk(outline,0);
    setToc(items.filter(t=>t.page));
  }catch(e){}
}
async function openText(f){
  showViewer(f.name);setToc([]);$('vbody').innerHTML='<div id="msg">正在下载…</div>';
  const d=await api('/api/text?path='+encodeURIComponent(f.path));
  if(d.chapters&&d.chapters.length){
    $('vbody').innerHTML='<div id="vtext" style="font-size:'+textSize+'px">'+
      d.chapters.map((c,i)=>'<div id="ch'+i+'">'+esc(c.text)+'</div>').join('\n\n')+'</div>';
    setToc(d.chapters.map((c,i)=>({title:c.title,level:0,anchor:'ch'+i})));
  }else{
    const lines=(d.text||d.error||'').split('\n');
    const toc=[];let htmlOut='';
    lines.forEach((line,i)=>{
      const m=line.match(/^(#{1,6})\s+(.+)/);
      if(m){toc.push({title:m[2].trim(),level:m[1].length-1,anchor:'h'+i});
        htmlOut+='<div id="h'+i+'" style="font-weight:700;margin-top:18px">'+esc(m[2].trim())+'</div>\n'}
      else htmlOut+=esc(line)+'\n';
    });
    $('vbody').innerHTML='<div id="vtext" style="font-size:'+textSize+'px">'+htmlOut+'</div>';
    setToc(toc);
  }
  $('pinfo').textContent='';
}
function showViewer(t){$('viewer').style.display='flex';$('vtitle').textContent=t;$('toc').classList.remove('open')}
function closeViewer(){$('viewer').style.display='none';pdfDoc=null}
function zoomGo(d){
  if(pdfDoc){pdfScale=Math.min(3,Math.max(0.6,pdfScale+d*0.2));renderPage()}
  else{textSize=Math.min(34,Math.max(15,textSize+d*2));const v=$('vtext');if(v)v.style.fontSize=textSize+'px'}
}
loadIndex();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = (q.get("path") or [""])[0]
        try:
            if u.path == "/muse-open":
                # Home tile "Muse": touch trigger file, kiosk opens muse.ai window
                try:
                    trig = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/1000",
                                        "thinksmart-muse-open")
                    open(trig, "w").close()
                except OSError:
                    pass
                body = ("<meta charset=utf-8><body style='background:#0a101c;color:#fff;"
                        "font-size:28px;text-align:center;padding-top:40vh'>正在打开 Muse…"
                        "<script>parent.postMessage({ts:'sub',cmd:'ready'},'*');"
                        "setTimeout(()=>parent.postMessage({ts:'sub',cmd:'close'},'*'),600)</script>"
                        ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/":
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path in ("/pdf.min.js", "/pdf.worker.min.js"):
                data = (BASE / u.path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif u.path == "/api/index":
                load_index()
                cached = {f.name.split("_", 1)[0] for f in CACHE.iterdir() if f.is_file()}
                files = [dict(f, cached=hashlib.sha1(f["path"].encode()).hexdigest()[:16] in cached)
                         for f in _index["files"]]
                self.send_json({"ok": True, "at": _index["at"], "building": _index["building"],
                                "error": _index["error"], "files": files})
            elif u.path == "/api/list":
                now = time.time()
                hit = _list_cache.get(path)
                if hit and now - hit[0] < 120:
                    items = hit[1]
                else:
                    raw = rclone_lsjson(path)
                    items = []
                    for it in raw:
                        name = it.get("Name", "")
                        is_dir = bool(it.get("IsDir"))
                        if not is_dir and Path(name).suffix.lower() not in SHOW_EXT:
                            continue
                        full = f"{path}/{name}" if path else name
                        items.append({"name": name, "path": full,
                                      "size": it.get("Size", 0), "mtime": it.get("ModTime", ""),
                                      "kind": kind_of(name), "dir": is_dir})
                    items.sort(key=lambda f: (not f["dir"], f["name"]))
                    _list_cache[path] = (now, items)
                self.send_json({"ok": True, "items": items})
            elif u.path == "/api/prepare":
                ensure_cached(path)
                self.send_json({"ok": True})
            elif u.path == "/api/text":
                if kind_of(path) == "epub":
                    chapters = epub_chapters(path)
                    self.send_json({"ok": True, "chapters": chapters,
                                    "text": "\n\n".join(c["text"] for c in chapters)[:2000000]})
                else:
                    text = ensure_cached(path).read_text(encoding="utf-8", errors="replace")
                    self.send_json({"ok": True, "text": text[:2000000]})
            elif u.path == "/api/file":
                self.serve_file(ensure_cached(path))
            elif u.path == "/api/stream":
                size = int((q.get("size") or ["0"])[0] or 0)
                self.serve_stream(path, size)
            elif u.path == "/api/state":
                self.send_json({"ok": True, "focus": _state["focus"], "playing": _state["playing"],
                                "title": _state["title"], "pos": _state["pos"], "dur": _state["dur"]})
            elif u.path == "/api/progress":
                prog = {}
                if _progress_path.exists():
                    prog = json.loads(_progress_path.read_text(encoding="utf-8"))
                self.send_json({"ok": True, "pos": prog.get(path, 0)})
            else:
                self.send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)[-300:]})

    def serve_file(self, dest):
        size = dest.stat().st_size
        ctype = mimetypes.guess_type(dest.name)[0] or "application/octet-stream"
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        start, end = 0, size - 1
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(dest, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def serve_stream(self, path, size):
        dest = cache_path(path)
        if dest.exists() and dest.stat().st_size > 0:
            return self.serve_file(dest)
        if not size:
            for f in _index["files"]:
                if f["path"] == path:
                    size = f["size"]; break
        if not size:
            return self.serve_file(ensure_cached(path))
        # background full download so next open is instant
        threading.Thread(target=lambda: _bg_cache(path), daemon=True).start()
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        start, end = 0, size - 1
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        proc = subprocess.Popen(
            ["rclone", "cat", f"{REMOTE}:{path}", "--offset", str(start),
             "--count", str(end - start + 1), "--retries", "3"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(262144)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.kill()

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            body = {}
        if u.path == "/api/refresh":
            _list_cache.clear()
            threading.Thread(target=build_index, daemon=True).start()
            self.send_json({"ok": True})
        elif u.path == "/api/progress":
            prog = {}
            if _progress_path.exists():
                try:
                    prog = json.loads(_progress_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            prog[body.get("path", "")] = body.get("pos", 0)
            _progress_path.write_text(json.dumps(prog), encoding="utf-8")
            self.send_json({"ok": True})
        elif u.path == "/api/report":
            _state["playing"] = bool(body.get("playing"))
            _state["title"] = body.get("title", "")
            _state["pos"] = body.get("pos", 0) or 0
            _state["dur"] = body.get("dur", 0) or 0
            _state["at"] = time.time()
            if body.get("started"):
                _post("http://127.0.0.1:8091/api/music/control", {"action": "pause"})
                _post("http://127.0.0.1:8098/api/voice/control", {"action": "pause"})
            self.send_json({"ok": True})
        else:
            self.send_json({"ok": False}, 404)


if __name__ == "__main__":
    load_index()
    threading.Thread(target=watch_client, daemon=True).start()
    threading.Thread(target=watch_qqmusic, daemon=True).start()
    print(f"drive service on 127.0.0.1:{PORT}, remote={REMOTE}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

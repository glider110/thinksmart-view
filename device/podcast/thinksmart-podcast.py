#!/usr/bin/env python3
"""ThinkSmart 播客服务：RSS / 小宇宙网页解析 / 本地频道 + 触屏播放 + 断点续播 + 语音点播。
纯标准库，设备 Python 3.12 直接跑。默认端口 8098。
订阅写在同目录 subscriptions.json，每项三选一：
  {"name": "节目名", "rss": "https://..."}
  {"name": "节目名", "xiaoyuzhou": "<24位播客id 或 xiaoyuzhoufm.com/podcast/<id> 链接>"}
  {"name": "我的播客", "local_dir": "/home/ubuntu/.../music/podcast"}
语音接口（bridge self.podcast.* 调用）：
  POST /api/voice/play    {"query": "节目或单集关键词，空/最新=最新一集"}
  POST /api/voice/control {"action": "pause|resume|stop|next|prev|speed", "speed": 1.25}
  GET  /api/state         页面轮询，seq 变化时执行动作
注：小宇宙网页只带最近 15 集；xyzfm RSS 被 IP ACL 拦截，故走网页解析。
"""
import json, os, re, threading, time, urllib.request, xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PODCAST_PORT", "8098"))
CACHE_TTL = 1800
_cache = {}
_lock = threading.Lock()
_state = {"seq": 0, "action": None, "episode": None, "playlist": [],
          "sub_name": "", "playing": False, "speed": 1.0, "updated": 0,
          "focus": {"mode": "none", "reason": ""}}
_podcast_started_at = 0.0  # 播客刚开始播放的时刻，给“暂停 QQ 音乐”留宽限期
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

def load_subs():
    try:
        return json.load(open(os.path.join(BASE, "subscriptions.json"), encoding="utf-8"))
    except Exception:
        return []

def load_progress():
    try:
        return json.load(open(os.path.join(BASE, "progress.json"), encoding="utf-8"))
    except Exception:
        return {}

def save_progress(d):
    p = os.path.join(BASE, "progress.json")
    json.dump(d, open(p + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(p + ".tmp", p)

IT = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"

def parse_rss(xml_bytes):
    root = ET.fromstring(xml_bytes)
    ch = root.find("channel")
    title = (ch.findtext("title") or "").strip()
    img_el = ch.find(f"{IT}image")
    image = img_el.get("href") if img_el is not None else ""
    eps = []
    for item in ch.findall("item"):
        enc = item.find("enclosure")
        if enc is None or not enc.get("url"):
            continue
        eps.append({
            "title": (item.findtext("title") or "").strip(),
            "audio": enc.get("url"),
            "date": (item.findtext("pubDate") or "")[:25],
            "duration": (item.findtext(f"{IT}duration") or "").strip(),
            "guid": (item.findtext("guid") or enc.get("url")).strip(),
        })
    return {"title": title, "image": image, "episodes": eps}

def _fmt_dur(sec):
    try:
        sec = int(float(sec))
    except Exception:
        return str(sec or "")
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def parse_xiaoyuzhou(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("小宇宙页面无 __NEXT_DATA__")
    pod = json.loads(m.group(1))["props"]["pageProps"]["podcast"]
    eps = []
    for e in pod.get("episodes") or []:
        url = ((e.get("enclosure") or {}).get("url")
               or (((e.get("media") or {}).get("source") or {}).get("url")) or "")
        if not url:
            continue
        eps.append({
            "title": (e.get("title") or "").strip(),
            "audio": url,
            "date": (e.get("pubDate") or "")[:10],
            "duration": _fmt_dur(e.get("duration")),
            "guid": "xyz:" + (e.get("eid") or url),
        })
    img = pod.get("image") or {}
    return {"title": (pod.get("title") or "").strip(),
            "image": img.get("picUrl") or img.get("smallPicUrl") or "",
            "episodes": eps}

def fetch_xiaoyuzhou(raw):
    m = re.search(r"[0-9a-f]{24}", str(raw or ""))
    if not m:
        raise ValueError("小宇宙播客 id 无效")
    pid = m.group(0)
    now = time.time()
    hit = _cache.get("xyz:" + pid)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    req = urllib.request.Request(f"https://www.xiaoyuzhoufm.com/podcast/{pid}",
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = parse_xiaoyuzhou(r.read().decode("utf-8", "replace"))
    _cache["xyz:" + pid] = (now, data)
    return data

def fetch_feed(url):
    now = time.time()
    hit = _cache.get(url)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = parse_rss(r.read())
    _cache[url] = (now, data)
    return data

def local_episodes(d):
    eps = []
    if os.path.isdir(d):
        _num = {"一":1,"二":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"十":10}
        def _key(fn):
            m = re.search(r"第([一二三四五六七八九十\d]+)[期集]", fn)
            n = _num.get(m.group(1), None) if m else None
            if n is None and m:
                try: n = int(m.group(1))
                except Exception: n = 999
            return (n if n is not None else 999, fn)
        files = sorted(os.listdir(d), key=_key)
        stems_mp3 = {os.path.splitext(f)[0] for f in files if f.lower().endswith(".mp3")}
        for fn in files:
            if fn.lower().endswith((".mp3", ".m4a", ".wav", ".ogg")):
                if not fn.lower().endswith(".mp3") and os.path.splitext(fn)[0] in stems_mp3:
                    continue
                eps.append({"title": os.path.splitext(fn)[0],
                            "audio": "/local/" + urllib.request.quote(fn),
                            "date": "", "duration": "", "guid": "local:" + fn})
    return {"title": os.path.basename(d.rstrip("/")), "image": "", "episodes": eps}

def get_feed(sub):
    if sub.get("local_dir"):
        return local_episodes(sub["local_dir"])
    if sub.get("xiaoyuzhou"):
        return fetch_xiaoyuzhou(sub["xiaoyuzhou"])
    return fetch_feed(sub["rss"])

def _norm(s):
    return re.sub(r"[\s，。！？,.!?《》\"'“”·\-—_]", "", str(s or "")).lower()

def voice_play(query):
    q_raw = str(query or "").strip()
    q = _norm(q_raw)
    for w in ("播放", "听一下", "听", "播客", "最新一期", "最新一集", "最新", "的"):
        q = q.replace(w, "")
    subs = load_subs()
    if not subs:
        return {"ok": False, "message": "播客还没有订阅节目"}
    feeds = []
    for s in subs:
        try:
            feeds.append((s, get_feed(s)))
        except Exception as e:
            feeds.append((s, {"title": s.get("name", ""), "episodes": [], "error": str(e)}))
    chosen = None
    if q:
        for s, f in feeds:
            if q in _norm(s.get("name")) or q in _norm(f.get("title")):
                if f["episodes"]:
                    chosen = (s, f, f["episodes"][0])
                break
        if not chosen:
            for s, f in feeds:
                for e in f["episodes"]:
                    if q in _norm(e["title"]):
                        chosen = (s, f, e)
                        break
                if chosen:
                    break
        if not chosen:
            names = "、".join(s.get("name", "?") for s in subs)
            return {"ok": False, "message": f"没找到「{q_raw}」，订阅的节目有：{names}"}
    else:
        for s, f in feeds:
            if f["episodes"]:
                chosen = (s, f, f["episodes"][0])
                break
        if not chosen:
            return {"ok": False, "message": "订阅节目暂时拉不到单集"}
    s, f, ep = chosen
    with _lock:
        _state.update(seq=_state["seq"] + 1, action="play", episode=ep,
                      playlist=f["episodes"], sub_name=s.get("name", f.get("title", "")),
                      playing=True, updated=time.time())
        st = dict(_state)
    _podcast_started()
    return {"ok": True, "message": f"正在播放{s.get('name','')}《{ep['title']}》",
            "episode": ep, "sub_name": st["sub_name"], "seq": st["seq"]}

def voice_control(action, speed=None):
    act = str(action or "").strip().lower()
    alias = {"暂停": "pause", "继续": "resume", "播放": "resume", "停止": "stop",
             "下一集": "next", "下一期": "next", "上一集": "prev", "上一期": "prev",
             "倍速": "speed", "打开": "open_ui", "open": "open_ui"}
    act = alias.get(act, act)
    if act not in ("pause", "resume", "stop", "next", "prev", "speed", "open_ui"):
        return {"ok": False, "message": f"不支持的播客控制：{action}"}
    with _lock:
        if act == "speed":
            try:
                _state["speed"] = max(0.5, min(2.5, float(speed))) if speed else \
                    {1.0: 1.25, 1.25: 1.5, 1.5: 2.0, 2.0: 0.8}.get(_state["speed"], 1.0)
            except Exception:
                pass
        _state.update(seq=_state["seq"] + 1, action=act, updated=time.time(),
                      playing=(act in ("resume", "next", "prev") or
                               (_state["playing"] and act in ("speed", "open_ui"))))
        st = dict(_state)
    if act in ("resume", "next", "prev"):
        _podcast_started()
    msg = {"pause": "播客已暂停", "resume": "继续播放播客", "stop": "播客已停止",
           "next": "播放下一集", "prev": "播放上一集", "open_ui": "已打开播客",
           "speed": f"播客倍速 {st['speed']}x"}[act]
    return {"ok": True, "message": msg, "seq": st["seq"], "speed": st["speed"]}

# ---- 音频焦点：和 QQ 音乐一样，别的音频响起时播客让路，播客响起时音乐让路 ----
# 语音对话/闹钟：暂停播客，对话结束自动续播；聆听中：压低音量；
# QQ 音乐/蓝牙手机开始播放：暂停播客（不自动续播）；播客开始：暂停 QQ 音乐。
def _post_json(url, body, timeout=3):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(65536)
        return True
    except Exception:
        return False

def _podcast_started():
    global _podcast_started_at
    _podcast_started_at = time.time()
    threading.Thread(target=_post_json,
                     args=("http://127.0.0.1:8091/api/music/control", {"action": "pause"}),
                     daemon=True).start()

def _set_focus(mode, reason=""):
    with _lock:
        if _state["focus"]["mode"] != mode:
            _state["focus"] = {"mode": mode, "reason": reason}
            _state["updated"] = time.time()
            print(f"podcast focus -> {mode} ({reason})", flush=True)

def _interrupt_podcast(reason):
    with _lock:
        if not _state["playing"]:
            return
        _state.update(seq=_state["seq"] + 1, action="pause", playing=False,
                      updated=time.time())
    print(f"podcast interrupted by {reason}", flush=True)

def _watch_client_events():
    """盯语音客户端 SSE（和 QQ 音乐同一个流）：对话/闹钟暂停，聆听压低，蓝牙推流打断。"""
    voice_state, alarm, prev_bt = "idle", False, False
    while True:
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8090/events?keepalive=1&brief=1&nolevel=1")
            with urllib.request.urlopen(req, timeout=35) as r:
                event = ""
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        event = ""
                        continue
                    if line.startswith("event:"):
                        event = line[6:].strip()
                        continue
                    if not line.startswith("data:") or event not in ("state", "alarms", "bluetooth", "snapshot"):
                        continue
                    try:
                        data = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    bt = None
                    if event == "snapshot":
                        st = data.get("status") if isinstance(data.get("status"), dict) else {}
                        voice_state = str(st.get("state") or voice_state)
                        if isinstance(data.get("alarms"), dict):
                            alarm = bool(data["alarms"].get("ringing"))
                        bt = data.get("bluetooth")
                    elif event == "state":
                        voice_state = str(data.get("state") or voice_state)
                    elif event == "alarms":
                        alarm = bool(data.get("ringing"))
                    elif event == "bluetooth":
                        bt = data
                    if isinstance(bt, dict):
                        now_bt = any(isinstance(d, dict) and d.get("streaming")
                                     for d in bt.get("devices") or [])
                        if now_bt and not prev_bt:
                            _interrupt_podcast("bluetooth")
                        prev_bt = now_bt
                    if alarm or voice_state in ("connecting", "thinking", "speaking"):
                        _set_focus("pause", "alarm" if alarm else "voice")
                    elif voice_state == "listening":
                        _set_focus("duck", "listening")
                    else:
                        _set_focus("none")
        except Exception:
            _set_focus("none")
            voice_state, alarm, prev_bt = "idle", False, False
            time.sleep(3)

def _watch_qqmusic():
    """QQ 音乐开始播放（上升沿）时打断播客；播客刚开始的 3 秒内不打断（那是我们在停音乐）。"""
    prev = False
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8091/api/music/status", timeout=3) as r:
                st = json.loads(r.read().decode("utf-8", "replace"))
            playing = bool(st.get("playing")) and not st.get("paused")
            if playing and not prev and time.time() - _podcast_started_at > 3:
                _interrupt_podcast("music")
            prev = playing
        except Exception:
            pass
        time.sleep(1)


PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>播客</title><style>
body{margin:0;background:#10131a;color:#e8ecf4;font-family:sans-serif}
header{padding:14px 18px;font-size:22px;font-weight:700;display:flex;align-items:center;gap:12px}
header .sp{flex:1}
.navbtn{background:#232a3a;color:#e8ecf4;border:0;border-radius:12px;padding:10px 18px;font-size:16px}
#subs{display:flex;gap:10px;padding:0 18px;flex-wrap:wrap}
.sub{background:#1d2331;border-radius:12px;padding:12px 16px;font-size:17px;border:2px solid transparent}
.sub.on{border-color:#3ddc97}
#eps{padding:14px 18px 150px}
.ep{padding:14px 10px;border-bottom:1px solid #232a3a;font-size:17px}
.ep small{color:#8b96ad;display:block;margin-top:4px}
.ep.playing{color:#3ddc97}
#bar{position:fixed;left:0;right:0;bottom:0;background:#171c28;padding:12px 18px}
#now{font-size:16px;margin-bottom:8px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row{display:flex;align-items:center;gap:14px}
button{background:#3ddc97;border:0;border-radius:50%;width:56px;height:56px;font-size:24px}
button.ghost{background:#232a3a;color:#e8ecf4;width:auto;border-radius:12px;padding:0 16px;font-size:16px}
input[type=range]{flex:1;height:36px}
</style></head><body>
<header>🎙️ 播客<span class="sp"></span>
<button class="navbtn" id="toMusic">返回音乐</button>
<button class="navbtn" id="toHome">主页</button></header>
<div id="subs"></div><div id="eps">加载中…</div>
<div id="bar"><div id="now">未播放</div><div class="row">
<button id="pp">▶</button><input id="seek" type="range" min="0" max="1000" value="0">
<span id="tm">0:00</span><button class="ghost" id="spd">1.0x</button></div></div>
<audio id="au"></audio><script>
const $=id=>document.getElementById(id), au=$('au');
let cur=null, prog={}, playlist=[], lastSeq=0, curSpeed=1, focusPaused=false;
const fmt=s=>{s=Math.floor(s||0);return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function nav(url){if(window.parent!==window){window.parent.postMessage({ts:'sub',cmd:'navigate',url},'*');}
 else location.href=url;}
$('toMusic').onclick=()=>nav('http://127.0.0.1:8091/');
$('toHome').onclick=()=>{if(window.parent!==window)window.parent.postMessage({ts:'sub',cmd:'close'},'*');
 else location.href='http://127.0.0.1:8095/';};
async function loadSubs(){const r=await fetch('/api/subscriptions');const d=await r.json();prog=d.progress||{};
 $('subs').innerHTML=d.subscriptions.map((s,i)=>`<div class="sub" data-i="${i}">${esc(s.name)}</div>`).join('');
 document.querySelectorAll('.sub').forEach(el=>el.onclick=()=>loadEps(+el.dataset.i));
 if(d.subscriptions.length)loadEps(0); else $('eps').textContent='还没有订阅。';}
async function loadEps(i){document.querySelectorAll('.sub').forEach((e,j)=>e.classList.toggle('on',i===j));
 $('eps').textContent='加载中…';const r=await fetch('/api/episodes?i='+i);const d=await r.json();
 if(d.error){$('eps').textContent='拉取失败：'+d.error;return;}
 playlist=d.episodes;
 $('eps').innerHTML=d.episodes.map((e,j)=>{const p=prog[e.guid];
  return `<div class="ep" data-j="${j}">${esc(e.title)}<small>${esc(e.date)} ${esc(e.duration)}${p?' · 听到 '+fmt(p.pos):''}</small></div>`}).join('');
 document.querySelectorAll('.ep').forEach(el=>el.onclick=()=>play(playlist[+el.dataset.j]));}
function play(ep){if(!ep)return;cur=ep;au.src=ep.audio;au.playbackRate=curSpeed;
 $('now').textContent=ep.title;
 document.querySelectorAll('.ep').forEach(e=>e.classList.remove('playing'));
 const idx=playlist.findIndex(e=>e.guid===ep.guid);
 if(idx>=0){const el=document.querySelectorAll('.ep')[idx];if(el)el.classList.add('playing');}
 au.onloadedmetadata=()=>{const p=prog[ep.guid];
  if(p&&p.pos>10&&p.pos<au.duration-15)au.currentTime=p.pos;au.play();};
 fetch('/api/report',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({episode:ep,playlist})});}
function step(d){if(!playlist.length)return;
 let i=cur?playlist.findIndex(e=>e.guid===cur.guid):-1;
 i=Math.max(0,Math.min(playlist.length-1,i+d));play(playlist[i]);}
$('pp').onclick=()=>{focusPaused=false;if(!cur&&playlist.length)play(playlist[0]);
 else au.paused?au.play():au.pause();};
au.onplay=()=>{$('pp').textContent='⏸';
 fetch('/api/report',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({started:true})});};au.onpause=()=>{$('pp').textContent='▶';save();};
au.onended=()=>{save();step(1);};
au.ontimeupdate=()=>{if(au.duration)$('seek').value=au.currentTime/au.duration*1000;
 $('tm').textContent=fmt(au.currentTime)+' / '+fmt(au.duration);
 if(Math.floor(au.currentTime)%5===0)save();};
$('seek').oninput=e=>{if(au.duration)au.currentTime=e.target.value/1000*au.duration;};
const speeds=[1,1.25,1.5,2,0.8];let si=0;
function setSpeed(v){curSpeed=v;au.playbackRate=v;$('spd').textContent=v+'x';
 si=Math.max(0,speeds.indexOf(v));}
$('spd').onclick=()=>setSpeed(speeds[(si+1)%speeds.length]);
function save(){if(!cur||!au.currentTime)return;prog[cur.guid]={pos:au.currentTime,dur:au.duration||0};
 fetch('/api/progress',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({guid:cur.guid,pos:au.currentTime,dur:au.duration||0})});}
async function poll(){try{const r=await fetch('/api/state');const st=await r.json();
 if(st.seq&&st.seq!==lastSeq){const first=lastSeq===0;lastSeq=st.seq;
  if(st.speed&&st.speed!==curSpeed)setSpeed(st.speed);
  if(st.action==='play'&&st.episode){if(st.playlist&&st.playlist.length)playlist=st.playlist;
   if(!cur||cur.guid!==st.episode.guid||au.paused)play(st.episode);}
  else if(first){}
  else if(st.action==='pause')au.pause();
  else if(st.action==='resume'){if(cur)au.play();else if(st.episode)play(st.episode);}
  else if(st.action==='stop'){au.pause();au.currentTime=0;}
  else if(st.action==='next')step(1);
  else if(st.action==='prev')step(-1);
 }
 // 音频焦点：对话/闹钟暂停并自动续播，聆听时压低音量
 const fm=(st.focus&&st.focus.mode)||'none';
 au.volume=fm==='duck'?0.2:1;
 if(fm==='pause'&&cur&&!au.paused){focusPaused=true;au.pause();}
 else if(fm==='none'&&focusPaused){focusPaused=false;if(cur)au.play();}
 }catch(e){} setTimeout(poll,800);}
// kiosk overlay handshake: without this the parent keeps showing 正在打开播客
if(window.parent&&window.parent!==window){try{window.parent.postMessage({ts:"sub",cmd:"ready"},location.hostname==="localhost"?"http://localhost:8090":"http://127.0.0.1:8090")}catch(e){}}
loadSubs();poll();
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
        u = urlparse(self.path)
        if u.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/subscriptions":
            subs = load_subs()
            self.send_json({"subscriptions": [{"name": s.get("name", "?")} for s in subs],
                            "progress": load_progress()})
        elif u.path == "/api/episodes":
            subs = load_subs()
            try:
                i = int(parse_qs(u.query).get("i", ["0"])[0])
                self.send_json(get_feed(subs[i]))
            except Exception as e:
                self.send_json({"error": str(e), "episodes": []})
        elif u.path == "/api/state":
            with _lock:
                self.send_json(dict(_state))
        elif u.path.startswith("/local/"):
            self.serve_local(u.path[len("/local/"):])
        else:
            self.send_json({"error": "not found"}, 404)

    def serve_local(self, name):
        name = os.path.basename(urllib.request.unquote(name))
        for s in load_subs():
            d = s.get("local_dir")
            if d and os.path.isfile(os.path.join(d, name)):
                p = os.path.join(d, name)
                size = os.path.getsize(p)
                rng = self.headers.get("Range", "")
                m = re.match(r"bytes=(\d+)-(\d*)", rng)
                start = int(m.group(1)) if m else 0
                end = int(m.group(2)) if m and m.group(2) else size - 1
                end = min(end, size - 1)
                self.send_response(206 if m else 200)
                ctype = "audio/mp4" if name.lower().endswith(".m4a") else "audio/mpeg"
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                with open(p, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = f.read(min(65536, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                return
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            d = {}
        if path == "/api/progress":
            prog = load_progress()
            prog[d["guid"]] = {"pos": d.get("pos", 0), "dur": d.get("dur", 0), "at": time.time()}
            save_progress(prog)
            self.send_json({"ok": True})
        elif path == "/api/voice/play":
            self.send_json(voice_play(d.get("query", "")))
        elif path == "/api/voice/control":
            self.send_json(voice_control(d.get("action", ""), d.get("speed")))
        elif path == "/api/report":
            with _lock:
                if d.get("episode"):
                    _state["episode"] = d["episode"]
                if d.get("playlist"):
                    _state["playlist"] = d["playlist"]
                _state["playing"] = True
                _state["updated"] = time.time()
            _podcast_started()  # 播客响起，QQ 音乐让路
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "not found"}, 404)

if __name__ == "__main__":
    threading.Thread(target=_watch_client_events, daemon=True).start()
    threading.Thread(target=_watch_qqmusic, daemon=True).start()
    print(f"podcast service on 127.0.0.1:{PORT}, subs={len(load_subs())}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

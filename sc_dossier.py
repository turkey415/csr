"""Fork add-on: Dossier section.

Makes an animated "personnel dossier" video (ASOP-terminal look: stats counting up, top ships,
activity chart, analyst notes, CLEARED FOR DUTY stamp) for you or for a friend.

- Your own: built from CSR's archive for the handle you pick.
- A friend's: from their CSR export (Backup & transfer -> Download archive). The export is kept in
  its own dossier folder and is never merged into your archive, so their sessions never mix into
  your stats.

Each dossier is a folder <app_dir>/dossiers/<slug>/ with profile.json, data.js, photo, ship_<n>.jpg,
optional narration.json + narration audio, and out/ for the rendered videos.

The page (dossier/dossier.html) draws any moment from one time value, render(t). Rendering steps it
frame by frame in headless Chrome/Edge over the DevTools protocol and pipes frames to ffmpeg; the
soundtrack (sc_dossier_audio.py, needs numpy) is made from the page's own event list. Rendering is
optional: needs a Chromium browser + ffmpeg on this PC. Preview works everywhere.

sc_stats sets SC (the running sc_stats module) and calls get()/post() from its request handler.
"""
import base64
import collections
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zlib
from datetime import date, datetime

import sc_history
import sc_names

SC = None                      # the running sc_stats module (set by sc_stats)
YEAR_SHIFT = 930               # in-universe date = real date + 930 years
SILENT_LEN = 41.5
FPS = 30
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,80}$")
JOBS = {}                      # slug -> render progress
_RENDER_LOCK = threading.Lock()
_LOCK = threading.Lock()


def assets_dir():
    return os.path.join(SC.resource_dir(), "dossier")


def store():
    d = os.path.join(SC.app_dir(), "dossiers")
    os.makedirs(d, exist_ok=True)
    return d


def pdir(slug):
    if not SLUG_RE.match(slug or ""):
        raise ValueError("bad dossier id")
    return os.path.join(store(), slug)


def sc_date(iso):
    d = date.fromisoformat(iso[:10])
    return f"{d.year + YEAR_SHIFT}.{d.month:02d}.{d.day:02d}"


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
#  Sessions
# --------------------------------------------------------------------------- #

def _sessions(prof, slug):
    if prof.get("source") == "import":
        arc = _read_json(os.path.join(pdir(slug), "archive.json"), {}) or {}
        out = []
        for s in arc.get("sessions", []):
            try:
                out.append(SC._deser_session(s))
            except Exception:
                out.append(s)
        return out
    return SC.load_archive()


def _handles(sessions):
    c = collections.Counter(s.get("handle") for s in sessions if s.get("handle"))
    return [[h, n] for h, n in c.most_common()]


# --------------------------------------------------------------------------- #
#  Data for the page (same numbers as ~/sc-dossier/tools/build_data.py)
# --------------------------------------------------------------------------- #

ROLE = {"Cargo & transport": "LOGISTICS", "Combat": "COMBAT", "Industrial": "INDUSTRY",
        "Exploration": "EXPLORATION", "Support": "SUPPORT", "Ground vehicles": "GROUND OPS"}


def _dots(label, value, width=20, line=61):
    head = f"> {label} {'.' * max(2, width - len(label))} "
    value = str(value)
    if len(head) + len(value) > line:        # keep it inside the notes panel
        value = value[: line - len(head) - 1].rstrip() + "…"
    return (head + value).upper()


def build(slug):
    """(Re)build data.js + ship pictures for a dossier. Returns a summary for the page."""
    d = pdir(slug)
    prof = _read_json(os.path.join(d, "profile.json"))
    if not prof:
        raise ValueError("no such dossier")
    sessions = _sessions(prof, slug)
    hs = _handles(sessions)
    if not hs:
        raise ValueError("no sessions with a pilot handle in this data")
    handle = prof.get("handle") if prof.get("handle") in [h for h, _ in hs] else hs[0][0]
    prof["handle"] = handle
    until = prof.get("until") or ""
    S = [s for s in sessions if s.get("handle") == handle and s.get("start")
         and (not until or str(s["start"])[:10] <= until)]
    S.sort(key=lambda s: str(s["start"]))
    if not S:
        raise ValueError(f"no sessions for {handle}")
    first, last = str(S[0]["start"])[:10], str(S[-1]["start"])[:10]

    def total(k):
        return sum(s.get(k) or 0 for s in S if isinstance(s.get(k), (int, float)))

    def counter(k):
        c = collections.Counter()
        for s in S:
            v = s.get(k) or {}
            if isinstance(v, dict):
                for key, n in v.items():
                    c[key] += n if isinstance(n, (int, float)) else 1
        return c

    hours = sum(max(0, s.get("dur") or 0) for s in S) / 3600
    contracts = counter("contracts_done")
    deaths = int(total("deaths"))
    scu = int(total("haul_scu"))
    hauled = counter("haul_com")

    hist = sc_history.payload(S, SC._history_ship)
    acct = next(iter(hist.values())) if hist else {"ships": {}, "days": [], "play": []}
    ships = list(acct["ships"].items())
    types = collections.Counter()
    for _n, (t, h) in ships:
        types[t] += h
    play = acct.get("play") or []
    step = 7 if len(play) >= 42 else 1
    weeks = [round(sum(play[i:i + step]), 1) for i in range(0, len(play), step)] or [0.0]
    if len(weeks) < 2:
        weeks.append(0.0)

    places = collections.Counter(p for s in S for p in (s.get("places") or []))
    ports = {"City": collections.Counter(), "Station": collections.Counter()}
    for code, n in places.items():
        try:
            name, _sys, kind = SC.place_name(code)
        except Exception:
            continue
        if kind in ports and name:
            ports[kind][name] += n
    port = (ports["City"] or ports["Station"] or collections.Counter({"UNKNOWN": 1})).most_common(1)[0][0]
    systems = collections.Counter(x for s in S for x in (s.get("systems") or []))
    guns = collections.Counter()
    for cls, c in counter("weapons").items():
        try:
            if sc_names.is_noise(cls):
                continue
            nm, kind = sc_names.weapon_display(cls)
        except Exception:
            continue
        if kind == "gun":
            guns[nm] += c
    roles = [ROLE[t] for t, _ in types.most_common() if t in ROLE][:2]

    notes = [_dots("PRIMARY ROLE", " / ".join(roles) or "UNKNOWN")]
    if guns:
        notes.append(_dots("SIGNATURE WEAPON", guns.most_common(1)[0][0]))
    if hauled:
        c, n = hauled.most_common(1)[0]
        notes.append(_dots("MOST HAULED", f"{c} · {int(n):,} SCU"))
    if contracts:
        c, n = contracts.most_common(1)[0]
        notes.append(_dots("FAVORED CONTRACT", f"{c} ×{n}"))
    notes.append(f"> TIMES DOWNED: {deaths} .... TIMES RETURNED: {deaths}")

    org = (prof.get("org") or "GXL FLEET").upper()
    name = (prof.get("name") or handle).upper()[:16]
    initials = "".join(w[0] for w in name.split() if w)[:2] or name[:2]
    file_id = (prof.get("file") or "").upper() or \
        f"{org.split()[0]}-{zlib.crc32(handle.encode()) % 9000 + 1000}-{initials}"
    fields = [["FAVORED SHIP", ships[0][0].upper() if ships else "UNKNOWN"], ["AFFILIATION", org],
              ["STATUS", "ACTIVE"], ["FIRST RECORD", sc_date(first)], ["LAST CONTACT", sc_date(last)],
              ["FREQUENT PORT", str(port).upper()],
              ["KNOWN SYSTEMS", " · ".join(x.upper() for x, _ in systems.most_common(3)) or "STANTON"],
              ["LOCATIONS LOGGED", str(len(places))]]
    stats = [["FLIGHT HOURS", round(hours), ""], ["SORTIES", len(S), ""],
             ["CONTRACTS DONE", sum(contracts.values()), ""], ["QUANTUM JUMPS", int(total("qt")), ""],
             ["CARGO HAULED", scu, "SCU"], ["TIMES DOWNED", deaths, ""]]

    # ship pictures (RSI store renders, from CSR's own image cache / fetcher)
    for f in os.listdir(d):
        if re.match(r"ship_\d+\.jpg$", f):
            os.remove(os.path.join(d, f))
    top, missing = [], []
    try:
        SC.load_img_cache()
    except Exception:
        pass
    for i, (n, (t, h)) in enumerate([x for x in ships if x[1][1] >= 0.5][:5]):
        img = ""
        try:
            rec = SC.SHIPS.match_display(n) if SC.SHIPS.ok else None
            uri = SC._ship_img(rec) if rec else None
            raw = None
            if uri and uri.startswith("data:image"):          # CSR 1.x: embedded picture
                raw = base64.b64decode(uri.split(",", 1)[1])
            elif uri and uri.startswith(("https://", "http://", "//")):   # CSR 2.x: the store render's url
                if uri.startswith("//"):
                    uri = "https:" + uri
                req = urllib.request.Request(uri, headers={"User-Agent": "CSR-dossier"})
                raw = urllib.request.urlopen(req, timeout=20).read(8 << 20)
            if raw and raw[:3] in (b"\xff\xd8\xff", b"\x89PN", b"RIF"):
                img = f"ship_{i}.jpg"
                with open(os.path.join(d, img), "wb") as f:
                    f.write(raw)
        except Exception:
            img = ""
        if not img:
            missing.append(n)
        top.append([n, [t, round(h, 1)], img])
    try:
        SC.save_img_cache()
    except Exception:
        pass
    if not top:
        top = [["NO SHIP ON RECORD", ["—", 0.0], ""]]

    data = {"handle": handle, "name": name, "org": org, "file": file_id, "first": first, "last": last,
            "step": step, "ships": top, "types": {k: round(v, 1) for k, v in types.items()}, "weeks": weeks,
            "fields": fields, "stats": stats, "notes": notes}
    with open(os.path.join(d, "data.js"), "w", encoding="utf-8") as f:
        f.write("window.DOSSIER_DATA=" + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + ";\n")
    prof.update({"built": datetime.now().isoformat(timespec="seconds"), "file_auto": file_id,
                 "name_shown": name, "missing_pictures": missing,
                 "script": _script(data, port, guns, roles, ships, weeks, step, first)})
    _write_json(os.path.join(d, "profile.json"), prof)
    return summary(slug)


def _script(data, port, guns, roles, ships, weeks, step, first):
    """Seven narration lines, one per section (for the narrated cut)."""
    st = {s[0]: s[1] for s in data["stats"]}
    peak = max(range(len(weeks)), key=lambda i: weeks[i]) if weeks else 0
    try:
        pd = date.fromordinal(date.fromisoformat(first).toordinal() + peak * step)
        when = pd.strftime("%B")
    except Exception:
        when = "recent weeks"
    def tc(x):   # "GXL FLEET" -> "GXL Fleet": short words stay capitals (acronyms)
        return " ".join(w if len(w) <= 3 else w.capitalize() for w in str(x).split())

    lines = [
        f"Accessing personnel file. {tc(data['org'])}, fleet eyes only.",
        f"Subject: {tc(data['name'])}. Affiliation, {tc(data['org'])}. Frequent port, {tc(port)}.",
        f"{st['FLIGHT HOURS']:,} flight hours across {st['SORTIES']:,} sorties. {st['CONTRACTS DONE']:,} contracts completed.",
        f"Favored ship: the {ships[0][0]}." if ships else "No favored ship on record.",
        f"Activity peaked in {when}.",
        "Analyst notes: primary role, " + (" and ".join(r.lower() for r in roles) or "unknown") +
        (f". Signature weapon, {guns.most_common(1)[0][0]}." if guns else "."),
        "Status: cleared for duty.",
    ]
    return lines


def summary(slug):
    d = pdir(slug)
    prof = _read_json(os.path.join(d, "profile.json"), {}) or {}
    out = os.path.join(d, "out")
    vids = []
    for cut in ("silent", "narrated", "short", "short_noaudio"):
        f = os.path.join(out, f"dossier_{cut}.mp4")
        if os.path.isfile(f):
            vids.append({"cut": cut, "file": f"out/dossier_{cut}.mp4", "size": os.path.getsize(f),
                         "when": datetime.fromtimestamp(os.path.getmtime(f)).isoformat(timespec="minutes")})
    return {"slug": slug, "source": prof.get("source"), "handle": prof.get("handle"), "name": prof.get("name") or "",
            "org": prof.get("org") or "GXL FLEET", "file": prof.get("file") or "", "file_auto": prof.get("file_auto"),
            "name_shown": prof.get("name_shown"), "built": prof.get("built"), "created": prof.get("created"),
            "import_name": prof.get("import_name"), "handles": prof.get("handles") or [],
            "has_photo": _photo_path(d) is not None, "has_data": os.path.isfile(os.path.join(d, "data.js")),
            "has_narration": os.path.isfile(os.path.join(d, "narration.json")),
            "missing_pictures": prof.get("missing_pictures") or [], "script": prof.get("script") or [],
            "videos": vids, "job": JOBS.get(slug)}


def list_all():
    out = []
    for slug in sorted(os.listdir(store())):
        if SLUG_RE.match(slug) and os.path.isfile(os.path.join(store(), slug, "profile.json")):
            out.append(summary(slug))
    out.sort(key=lambda s: s.get("created") or "", reverse=True)
    return out


def _new_slug(base):
    base = re.sub(r"[^a-z0-9]+", "-", (base or "pilot").lower()).strip("-")[:30] or "pilot"
    slug, i = base, 2
    while os.path.exists(os.path.join(store(), slug)):
        slug, i = f"{base}-{i}", i + 1
    return slug


def create(body):
    src = body.get("source")
    if src not in ("me", "import"):
        raise ValueError("source must be me or import")
    if src == "import":
        arc = body.get("archive")
        if not isinstance(arc, dict) or not isinstance(arc.get("sessions"), list):
            raise ValueError("That file isn't a CSR export (no sessions in it). In CSR: Backup & transfer → "
                             "Export backup → Download archive.")
        sessions = arc["sessions"]
    else:
        sessions = SC.load_archive()
    hs = _handles(sessions)
    if not hs:
        raise ValueError("No sessions with a pilot handle found.")
    handle = body.get("handle") or hs[0][0]
    slug = _new_slug(body.get("name") or handle)
    d = os.path.join(store(), slug)
    os.makedirs(os.path.join(d, "out"), exist_ok=True)
    if src == "import":
        _write_json(os.path.join(d, "archive.json"), {"app": arc.get("app"), "version": arc.get("version"),
                                                      "saved": arc.get("saved"), "sessions": sessions})
    _write_json(os.path.join(d, "profile.json"), {
        "source": src, "handle": handle, "name": (body.get("name") or "").strip()[:16],
        "org": (body.get("org") or "GXL FLEET").strip()[:24], "file": (body.get("file") or "").strip()[:20],
        "handles": hs[:12], "import_name": (body.get("import_name") or "")[:80],
        "created": datetime.now().isoformat(timespec="seconds")})
    return build(slug)


def update(body):
    slug = body.get("slug")
    d = pdir(slug)
    prof = _read_json(os.path.join(d, "profile.json"))
    if prof is None:
        raise ValueError("no such dossier")
    for k, n in (("name", 16), ("org", 24), ("file", 20), ("handle", 60)):
        if k in body:
            prof[k] = str(body[k] or "").strip()[:n]
    _write_json(os.path.join(d, "profile.json"), prof)
    return build(slug)


def _photo_path(d):
    for n in ("photo.jpg", "photo.png", "photo.webp"):
        if os.path.isfile(os.path.join(d, n)):
            return os.path.join(d, n)
    return None


def set_photo(body):
    d = pdir(body.get("slug"))
    m = re.match(r"^data:image/(jpeg|png|webp);base64,(.+)$", body.get("data") or "", re.S)
    if not m:
        raise ValueError("send a JPEG, PNG or WebP picture")
    raw = base64.b64decode(m.group(2))
    if len(raw) > 20 << 20:
        raise ValueError("picture is over 20 MB")
    for n in ("photo.jpg", "photo.png", "photo.webp"):
        try:
            os.remove(os.path.join(d, n))
        except OSError:
            pass
    with open(os.path.join(d, "photo." + ("jpg" if m.group(1) == "jpeg" else m.group(1))), "wb") as f:
        f.write(raw)
    return summary(body["slug"])


def delete(body):
    d = pdir(body.get("slug"))
    if (JOBS.get(body["slug"]) or {}).get("running"):
        raise ValueError("it is rendering right now")
    shutil.rmtree(d, ignore_errors=True)
    JOBS.pop(body["slug"], None)
    return {"ok": True}


# --------------------------------------------------------------------------- #
#  Rendering
# --------------------------------------------------------------------------- #

def _browser():
    for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
              "microsoft-edge-stable", "brave-browser"):
        p = shutil.which(n)
        if p:
            return p
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")):
        if os.path.isfile(p):
            return p
    return None


def tools():
    try:
        import numpy  # noqa: F401
        np_ok = True
    except Exception:
        np_ok = False
    return {"browser": _browser(), "ffmpeg": shutil.which("ffmpeg"), "numpy": np_ok}


class _WS:
    """Minimal RFC 6455 client (text frames, client masking) for the DevTools protocol."""

    def __init__(self, url):
        host, rest = url.split("://", 1)[1].split("/", 1)
        h, p = host.rsplit(":", 1)
        self.s = socket.create_connection((h, int(p)), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise ConnectionError("browser refused the DevTools connection")
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.n = 0

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(1 << 20)
            if not chunk:
                raise ConnectionError("browser closed the connection")
            self.buf += chunk

    def _recv(self):
        self._need(2)
        L = self.buf[1] & 0x7F
        off = 2
        if L == 126:
            self._need(4); L = struct.unpack(">H", self.buf[2:4])[0]; off = 4
        elif L == 127:
            self._need(10); L = struct.unpack(">Q", self.buf[2:10])[0]; off = 10
        self._need(off + L)
        payload, self.buf = self.buf[off:off + L], self.buf[off + L:]
        return json.loads(payload.decode())

    def call(self, method, **params):
        self.n += 1
        data = json.dumps({"id": self.n, "method": method, "params": params}).encode()
        head = bytearray([0x81])
        L = len(data)
        if L < 126:
            head.append(0x80 | L)
        elif L < 65536:
            head.append(0x80 | 126); head += struct.pack(">H", L)
        else:
            head.append(0x80 | 127); head += struct.pack(">Q", L)
        mask = os.urandom(4)
        self.s.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        while True:
            m = self._recv()
            if m.get("id") == self.n:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def _record(job, port, slug, out, secs, cues, page="view", size=(1920, 1080)):
    """Step render(t) in a headless browser and pipe JPEG frames to ffmpeg.
    page "short" is the vertical cut; secs None = the page's own length (window.LEN)."""
    browser = _browser()
    dbg = 9300 + int.from_bytes(os.urandom(2), "big") % 600
    profile_dir = tempfile.mkdtemp(prefix="csr-dossier-browser-")
    proc = subprocess.Popen([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--mute-audio",
                             f"--remote-debugging-port={dbg}", f"--user-data-dir={profile_dir}",
                             f"--window-size={size[0]},{size[1]}", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = ff = None
    try:
        tgt = None
        for _ in range(75):
            time.sleep(0.2)
            try:
                lst = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/list", timeout=2).read())
                tgt = next((t for t in lst if t.get("type") == "page"), None)
                if tgt:
                    break
            except Exception:
                pass
        if not tgt:
            raise RuntimeError("the browser did not start")
        ws = _WS(tgt["webSocketDebuggerUrl"])
        ws.call("Emulation.setDeviceMetricsOverride", width=size[0], height=size[1], deviceScaleFactor=1, mobile=False)
        q = urllib.parse.urlencode({"p": f"files/{slug}", "t": "0", **({"cues": cues} if cues else {})})
        ws.call("Page.navigate", url=f"http://127.0.0.1:{port}/dossier/{page}?{q}")
        time.sleep(1.5)
        ws.call("Runtime.evaluate", expression="document.fonts.ready", awaitPromise=True)
        ev = ws.call("Runtime.evaluate", expression="JSON.stringify(EVENTS())", returnByValue=True)
        with open(out.replace(".mp4", ".events.json"), "w") as f:
            f.write(ev["result"]["value"])
        if secs is None:
            secs = float(ws.call("Runtime.evaluate", expression="window.LEN||0", returnByValue=True)["result"]["value"]) or 22.0
        n = int(round(secs * FPS))
        ff = subprocess.Popen([shutil.which("ffmpeg"), "-loglevel", "error", "-y", "-f", "image2pipe", "-framerate", str(FPS),
                               "-c:v", "mjpeg", "-i", "-", "-c:v", "libx264", "-preset", "medium", "-crf", "17",
                               "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        job.update(frames=n, frame=0)
        for f in range(n):
            if job.get("cancel"):
                raise RuntimeError("cancelled")
            ws.call("Runtime.evaluate", expression=f"render({f / FPS})")
            shot = ws.call("Page.captureScreenshot", format="jpeg", quality=92)
            ff.stdin.write(base64.b64decode(shot["data"]))
            job["frame"] = f + 1
        ff.stdin.close()
        if ff.wait() != 0:
            raise RuntimeError("ffmpeg failed: " + ff.stderr.read().decode("utf-8", "replace")[-300:])
    finally:
        if ws:
            ws.close()
        if ff and ff.poll() is None:
            ff.kill()
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
        shutil.rmtree(profile_dir, ignore_errors=True)


def _render_job(slug, port, cuts):
    job = JOBS[slug]
    d = pdir(slug)
    out = os.path.join(d, "out")
    os.makedirs(out, exist_ok=True)
    try:
        with _RENDER_LOCK:
            import sc_dossier_audio
            for i, cut in enumerate(cuts):
                job.update(cut=cut, step=f"{i + 1}/{len(cuts)}", stage="video")
                page, size = "view", (1920, 1080)
                if cut == "narrated":
                    nar = _read_json(os.path.join(d, "narration.json"))
                    cues = json.dumps(nar["cues"], separators=(",", ":"))
                    secs = float(nar["length"])
                elif cut == "short":   # vertical 9:16 for Shorts / TikTok / Reels
                    cues, secs, page, size = "", None, "short", (1080, 1920)
                else:
                    cues, secs = "", SILENT_LEN
                vid = os.path.join(out, f"{cut}_video.mp4")
                _record(job, port, slug, vid, secs, cues, page, size)
                job.update(stage="sound")
                sc_dossier_audio.mix(d, cut)
                for f in (vid, vid.replace(".mp4", ".events.json")):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
        job.update(stage="done", running=False, finished=time.time())
    except Exception as e:
        job.update(stage="error", error=str(e), running=False)


def render(body, port):
    slug = body.get("slug")
    d = pdir(slug)
    if not os.path.isfile(os.path.join(d, "data.js")):
        raise ValueError("build the dossier first")
    t = tools()
    missing = [k for k, v in (("a Chrome/Chromium/Edge browser", t["browser"]), ("ffmpeg", t["ffmpeg"]),
                              ("numpy (for the soundtrack)", t["numpy"])) if not v]
    if missing:
        raise ValueError("Rendering needs " + ", ".join(missing) + " on this PC. The preview works without them.")
    if (JOBS.get(slug) or {}).get("running"):
        raise ValueError("already rendering")
    cuts = ["silent"] if body.get("silent", True) else []
    if body.get("narrated") and os.path.isfile(os.path.join(d, "narration.json")):
        cuts.append("narrated")
    if body.get("short"):
        cuts.append("short")
    if body.get("only") in ("silent", "narrated", "short"):
        cuts = [body["only"]]
    if not cuts:
        raise ValueError("pick at least one cut")
    JOBS[slug] = {"running": True, "stage": "queued" if _RENDER_LOCK.locked() else "starting",
                  "started": time.time(), "cuts": cuts, "frame": 0, "frames": 0}
    threading.Thread(target=_render_job, args=(slug, port, cuts), daemon=True).start()
    return summary(slug)


def cancel(body):
    j = JOBS.get(body.get("slug"))
    if j and j.get("running"):
        j["cancel"] = True
    return {"ok": True}


# --------------------------------------------------------------------------- #
#  HTTP (called from sc_stats' handler)
# --------------------------------------------------------------------------- #

CTYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
          ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".mp4": "video/mp4", ".mp3": "audio/mpeg",
          ".json": "application/json"}

NO_PHOTO = b"""<svg xmlns="http://www.w3.org/2000/svg" width="380" height="458" viewBox="0 0 380 458">
<rect width="380" height="458" fill="#06202e"/><circle cx="190" cy="170" r="72" fill="#0f3a50"/>
<path d="M60 458c0-90 58-150 130-150s130 60 130 150z" fill="#0f3a50"/>
<text x="190" y="420" fill="#5fe3ff" font-family="monospace" font-size="20" text-anchor="middle" letter-spacing="4">NO IMAGE ON FILE</text></svg>"""


def get(path, query):
    """Returns (status, body bytes|str, content type, extra headers) or None if not ours."""
    if path in ("/dossier/view", "/dossier/short"):
        page = "short.html" if path.endswith("short") else "dossier.html"
        with open(os.path.join(assets_dir(), page), "rb") as f:
            return 200, f.read(), CTYPES[".html"], None
    if path == "/dossier/fonts.css":
        with open(os.path.join(assets_dir(), "fonts.css"), "rb") as f:
            return 200, f.read(), CTYPES[".css"], None
    if path == "/api/dossier/list":
        return 200, json.dumps({"dossiers": list_all(), "tools": tools(), "my_handles": _handles(SC.load_archive())[:12]}), CTYPES[".json"], None
    if path == "/api/dossier/status":
        slug = urllib.parse.parse_qs(query).get("slug", [""])[0]
        return 200, json.dumps(summary(slug)), CTYPES[".json"], None
    m = re.match(r"^/dossier/files/([a-z0-9][a-z0-9_-]{0,39})/(out/)?([A-Za-z0-9_][A-Za-z0-9_.-]*)$", path)
    if m:
        slug, sub, name = m.group(1), m.group(2) or "", m.group(3)
        d = pdir(slug)
        if name == "archive.json" or name == "profile.json":
            return 404, "{}", CTYPES[".json"], None
        if not sub and name == "photo.jpg":
            p = _photo_path(d)
            if not p:
                return 200, NO_PHOTO, "image/svg+xml", None
            return 200, open(p, "rb").read(), CTYPES[os.path.splitext(p)[1]], None
        p = os.path.join(d, sub, name)
        if not os.path.isfile(p):
            return 404, "not found", "text/plain", None
        extra = None
        if "dl=1" in query:
            extra = {"Content-Disposition": f'attachment; filename="{slug}-{name}"'}
        return 200, open(p, "rb").read(), CTYPES.get(os.path.splitext(name)[1], "application/octet-stream"), extra
    return None


def post(path, body_text, port):
    """Returns (status, json str) or None if not ours."""
    fns = {"/api/dossier/create": create, "/api/dossier/update": update, "/api/dossier/photo": set_photo,
           "/api/dossier/delete": delete, "/api/dossier/cancel": cancel}
    if path not in fns and path != "/api/dossier/render":
        return None
    try:
        body = json.loads(body_text or "{}")
        with _LOCK if path != "/api/dossier/render" else _nolock():
            res = render(body, port) if path == "/api/dossier/render" else fns[path](body)
        return 200, json.dumps({"ok": True, **(res if isinstance(res, dict) else {})})
    except Exception as e:
        return 200, json.dumps({"ok": False, "error": str(e)})


class _nolock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False



# --------------------------------------------------------------------------- #
#  Dashboard section (appended to CSR's page by render_html)
# --------------------------------------------------------------------------- #

NAV = '<a data-sec="dossier" data-label="Dossier"><span>🗂️</span> Dossier</a>'

ICON = ("dossier:_SVG('<rect x=\"4\" y=\"3\" width=\"16\" height=\"18\" rx=\"2\"/><circle cx=\"12\" cy=\"10\" r=\"3\"/>"
        "<path d=\"M7.5 17c1-2.2 2.6-3 4.5-3s3.5.8 4.5 3\" opacity=\".6\"/>'),")

CSS = r"""
/* ---- Dossier (fork addition) ---- */
.dsr-row{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.dsr-b{font:700 14px var(--font-display);letter-spacing:.5px;cursor:pointer;border-radius:8px;padding:9px 16px;
  border:1px solid rgba(95,227,255,.45);background:rgba(95,227,255,.10);color:var(--text,#e6f4ff)}
.dsr-b:hover{background:rgba(95,227,255,.2)}.dsr-b:disabled{opacity:.45;cursor:default}
.dsr-b.pri{background:linear-gradient(180deg,#2aa6c9,#1d7fa0);border-color:#5fe3ff;color:#fff}
.dsr-b.red{border-color:rgba(255,90,78,.5);background:rgba(255,90,78,.08)}
.dsr-in{font:14px var(--font-mono);background:rgba(0,0,0,.25);color:inherit;border:1px solid var(--line);
  border-radius:7px;padding:8px 10px;min-width:0}
.dsr-lbl{display:block;font:600 11px var(--font-mono);letter-spacing:.14em;text-transform:uppercase;color:var(--dim);margin:0 0 5px}
.dsr-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:14px}
.dsr-card{display:flex;gap:12px;align-items:center;padding:12px;border:1px solid var(--line);border-radius:10px;cursor:pointer;
  background:rgba(255,255,255,.02)}
.dsr-card:hover,.dsr-card.on{border-color:#5fe3ff;background:rgba(95,227,255,.07)}
.dsr-card img{width:54px;height:62px;object-fit:cover;border-radius:6px;background:#06202e}
.dsr-card b{display:block;font:700 15px var(--font-display)}
.dsr-card small{color:var(--dim);font:12px var(--font-mono)}
.dsr-ed{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:22px}
@media(max-width:1250px){.dsr-ed{grid-template-columns:1fr}}
.dsr-prev{position:relative;width:100%;aspect-ratio:16/9;overflow:hidden;border-radius:10px;border:1px solid var(--line);background:#000}
.dsr-prev iframe{position:absolute;left:0;top:0;width:1920px;height:1080px;border:0;transform-origin:0 0}
.dsr-form{display:flex;flex-direction:column;gap:12px}
.dsr-note{font:13px/1.5 var(--font-mono);color:var(--dim)}
.dsr-warn{font:13px/1.5 var(--font-mono);color:#ffb347}
.dsr-err{font:13px/1.5 var(--font-mono);color:#ff7a6e}
.dsr-bar{height:8px;border-radius:5px;background:rgba(255,255,255,.07);overflow:hidden}
.dsr-bar i{display:block;height:100%;background:linear-gradient(90deg,#2aa6c9,#5fe3ff);width:0}
.dsr-script{font:13px/1.6 var(--font-mono);margin:0;padding-left:20px}
.dsr-vid{width:100%;max-width:560px;border-radius:8px;border:1px solid var(--line);background:#000}
"""

JS = r"""
// ==== Dossier (fork addition) =============================================
// Animated personnel-dossier video for you or a friend (their CSR export).
let DSR={list:null, sel:null, tools:{}, mine:[], timer:0, msg:''};
const dsrE = s => String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function dsrPost(path, body){
  const r = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return r.json();
}
async function dsrLoad(){
  const r = await (await fetch('/api/dossier/list',{cache:'no-store'})).json();
  DSR.list=r.dossiers; DSR.tools=r.tools; DSR.mine=r.my_handles||[];
  if(DSR.sel && !DSR.list.find(d=>d.slug===DSR.sel)) DSR.sel=null;
}
function dsrCur(){ return DSR.list && DSR.list.find(d=>d.slug===DSR.sel); }
function secDossier(){
  if(!/^https?:/.test(location.protocol)){
    $('#content').innerHTML=group(1,'dossier','Dossier','Personnel dossier videos',
      `<div class="empty">Open CSR from its server (the CSR app) to make dossier videos.</div>`);
    return;
  }
  if(!DSR.list){ $('#content').innerHTML='<div class="empty">Loading dossiers…</div>'; dsrLoad().then(secDossier); return; }
  const mineOpts=DSR.mine.map(([h,n])=>`<option value="${dsrE(h)}">${dsrE(h)} (${n} sessions)</option>`).join('');
  const make=`<div class="dsr-row">
      <div><span class="dsr-lbl">Your own</span><div class="dsr-row">
        <select class="dsr-in" id="dsrMine">${mineOpts||'<option value="">no sessions yet</option>'}</select>
        <button class="dsr-b pri" id="dsrNewMe" ${DSR.mine.length?'':'disabled'}>New from my stats</button></div></div>
      <div style="width:24px"></div>
      <div><span class="dsr-lbl">A friend's</span><div class="dsr-row">
        <button class="dsr-b" id="dsrNewImp">New from a friend's CSR export…</button>
        <input type="file" id="dsrFile" accept=".json,application/json" hidden></div></div>
    </div>
    <p class="dsr-note" style="margin-top:12px">For a friend: they open CSR → Backup &amp; transfer → Export backup → <b>Download archive</b> and send you the
    <code>CSR-archive-….json</code> file. It stays inside this dossier and is never added to your own stats.</p>
    <div id="dsrMsg" class="${DSR.msg.startsWith('!')?'dsr-err':'dsr-note'}">${dsrE(DSR.msg.replace(/^!/,''))}</div>`;
  const cards=DSR.list.length?`<div class="dsr-cards">`+DSR.list.map(d=>`<div class="dsr-card${d.slug===DSR.sel?' on':''}" data-slug="${d.slug}">
      <img src="/dossier/files/${d.slug}/photo.jpg?v=${encodeURIComponent(d.built||'')}">
      <div><b>${dsrE(d.name_shown||d.handle)}</b><small>${dsrE(d.handle)} · ${d.source==='import'?'friend\'s export':'your stats'}</small><br>
      <small>${d.videos.length?d.videos.length+' video'+(d.videos.length>1?'s':''):'no video yet'}${d.job&&d.job.running?' · rendering…':''}</small></div></div>`).join('')+`</div>`
    :`<div class="empty">No dossiers yet. Make one above.</div>`;
  const c=dsrCur();
  $('#content').innerHTML=group(1,'dossier','Make a dossier','An animated personnel file of a pilot\'s career, as a video to share',make)+
    group(2,'dossier','Dossiers','Pick one to preview, edit and render',cards)+
    (c?group(3,'dossier',dsrE(c.name_shown||c.handle),'Preview, details and video',dsrEditor(c)):'');
  dsrWire();
  if(c) dsrFit();
}
function dsrEditor(c){
  const t=DSR.tools, can=t.browser&&t.ffmpeg&&t.numpy, j=c.job||{};
  const hs=(c.handles||[]).map(([h,n])=>`<option value="${dsrE(h)}"${h===c.handle?' selected':''}>${dsrE(h)} (${n})</option>`).join('');
  const vids=c.videos.map(v=>`<div style="margin-top:10px"><span class="dsr-lbl">${v.cut} cut · ${(v.size/1048576).toFixed(1)} MB · ${dsrE(v.when.replace('T',' '))}</span>
      <video class="dsr-vid" style="${v.cut.startsWith('short')?'max-width:300px':''}" controls preload="metadata" src="/dossier/files/${c.slug}/${v.file}?v=${encodeURIComponent(v.when)}"></video>
      <div><a class="dsr-b" style="display:inline-block;margin-top:6px;text-decoration:none" href="/dossier/files/${c.slug}/${v.file}?dl=1">Download ${v.cut} MP4</a></div></div>`).join('');
  const busy=j.running, pct=j.frames?Math.round(100*j.frame/j.frames):0;
  const prog=busy?`<div class="dsr-note" id="dsrStage">${dsrStage(j)}</div><div class="dsr-bar"><i id="dsrBar" style="width:${pct}%"></i></div>`:
    (j.stage==='error'?`<div class="dsr-err">Render failed: ${dsrE(j.error)}</div>`:'');
  return `<div class="dsr-ed"><div>
      <div class="dsr-prev" id="dsrPrev"><iframe id="dsrFrame" src="/dossier/view?p=files/${c.slug}&t=39&v=${encodeURIComponent(c.built||'')}"></iframe></div>
      <div class="dsr-row" style="margin-top:10px">
        <button class="dsr-b" id="dsrPlay">▶ Play preview</button>
        <button class="dsr-b" id="dsrStill">Show finished frame</button>
        <button class="dsr-b" id="dsrPlayShort">▶ Short (opens a tab)</button>
        <span class="dsr-note">The preview has no sound; the video does.</span></div>
      ${c.missing_pictures.length?`<p class="dsr-warn">No ship picture found for: ${dsrE(c.missing_pictures.join(', '))}.</p>`:''}
      <h4 style="margin:18px 0 6px">Video</h4>
      ${can?'':`<p class="dsr-warn">Rendering needs ${[!t.browser&&'Chrome, Chromium or Edge',!t.ffmpeg&&'ffmpeg',!t.numpy&&'numpy'].filter(Boolean).join(', ')} on this PC.</p>`}
      <div class="dsr-row">
        <button class="dsr-b pri" id="dsrRender" ${can&&!busy?'':'disabled'}>${c.videos.length?'Render again':'Render video'}</button>
        <label class="dsr-note"><input type="checkbox" id="dsrLong" checked> full cut (16:9)</label>
        ${c.has_narration?`<label class="dsr-note"><input type="checkbox" id="dsrNar" checked> narrated cut</label>`:''}
        <label class="dsr-note"><input type="checkbox" id="dsrShort" checked> short (9:16, 24 s, also a no-audio copy)</label>
        ${busy?`<button class="dsr-b red" id="dsrCancel">Cancel</button>`:''}</div>
      <div style="margin-top:10px">${prog}</div>
      ${vids}
    </div>
    <div class="dsr-form">
      <div><span class="dsr-lbl">Name on the file (max 16)</span><input class="dsr-in" id="dsrName" maxlength="16" style="width:100%" value="${dsrE(c.name)}" placeholder="${dsrE((c.handle||'').toUpperCase())}"></div>
      <div><span class="dsr-lbl">Pilot handle</span><select class="dsr-in" id="dsrHandle" style="width:100%">${hs}</select></div>
      <div><span class="dsr-lbl">Org</span><input class="dsr-in" id="dsrOrg" maxlength="24" style="width:100%" value="${dsrE(c.org)}"></div>
      <div><span class="dsr-lbl">File number</span><input class="dsr-in" id="dsrFileNo" maxlength="20" style="width:100%" value="${dsrE(c.file)}" placeholder="${dsrE(c.file_auto||'')}"></div>
      <button class="dsr-b pri" id="dsrSave">Save &amp; rebuild</button>
      <div><span class="dsr-lbl">Portrait</span>
        <div class="dsr-row"><button class="dsr-b" id="dsrPhotoBtn">${c.has_photo?'Change picture…':'Add picture…'}</button>
        <input type="file" id="dsrPhoto" accept="image/jpeg,image/png,image/webp" hidden></div>
        <p class="dsr-note">A screenshot of their character, head and shoulders, upright. It is cropped to fit.</p></div>
      <div><span class="dsr-lbl">Narration script</span>
        <ol class="dsr-script">${(c.script||[]).map(l=>`<li>${dsrE(l)}</li>`).join('')}</ol>
        <p class="dsr-note">${c.has_narration?'Narration is set up: the narrated cut can be rendered.':'For a narrated cut, have these lines voiced (ElevenLabs, one clip per line) and put them in this dossier\'s folder with tools/make_narration.py. Until then you get the silent cut, which has its own sound.'}</p></div>
      <div style="margin-top:8px"><button class="dsr-b red" id="dsrDel">Delete this dossier</button></div>
      <p class="dsr-note">${c.source==='import'?'Made from '+dsrE(c.import_name||'a CSR export'):'Made from your own CSR stats'} · rebuilt ${dsrE((c.built||'').replace('T',' '))}</p>
    </div></div>`;
}
function dsrStage(j){
  const cut=j.cut?` (${j.cut} cut${j.cuts&&j.cuts.length>1?', '+j.step:''})`:'';
  if(j.stage==='video') return `Recording frames${cut}: ${j.frame} / ${j.frames||'…'}`;
  if(j.stage==='sound') return `Making the soundtrack${cut}…`;
  if(j.stage==='queued') return 'Waiting for another render to finish…';
  return 'Starting the browser…';
}
function dsrFit(){
  const p=$('#dsrPrev'), f=$('#dsrFrame'); if(!p||!f) return;
  f.style.transform=`scale(${p.clientWidth/1920})`;
}
window.addEventListener('resize',()=>{ if($('#dsrPrev')) dsrFit(); });
function dsrSay(m){ DSR.msg=m; const e=$('#dsrMsg'); if(e){ e.className=m.startsWith('!')?'dsr-err':'dsr-note'; e.textContent=m.replace(/^!/,''); } }
async function dsrAfter(r, ok){
  if(!r.ok){ dsrSay('!'+r.error); alert(r.error); return; }
  if(r.slug) DSR.sel=r.slug;
  DSR.msg=ok||''; await dsrLoad(); secDossier(); dsrWatch();
}
function dsrShrink(file){   // keep uploads small: longest side 1100 px, JPEG
  return new Promise((res,rej)=>{
    const img=new Image(), url=URL.createObjectURL(file);
    img.onload=()=>{ const k=Math.min(1,1100/Math.max(img.width,img.height)); const c=document.createElement('canvas');
      c.width=Math.round(img.width*k); c.height=Math.round(img.height*k); c.getContext('2d').drawImage(img,0,0,c.width,c.height);
      URL.revokeObjectURL(url); res(c.toDataURL('image/jpeg',0.92)); };
    img.onerror=()=>rej(new Error('could not read that picture')); img.src=url;
  });
}
function dsrWire(){
  document.querySelectorAll('.dsr-card').forEach(e=>e.onclick=()=>{ DSR.sel=e.dataset.slug; secDossier(); dsrWatch(); });
  const me=$('#dsrNewMe'); if(me) me.onclick=async()=>{ me.disabled=true; dsrSay('Building from your stats…');
    dsrAfter(await dsrPost('/api/dossier/create',{source:'me',handle:$('#dsrMine').value}),'Made. Add a portrait, check the preview, then render.'); };
  $('#dsrNewImp').onclick=()=>$('#dsrFile').click();
  $('#dsrFile').onchange=async e=>{
    const f=e.target.files[0]; if(!f) return;
    dsrSay(`Reading ${f.name}…`);
    let arc; try{ arc=JSON.parse(await f.text()); }catch(err){ dsrSay('!That file is not JSON. Send the CSR "Download archive" file.'); return; }
    dsrSay('Building the dossier…');
    dsrAfter(await dsrPost('/api/dossier/create',{source:'import',archive:arc,import_name:f.name}),'Made from '+f.name+'. Add their portrait, check the preview, then render.');
  };
  const c=dsrCur(); if(!c) return;
  $('#dsrPlay').onclick=()=>{ $('#dsrFrame').src=`/dossier/view?p=files/${c.slug}&play=1&v=${Date.now()}`; };
  $('#dsrStill').onclick=()=>{ $('#dsrFrame').src=`/dossier/view?p=files/${c.slug}&t=39&v=${Date.now()}`; };
  $('#dsrSave').onclick=async()=>{ $('#dsrSave').disabled=true;
    dsrAfter(await dsrPost('/api/dossier/update',{slug:c.slug,name:$('#dsrName').value,org:$('#dsrOrg').value,
      file:$('#dsrFileNo').value,handle:$('#dsrHandle').value})); };
  $('#dsrPhotoBtn').onclick=()=>$('#dsrPhoto').click();
  $('#dsrPhoto').onchange=async e=>{ const f=e.target.files[0]; if(!f) return;
    try{ dsrAfter(await dsrPost('/api/dossier/photo',{slug:c.slug,data:await dsrShrink(f)})); }catch(err){ alert(err.message); } };
  const rb=$('#dsrRender'); if(rb) rb.onclick=async()=>{ rb.disabled=true;
    dsrAfter(await dsrPost('/api/dossier/render',{slug:c.slug,silent:$('#dsrLong').checked,
      narrated:!!($('#dsrNar')&&$('#dsrNar').checked),short:$('#dsrShort').checked})); };
  $('#dsrPlayShort').onclick=()=>window.open(`/dossier/short?p=files/${c.slug}&play=1`,'_blank');
  const cb=$('#dsrCancel'); if(cb) cb.onclick=async()=>{ await dsrPost('/api/dossier/cancel',{slug:c.slug}); };
  $('#dsrDel').onclick=async()=>{ if(!confirm(`Delete the dossier for ${c.name_shown||c.handle}? Its videos go too.`)) return;
    DSR.sel=null; dsrAfter(await dsrPost('/api/dossier/delete',{slug:c.slug}),'Deleted.'); };
}
function dsrWatch(){   // poll while the selected dossier renders
  clearTimeout(DSR.timer);
  const c=dsrCur(); if(!c||!(c.job&&c.job.running)) return;
  DSR.timer=setTimeout(async()=>{
    if(!$('#dsrPrev')) return;   // left the section
    const s=await (await fetch('/api/dossier/status?slug='+encodeURIComponent(c.slug),{cache:'no-store'})).json();
    const i=DSR.list.findIndex(d=>d.slug===s.slug); if(i>=0) DSR.list[i]=s;
    if(s.job&&s.job.running){ const st=$('#dsrStage'), b=$('#dsrBar');
      if(st) st.textContent=dsrStage(s.job); if(b) b.style.width=(s.job.frames?100*s.job.frame/s.job.frames:0)+'%'; dsrWatch(); }
    else secDossier();
  },1000);
}
window.addEventListener('message',e=>{ if(e.data&&e.data.dossier==='ended'&&$('#dsrStill')) setTimeout(()=>$('#dsrStill').click(),1500); });
"""

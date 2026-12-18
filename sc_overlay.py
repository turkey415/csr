"""In-game trade overlay (fork addition).

Two things, both from Game.log plus UEX's public prices (nothing touches the game):
  * Trade advice when you open a commodity terminal: for each item, the best place to
    sell it, buy/sell price, profit per SCU, margin and profit for a full load.
    After you buy, the shipment you actually bought (real prices from the log).
  * An auto-load countdown that starts the moment an auto-loaded purchase is logged.
    The game doesn't log the load time, so it's a fixed estimate (20 min by default)
    unless tools/csr_overlay.py read the real minutes off the screen and posted them.

Served by sc_stats.py:
  GET  /overlay                the page (?all=1: always show, solid background, for a browser
                               or second monitor; the floating window uses ?bare=1)
  GET  /api/overlay?ch=        the data
  POST /api/overlay/config     {"load_minutes": 20, "load_scu": 1344, "show_s": 60}
  POST /api/overlay/hide       hide the panel now (it comes back on the next terminal use)
  POST /api/overlay/ocr        {"buy_t": ..., "seconds": ..., "text": ...} from the screen reader
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

import sc_market
import sc_trade

CONFIG_FILE = "csr_overlay.json"
DEFAULTS = {"load_minutes": 20, "load_scu": 1344, "show_s": 60}   # 1344 SCU = Drake Ironclad
LIMITS = {"load_minutes": (1, 120), "load_scu": (1, 100000), "show_s": (10, 3600)}

TSMS = re.compile(r"^<(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z>")
AUTO = re.compile(r"autoLoading\[(\d)\]")
CHAIN_GAP_S = 15 * 60    # buys closer together than this are one shipment
FAIL_WINDOW_S = 30       # a "Buying" error this soon after a buy cancels it

STORE_DIR = None         # set by sc_stats (app_dir)
_lock = threading.Lock()
_scan = {}               # path -> incremental scan state
_ocr = {}                # buy_t -> {"seconds", "at", "text"}
_advice = {"key": None, "data": None, "at": 0}
_hidden = {"at": 0.0}     # time of the last "hide now" (key / Stream Deck)


def _epoch(t):
    return datetime.fromisoformat(t).replace(tzinfo=timezone.utc).timestamp()


# --------------------------------------------------------------------------- #
#  Settings
# --------------------------------------------------------------------------- #

def _cfg_path():
    return os.path.join(STORE_DIR or ".", CONFIG_FILE)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(_cfg_path(), encoding="utf-8") as f:
            saved = json.load(f)
        cfg.update({k: saved[k] for k in DEFAULTS if isinstance(saved.get(k), (int, float))})
    except (OSError, ValueError):
        pass
    return cfg


def set_config(body):
    try:
        d = json.loads(body or "{}")
    except ValueError:
        return {"ok": False, "error": "bad JSON"}
    cfg = load_config()
    for k, (lo, hi) in LIMITS.items():
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            cfg[k] = max(lo, min(hi, v))
    tmp = _cfg_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, _cfg_path())
    return {"ok": True, "config": cfg}


def hide():
    """Hide the trade panel now; the next terminal use shows it again."""
    _hidden["at"] = time.time()
    return {"ok": True}


def set_ocr(body):
    """The screen reader found the load time for a purchase."""
    try:
        d = json.loads(body or "{}")
        buy_t, secs = str(d["buy_t"]), float(d["seconds"])
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "error": "buy_t and seconds required"}
    if not 0 < secs <= 4 * 3600:
        return {"ok": False, "error": "seconds out of range"}
    with _lock:
        _ocr[buy_t] = {"seconds": secs, "at": time.time(), "text": str(d.get("text", ""))[:300]}
        for k in sorted(_ocr)[:-20]:
            del _ocr[k]
    return {"ok": True}


# --------------------------------------------------------------------------- #
#  Purchases from the live log (only new lines are read on each call)
# --------------------------------------------------------------------------- #

def _buys(path):
    try:
        st = os.stat(path)
    except OSError:
        return []
    s = _scan.get(path)
    if not s or s["ino"] != st.st_ino or st.st_size < s["off"]:
        s = _scan[path] = {"ino": st.st_ino, "off": 0, "buys": []}
    if st.st_size > s["off"]:
        with open(path, "rb") as fb:
            fb.seek(s["off"])
            chunk = fb.read(st.st_size - s["off"])
        end = chunk.rfind(b"\n") + 1
        s["off"] += end
        for line in chunk[:end].decode("utf-8", "replace").splitlines():
            if "SendCommodityBuyRequest" in line:
                m, t = sc_trade.BUY.search(line), TSMS.match(line)
                if m and t:
                    shop, price, guid, cscu = m.groups()
                    a = AUTO.search(line)
                    s["buys"].append({"t": t.group(1), "e": _epoch(t.group(1)), "guid": guid,
                                      "name": sc_trade.commodity(guid), "scu": float(cscu) / 100,
                                      "paid": float(price), "auto": bool(a and a.group(1) == "1"),
                                      "failed": False})
                    del s["buys"][:-200]
            elif "Commodity Transaction Response Error" in line:
                m, t = sc_trade.FAILED.search(line), TSMS.match(line)
                if m and t and m.group(2) == "Buying":
                    e = _epoch(t.group(1))
                    for b in reversed(s["buys"]):
                        if not b["failed"] and 0 <= e - b["e"] <= FAIL_WINDOW_S:
                            b["failed"] = True
                            break
            elif "<Join PU>" in line:
                s["buys"] = []   # new game session: an old load isn't running any more
    return [b for b in s["buys"] if not b["failed"]]


def _shipment(buys):
    """The newest run of purchases, each within CHAIN_GAP_S of the next."""
    if not buys:
        return []
    run = [buys[-1]]
    for b in reversed(buys[:-1]):
        if run[0]["e"] - b["e"] > CHAIN_GAP_S:
            break
        run.insert(0, b)
    return run


# --------------------------------------------------------------------------- #
#  Payload
# --------------------------------------------------------------------------- #

def _pick(sells, qty=None, boxes=None):
    """Best buyer: same system first, a buyer who takes the whole lot if one does."""
    ok = [x for x in sells if not boxes or not x["boxes"] or min(boxes) <= max(x["boxes"])]
    same = [x for x in ok if x["same"]] or ok
    if qty:
        same = [x for x in same if (x["demand"] or 0) >= qty] or same
    best = same[0] if same else None
    better = next((x for x in ok if best and not x["same"] and x["price"] > best["price"]), None)
    slim = lambda x: x and {k: x[k] for k in ("terminal", "system", "price", "demand", "age_s", "same")}
    return slim(best), slim(better)


def build(live_path, place_namer, cache_dir):
    cfg = load_config()
    now = time.time()
    with _lock:
        buys = _buys(live_path) if live_path else []
        ocr = dict(_ocr)
    ship = _shipment(buys)
    names = tuple(sorted({b["name"] for b in ship}))

    op = sc_market.last_opening(live_path) if live_path else None
    prices_mtime = None
    try:
        prices_mtime = os.stat(os.path.join(cache_dir, "uex_commodities_prices_all.json")).st_mtime
    except OSError:
        pass
    key = (op and op["t"], names, prices_mtime)
    if _advice["key"] != key or now - _advice["at"] > 300:
        _advice.update(key=key, at=now,
                       data=sc_market.advise(live_path, place_namer, cache_dir, names) if live_path else None)
    adv = _advice["data"] or {"opening": None, "items": [], "hold": {}, "error": "No live log."}

    out = {"now": now, "config": cfg, "error": adv.get("error"), "prices_age_s": adv.get("prices_age_s"),
           "terminal": None, "shipment": None, "timer": None,
           "active_e": _epoch(op["active"]) if op and op.get("active") else None,   # last terminal use
           "left_e": _epoch(op["left"]) if op and op.get("left") else None,         # walked off after it
           "hidden_e": _hidden["at"] or None}

    o = adv.get("opening")
    if o:
        items = []
        for it in adv["items"]:
            best, better = _pick(it["sells"], boxes=it["boxes"])
            buy = it["buy"]
            row = {"name": it["name"], "buy": buy, "stock": it["stock"], "illegal": it["illegal"],
                   "best": best, "better": better, "profit": None, "margin": None, "load": None}
            if best and buy:
                row["profit"] = best["price"] - buy
                row["margin"] = (best["price"] - buy) / buy * 100
                scu = cfg["load_scu"] if it["stock"] is None else min(cfg["load_scu"], it["stock"])
                row["load"] = {"scu": scu, "cost": buy * scu, "profit": row["profit"] * scu}
            items.append(row)
        items.sort(key=lambda r: (r["load"] is None, -(r["load"]["profit"] if r["load"] else 0)))   # what a full hold makes
        out["terminal"] = {"t": o["t"], "e": _epoch(o["t"]), "terminal": o["terminal"], "where": o["where"],
                           "system": o["system"], "items": items}

    if ship:
        lines = {}
        for b in ship:
            x = lines.setdefault(b["name"], {"name": b["name"], "scu": 0, "paid": 0})
            x["scu"] += b["scu"]
            x["paid"] += b["paid"]
        cost = revenue = 0
        known = True
        for x in lines.values():
            x["ppu"] = x["paid"] / x["scu"] if x["scu"] else None
            h = adv["hold"].get(x["name"])
            best, better = _pick(h["sells"], qty=x["scu"]) if h else (None, None)
            x["sell"], x["better"] = best, better
            x["revenue"] = best["price"] * x["scu"] if best else None
            x["profit"] = x["revenue"] - x["paid"] if best else None
            cost += x["paid"]
            if best:
                revenue += x["revenue"]
            else:
                known = False
        out["shipment"] = {"first_e": ship[0]["e"], "last_e": ship[-1]["e"], "lines": list(lines.values()),
                           "scu": sum(x["scu"] for x in lines.values()), "cost": cost,
                           "revenue": revenue if known else None,
                           "profit": revenue - cost if known else None,
                           "margin": (revenue - cost) / cost * 100 if known and cost else None}

    auto = [b for b in ship if b["auto"]]
    if auto:
        b = auto[-1]
        o2 = ocr.get(b["t"])
        if o2:
            end, src = o2["at"] + o2["seconds"], "screen"
        else:
            end, src = b["e"] + cfg["load_minutes"] * 60, "estimate"
        out["timer"] = {"buy_t": b["t"], "start": b["e"], "end": end, "source": src,
                        "buys": len(auto)}
    return out


def live_json(channels, place_namer, cache_dir):
    live = next((ch[2] for ch in channels if ch[2]), None)
    return json.dumps(build(live, place_namer, cache_dir), separators=(",", ":"))


# --------------------------------------------------------------------------- #
#  The page
# --------------------------------------------------------------------------- #

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>CSR overlay</title>
<style>/*__FONTS__*/
:root{--c:#7fd8ff;--c2:#c9f1ff;--dim:rgba(127,216,255,.62);--line:rgba(127,216,255,.32);
  --bg:rgba(3,16,28,.62);--neg:#ff9a6b;--glow:0 0 6px rgba(90,200,255,.55)}
html,body{margin:0;height:100%;background:transparent;overflow:hidden;color:var(--c);
  font:15px 'Chakra Petch',system-ui,sans-serif;text-shadow:var(--glow);-webkit-font-smoothing:antialiased}
body.all{background:#02090f}
.mono{font-family:'Share Tech Mono',ui-monospace,monospace}
#panel{position:fixed;left:50%;transform:translateX(-50%);top:22%;width:30%;min-width:520px;max-height:46%;overflow:hidden;background:var(--bg);font-size:13.5px;
  border:1px solid var(--line);border-left:3px solid var(--c);padding:8px 12px 9px;
  clip-path:polygon(0 0,calc(100% - 16px) 0,100% 16px,100% 100%,0 100%)}
.lbl{font:600 11px 'Share Tech Mono',monospace;letter-spacing:.22em;text-transform:uppercase;color:var(--dim)}
h1{margin:1px 0 5px;font-size:16px;font-weight:600;color:var(--c2);letter-spacing:.04em;text-transform:uppercase}
table{width:100%;border-collapse:collapse}
th{font:600 10.5px 'Share Tech Mono',monospace;letter-spacing:.14em;color:var(--dim);text-align:right;
  padding:2px 0 4px 8px;border-bottom:1px solid var(--line);text-transform:uppercase}
th:first-child,td:first-child{text-align:left;padding-left:0}
td{padding:3px 0 3px 8px;text-align:right;border-bottom:1px solid rgba(127,216,255,.12);vertical-align:top;white-space:nowrap}
td:first-child{white-space:normal}
.n{font-family:'Share Tech Mono',monospace;font-size:14px}
.name{color:var(--c2);font-weight:600}
.sub{font-size:11px;color:var(--dim)}
.pos{color:var(--c2)} .neg{color:var(--neg)}
.tag{font:600 10px 'Share Tech Mono',monospace;border:1px solid var(--line);padding:0 4px;margin-left:5px;color:var(--dim)}
.sum{display:flex;gap:18px;margin:6px 0 0;flex-wrap:wrap}
.sum div b{display:block;font:17px 'Share Tech Mono',monospace;color:var(--c2)}
.note{margin-top:5px;font-size:10.5px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#timer{position:fixed;right:16px;bottom:24%;text-align:right}
#timer .t{font:64px/1 'Share Tech Mono',monospace;color:var(--c2);letter-spacing:.04em}
#timer.done .t{font-size:40px;animation:pulse 1.2s ease-in-out infinite}
@keyframes pulse{50%{opacity:.45}}
#timer .src{margin-top:4px}
#cfg{position:fixed;left:16px;bottom:12px;font-size:12px;color:var(--dim)}
#cfg input{width:64px;background:#04121d;color:var(--c2);border:1px solid var(--line);font:13px 'Share Tech Mono',monospace;padding:2px 4px}
</style></head><body>
<div id="panel" hidden></div>
<div id="timer" hidden><div class="lbl" id="tl">Auto-loading</div><div class="t" id="tt"></div><div class="lbl src" id="ts"></div></div>
<div id="cfg" hidden>Load time <input id="cm" type="number" min="1" max="120"> min ·
 Ship holds <input id="cs" type="number" min="1"> SCU · Show for <input id="cw" type="number" min="10"> s after the terminal
 <span id="cok"></span></div>
<script>
const P=new URLSearchParams(location.search), ALL=P.has('all'), SHOW=ALL||P.has('show');
if(ALL){document.body.classList.add('all');document.getElementById('cfg').hidden=false}
let D=null, off=0;
const $=id=>document.getElementById(id);
const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const N=n=>n==null?'—':Math.round(n).toLocaleString('en-US');
const S=n=>n==null?'—':`<span class="${n<0?'neg':'pos'}">${n<0?'−':'+'}${N(Math.abs(n))}</span>`;
const K=n=>n==null?'—':Math.abs(n)>=1e6?(n/1e6).toFixed(2)+'M':Math.abs(n)>=1e4?Math.round(n/1e3)+'k':N(n);
const SK=n=>n==null?'—':`<span class="${n<0?'neg':'pos'}">${n<0?'−':'+'}${K(Math.abs(n))}</span>`;
const pct=n=>n==null?'—':`<span class="${n<0?'neg':'pos'}">${n.toFixed(0)}%</span>`;
const place=x=>x?E(x.terminal)+(x.same?'':`<span class="tag">${E(x.system||'?')}</span>`):'no known buyer';
function poll(){
  fetch('/api/overlay',{cache:'no-store'}).then(r=>r.json()).then(j=>{D=j;off=j.now*1000-Date.now();render()}).catch(()=>{});
}
function render(){
  if(!D) return;
  const now=(Date.now()+off)/1000, c=D.config, sh=D.shipment, tm=D.terminal;
  // Shown for show_s after you last used the terminal (open, buy, sell); hidden at once when the log
  // says you walked off, or when "hide" is pressed. The game logs no "terminal closed".
  const last=Math.max(D.active_e||0, tm?tm.e:0, sh?sh.last_e:0);
  const gone=(D.left_e&&D.left_e>=last)||(D.hidden_e&&D.hidden_e>=last);
  const fresh=e=>SHOW||(!gone&&now-e<c.show_s);
  const showShip = sh && fresh(sh.last_e);
  const showTerm = tm && fresh(Math.max(D.active_e||0, tm.e)) && (P.has('term') || !(sh && sh.last_e > tm.e && showShip));
  const onlyTerm=P.has('term');
  let h='';
  if(showShip && !(onlyTerm&&showTerm)){
    h+=`<div class="lbl">Shipment · ${N(sh.scu)} SCU</div><h1>Where to sell this load</h1><table><thead><tr><th>Cargo</th><th>Sell at</th><th>Sells</th><th>Profit</th></tr></thead><tbody>`+
      sh.lines.map(x=>`<tr><td><span class="name">${E(x.name)}</span><div class="sub">${N(x.scu)} SCU · paid ${N(x.ppu)}/SCU</div></td>`+
        `<td>${place(x.sell)}${x.sell&&x.sell.demand!=null&&x.sell.demand<x.scu?`<div class="sub neg">wants ${N(x.sell.demand)} SCU</div>`:''}`+
        `${x.better?`<div class="sub">or ${place(x.better)} ${N(x.better.price)}</div>`:''}</td>`+
        `<td class="n">${x.sell?N(x.sell.price):'—'}</td><td class="n">${SK(x.profit)}</td></tr>`).join('')+`</tbody></table>`+
      `<div class="sum"><div class="lbl">Cost<b>${K(sh.cost)}</b></div><div class="lbl">Sells for<b>${K(sh.revenue)}</b></div>`+
      `<div class="lbl">Profit<b>${SK(sh.profit)}</b></div><div class="lbl">Margin<b>${pct(sh.margin)}</b></div></div>`;
  } else if(showTerm){
    const good=tm.items.filter(i=>i.profit!=null&&i.profit>0), bad=tm.items.filter(i=>!good.includes(i));
    h+=`<div class="lbl">Commodity terminal · ${E(tm.where||'')}</div><h1>${E(tm.terminal||'Terminal not recognised')}</h1>`+
      `<table><thead><tr><th>Buy here</th><th>Best place to sell</th><th>Profit/SCU</th><th>Full load</th></tr></thead><tbody>`+
      (good.slice(0,8).map(i=>`<tr><td><span class="name">${E(i.name)}</span>${i.illegal?'<span class="tag neg">illegal</span>':''}<div class="sub">${N(i.buy)}/SCU</div></td>`+
        `<td>${place(i.best)} <span class="n">${N(i.best.price)}</span>${i.better?`<div class="sub">or ${place(i.better)} ${N(i.better.price)}</div>`:''}</td>`+
        `<td class="n">${S(i.profit)}<div class="sub">${pct(i.margin)}</div></td>`+
        `<td class="n">${SK(i.load.profit)}<div class="sub">${N(i.load.scu)} SCU · ${K(i.load.cost)}</div></td></tr>`).join('')||
        `<tr><td colspan="4" class="sub">Nothing here sells for a profit in this system.</td></tr>`)+`</tbody></table>`+
      (good.length>8?`<div class="note">+${good.length-8} more with a smaller profit</div>`:'');
  }
  if(h){
    h+=`<div class="note">UEX prices (player reported${D.prices_age_s!=null?`, ${Math.max(1,Math.round(D.prices_age_s/60))} min old`:''}), check the terminal.${D.error?' <span class="neg">'+E(D.error)+'</span>':''}</div>`;
    $('panel').innerHTML=h; $('panel').hidden=false;
  } else $('panel').hidden=true;
  const t=D.timer, tb=$('timer');
  if(t){
    const left=t.end-now;
    if(left>0){ tb.className=''; tb.hidden=false; $('tl').textContent='Auto-loading'+(t.buys>1?` · ${t.buys} orders`:'');
      $('tt').textContent=`${Math.floor(left/60)}:${String(Math.floor(left%60)).padStart(2,'0')}`;
      $('ts').textContent=t.source==='screen'?'time read from screen':`estimate · ${c.load_minutes} min`; }
    else if(left>-90 || SHOW){ tb.className='done'; tb.hidden=false; $('tl').textContent='Auto-load';$('tt').textContent='Cargo loaded';$('ts').textContent=''; }
    else tb.hidden=true;
  } else tb.hidden=true;
  if(ALL && document.activeElement.tagName!=='INPUT'){ $('cm').value=c.load_minutes; $('cs').value=c.load_scu; $('cw').value=c.show_s; }
}
if(ALL) ['cm','cs','cw'].forEach(id=>$(id).onchange=()=>fetch('/api/overlay/config',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({load_minutes:+$('cm').value,load_scu:+$('cs').value,show_s:+$('cw').value})}).then(r=>r.json()).then(j=>{$('cok').textContent=j.ok?'saved':'not saved';poll()}));
poll(); setInterval(poll,2000); setInterval(render,250);
</script></body></html>"""


def page(fonts_css=""):
    return PAGE.replace("/*__FONTS__*/", fonts_css)

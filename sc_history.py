"""Career history chart for the Overview page (fork addition).

A TradingView-style line chart of the whole career: total playtime, plus one line
per ship type (time aboard ships of that type), per day or summed up over time.

Kept out of sc_stats.py so upstream merges stay easy. sc_stats hooks:
  generate():      data["history"] = sc_history.payload(sessions, _history_ship)
  render_html():   CSS / JS appended next to the Starmap and Trade Runs pieces
  secOverview():   histCardHTML() in the page, histMount() after it is drawn
"""
import json
from collections import defaultdict
from datetime import date, datetime, timedelta

# ship matrix "type" -> the line it is drawn on; order = legend and colour order
TYPES = ["Cargo & transport", "Combat", "Industrial", "Exploration", "Support",
         "Ground vehicles", "Other"]


def ship_type(rec):
    """Chart line for a ship-matrix record (None -> Other)."""
    if not rec:
        return "Other"
    t = (rec.get("type") or "").strip().lower()
    if not rec.get("size"):            # the matrix gives ground vehicles no hull size
        return "Ground vehicles"
    if t.startswith("transport"):
        return "Cargo & transport"
    return {"combat": "Combat", "industrial": "Industrial", "exploration": "Exploration",
            "support": "Support"}.get(t, "Other")


def _start(s):
    st = s.get("start")
    if isinstance(st, datetime):
        return st
    try:
        return datetime.fromisoformat(st) if st else None
    except ValueError:
        return None


def payload(sessions, ship_info):
    """{"channel|handle": {...}} for every account. ship_info(aboard key) gives
    (ship name, ship-matrix record) or None for junk keys.

    Per account: days (ISO dates, every day first..last), play (hours per day),
    types {type: hours aboard per day}, ships {name: [type, hours]}."""
    per = defaultdict(lambda: {"play": defaultdict(float),
                               "types": defaultdict(lambda: defaultdict(float)),
                               "ships": {}})
    cache = {}
    for s in sessions:
        dt = _start(s)
        if not dt or not s.get("handle"):
            continue
        acct = per[f"{s.get('channel') or 'LIVE'}|{s['handle']}"]
        d = dt.date().isoformat()
        acct["play"][d] += max(0, s.get("dur") or 0) / 3600
        for key, secs in (s.get("aboard") or {}).items():
            if key not in cache:
                cache[key] = ship_info(key)
            info = cache[key]
            if not info or not secs:
                continue
            name, rec = info
            typ = ship_type(rec)
            acct["types"][typ][d] += secs / 3600
            row = acct["ships"].setdefault(name, [typ, 0.0])
            row[1] += secs / 3600
    out = {}
    for key, a in per.items():
        if not a["play"]:
            continue
        d0, d1 = date.fromisoformat(min(a["play"])), date.fromisoformat(max(a["play"]))
        days = [(d0 + timedelta(n)).isoformat() for n in range((d1 - d0).days + 1)]
        out[key] = {
            "days": days,
            "play": [round(a["play"].get(d, 0), 2) for d in days],
            "types": {t: [round(a["types"][t].get(d, 0), 2) for d in days]
                      for t in TYPES if t in a["types"]},
            "ships": {n: [t, round(h, 1)] for n, (t, h) in
                      sorted(a["ships"].items(), key=lambda kv: -kv[1][1])},
        }
    return out


CSS = r"""
/* ---- career history chart (fork: sc_history.py) ---- */
.hist{--h-total:#dbe7f4;--h-s1:#338ced;--h-s2:#e76624;--h-s3:#00a888;--h-s4:#d28e05;
  --h-s5:#e24d8b;--h-s6:#0aac23;--h-s7:#9887ef;margin-top:18px}
:root[data-theme="light"] .hist{--h-total:#17232f;--h-s1:#257de0;--h-s2:#f47230;--h-s3:#00b894;
  --h-s4:#f2a600;--h-s5:#ee7fac;--h-s6:#008a17;--h-s7:#6a4ce2}
.hist h3{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.hist .hbar{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin:-4px 0 12px}
.hist .hseg{display:inline-flex;border:1px solid var(--glass-line);border-radius:8px;overflow:hidden}
.hist .hseg button{background:none;border:0;color:var(--muted);font:12px var(--font-mono);
  padding:5px 10px;cursor:pointer}
.hist .hseg button+button{border-left:1px solid var(--glass-line)}
.hist .hseg button.on{background:var(--tint-cyan);color:var(--txt)}
.hist .hleg{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.hist .hleg button{display:inline-flex;align-items:center;gap:7px;background:none;cursor:pointer;
  border:1px solid var(--glass-line);border-radius:999px;padding:4px 11px;color:var(--txt);
  font:12px var(--font-mono)}
.hist .hleg button i{width:14px;height:2px;border-radius:2px;display:inline-block}
.hist .hleg button i.tot{height:3px}
.hist .hleg button.off{color:var(--dim);opacity:.55}
.hist .hleg button.off i{background:var(--dim)!important}
.hist .hleg button b{font-weight:400;color:var(--muted)}
.hist .hwrap{position:relative;user-select:none;touch-action:none}
.hist svg{display:block;width:100%;height:340px;cursor:crosshair}
.hist svg .grid{stroke:var(--grid);stroke-width:1}
.hist svg .ax{fill:var(--dim);font:11px var(--font-mono)}
.hist svg .xh{stroke:var(--hover-line);stroke-width:1;stroke-dasharray:3 3}
.hist svg .tag{fill:var(--panel)}
.hist svg .tagt{fill:var(--txt);font:11px var(--font-mono)}
.hist .htip{position:absolute;pointer-events:none;background:var(--panel);border:1px solid var(--glass-line);
  border-radius:10px;padding:8px 11px;font:12px var(--font-mono);color:var(--txt);
  box-shadow:var(--glass-shadow);min-width:180px;display:none;z-index:3}
.hist .htip .d{color:var(--muted);margin-bottom:5px}
.hist .htip div.r{display:flex;align-items:center;gap:8px;justify-content:space-between}
.hist .htip div.r span{display:inline-flex;align-items:center;gap:6px}
.hist .htip div.r i{width:10px;height:2px;display:inline-block}
.hist .hhint{font:11px var(--font-mono);color:var(--dim);margin-top:6px}
.hist table{width:100%;border-collapse:collapse;font:12px var(--font-mono);margin-top:8px}
.hist td,.hist th{padding:5px 8px;border-bottom:1px solid var(--glass-line);text-align:left}
.hist th{color:var(--muted);font-weight:400}
.hist td.n,.hist th.n{text-align:right}
"""

JS = r"""
/* ---- career history chart (fork: sc_history.py) ---- */
const HIST_TYPES = ["Cargo & transport","Combat","Industrial","Exploration","Support","Ground vehicles","Other"];
const HIST_ST = {mode:'cum', range:'all', off:{}, v0:null, v1:null};
function histData(){
  const h = DATA.history || {};
  return h[currentChannel+'|'+currentAccount] || null;
}
function histCardHTML(){
  const d = histData();
  if(!d || !d.days.length) return '';
  const seg = (k, opts) => `<div class="hseg" data-k="${k}">`+
    opts.map(([v,l])=>`<button data-v="${v}" class="${HIST_ST[k]===v?'on':''}">${l}</button>`).join('')+`</div>`;
  return `<section class="card hist"><h3><span>Career history <span class="u">— every session in your logs, ${d.days[0]} → ${d.days[d.days.length-1]}</span></span></h3>`+
    `<div class="hbar">${seg('mode',[['cum','Running total'],['day','Per day']])}`+
    `${seg('range',[['1w','1W'],['1m','1M'],['3m','3M'],['all','All']])}</div>`+
    `<div class="hleg" id="histLeg"></div>`+
    `<div class="hwrap"><svg id="histSvg" role="img" aria-label="Career playtime and time aboard by ship type"></svg><div class="htip" id="histTip"></div></div>`+
    `<div class="hhint">Scroll to zoom · drag to pan · double-click to reset · click a legend chip to hide a line</div>`+
    `<details class="fold"><summary>Table view — hours by ship type and ship</summary><div id="histTable"></div></details>`+
    `</section>`;
}
function histSeries(d){
  // [{key,label,color,vals}] — Total first (neutral ink), then types in fixed slot order
  const out=[{key:'total', label:'Total playtime', color:'var(--h-total)', vals:d.play, tot:true}];
  HIST_TYPES.forEach((t,i)=>{ if(d.types[t]) out.push({key:t, label:t, color:`var(--h-s${i+1})`, vals:d.types[t]}); });
  return out.map(s=>{
    let run=0; const cum=s.vals.map(v=>run+=v);
    return {...s, cum, sum:run};
  });
}
function histMount(){
  const svg=$('#histSvg'); if(!svg) return;
  const d=histData(), ser=histSeries(d), n=d.days.length;
  const leg=$('#histLeg'), tip=$('#histTip');
  const fh = h => h>=100 ? Math.round(h)+'h' : h>=10 ? h.toFixed(1)+'h' : h>=1 ? h.toFixed(1)+'h' : Math.round(h*60)+'m';
  leg.innerHTML = ser.map(s=>`<button data-k="${esc(s.key)}" class="${HIST_ST.off[s.key]?'off':''}" aria-pressed="${!HIST_ST.off[s.key]}">`+
    `<i class="${s.tot?'tot':''}" style="background:${s.color}"></i>${esc(s.label)} <b>${fh(s.sum)}</b></button>`).join('');
  leg.querySelectorAll('button').forEach(b=>b.onclick=()=>{ HIST_ST.off[b.dataset.k]=!HIST_ST.off[b.dataset.k]; histMount(); });
  document.querySelectorAll('.hist .hseg').forEach(g=>g.querySelectorAll('button').forEach(b=>b.onclick=()=>{
    HIST_ST[g.dataset.k]=b.dataset.v;
    if(g.dataset.k==='range'){ HIST_ST.v0=null; HIST_ST.v1=null; }
    g.querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b)); draw();
  }));
  // table view
  const rows=[]; ser.filter(s=>!s.tot).forEach(s=>{
    rows.push(`<tr><th>${esc(s.label)}</th><th class="n">${fh(s.sum)}</th></tr>`);
    Object.entries(d.ships).filter(([,v])=>v[0]===s.key).forEach(([nm,v])=>rows.push(`<tr><td>&nbsp;&nbsp;${esc(nm)}</td><td class="n">${fh(v[1])}</td></tr>`));
  });
  $('#histTable').innerHTML=`<table><tr><th>Total playtime</th><th class="n">${fh(ser[0].sum)}</th></tr>${rows.join('')}</table>`;

  const rangeDays={'1w':7,'1m':30,'3m':91};
  function view(){
    if(HIST_ST.v0!==null) return [HIST_ST.v0, HIST_ST.v1];
    const r=rangeDays[HIST_ST.range]; return [r?Math.max(0,n-r):0, n-1];
  }
  const NS='http://www.w3.org/2000/svg';
  let geo=null;
  function draw(){
    const W=svg.clientWidth||900, H=340, L=8, R=64, T=14, B=26;
    svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
    let [a,b]=view(); if(b-a<2){ b=Math.min(n-1,a+2); a=Math.max(0,b-2); }
    const on=ser.filter(s=>!HIST_ST.off[s.key]);
    const val=(s,i)=> HIST_ST.mode==='cum' ? s.cum[i] : s.vals[i];
    let ymax=0; on.forEach(s=>{ for(let i=a;i<=b;i++) ymax=Math.max(ymax,val(s,i)); });
    // nice y ticks
    const step0=(ymax||1)/5, p=Math.pow(10,Math.floor(Math.log10(step0))), m=step0/p;
    const step=(m<=1?1:m<=2?2:m<=5?5:10)*p, ytop=Math.ceil((ymax||1)/step)*step;
    const X=i=>L+(W-L-R)*(b===a?0:(i-a)/(b-a)), Y=v=>T+(H-T-B)*(1-v/ytop);
    geo={W,H,L,R,T,B,a,b,X,Y,on,val};
    // last-value tags on the right axis (TradingView style), spread so none overlap
    const tags=on.map(s=>({s, y:Y(val(s,b)), v:val(s,b)})).filter(t=>t.v>0||t.s.tot).sort((p,q)=>p.y-q.y);
    for(let i=1;i<tags.length;i++) if(tags[i].y-tags[i-1].y<16) tags[i].y=tags[i-1].y+16;
    const ybot=H-B+4;
    for(let i=tags.length-1;i>=0;i--){
      const lim = i===tags.length-1 ? ybot : tags[i+1].y-16;
      if(tags[i].y>lim) tags[i].y=lim;
    }
    const fax = v => (step<1 ? v.toFixed(1) : Math.round(v))+'h';
    let g='';
    for(let v=0; v<=ytop+1e-9; v+=step){
      g+=`<line class="grid" x1="${L}" x2="${W-R}" y1="${Y(v)}" y2="${Y(v)}"/>`;
      if(!tags.some(t=>Math.abs(t.y-Y(v))<13)) g+=`<text class="ax" x="${W-R+8}" y="${Y(v)+4}">${fax(v)}</text>`;
    }
    // x ticks: about one per 110px, on day boundaries
    const span=b-a, every=Math.max(1,Math.ceil(span/Math.max(1,(W-L-R)/110)));
    for(let i=a;i<=b;i+=every){
      const dd=d.days[i].slice(5).replace('-','/');
      g+=`<text class="ax" x="${X(i)}" y="${H-8}" text-anchor="middle">${dd}</text>`;
    }
    // lines: types first, total on top
    [...on].reverse().forEach(s=>{
      let pth=''; for(let i=a;i<=b;i++) pth+=(i===a?'M':'L')+X(i).toFixed(1)+','+Y(val(s,i)).toFixed(1);
      g+=`<path d="${pth}" fill="none" stroke="${s.color}" stroke-width="${s.tot?2.5:2}" stroke-linejoin="round" stroke-linecap="round"/>`;
    });
    tags.forEach(t=>{
      g+=`<rect class="tag" x="${W-R+2}" y="${t.y-8}" width="${R-4}" height="16" rx="3" stroke="${t.s.color}" stroke-width="1.5"/>`+
         `<text class="tagt" x="${W-R+8}" y="${t.y+4}">${fh(t.v)}</text>`;
    });
    g+=`<g id="histX"></g>`;
    svg.innerHTML=g;
  }
  function idxAt(px){
    const {L,R,W,a,b}=geo; const f=(px-L)/(W-L-R);
    return Math.max(a,Math.min(b,Math.round(a+f*(b-a))));
  }
  function pt(e){ const r=svg.getBoundingClientRect(); return [(e.clientX-r.left)*geo.W/r.width, (e.clientY-r.top)*geo.H/r.height, r]; }
  let drag=null;
  svg.onpointerdown=e=>{ const [x]=pt(e); const [a,b]=view(); drag={x,a,b}; svg.setPointerCapture(e.pointerId); };
  svg.onpointerup=()=>{ drag=null; };
  svg.onpointermove=e=>{
    const [x,y,r]=pt(e);
    if(drag){
      const per=(drag.b-drag.a)/(geo.W-geo.L-geo.R), sh=Math.round((drag.x-x)*per);
      let a=drag.a+sh, b=drag.b+sh; if(a<0){b-=a;a=0;} if(b>n-1){a-=b-(n-1);b=n-1;}
      HIST_ST.v0=Math.max(0,a); HIST_ST.v1=b; draw(); return;
    }
    const i=idxAt(x), xi=geo.X(i), {on,val}=geo;
    const cross=$('#histX'); if(!cross) return;
    let c=`<line class="xh" x1="${xi}" x2="${xi}" y1="${geo.T}" y2="${geo.H-geo.B}"/>`+
          `<line class="xh" x1="${geo.L}" x2="${geo.W-geo.R}" y1="${y}" y2="${y}"/>`;
    on.forEach(s=>{ c+=`<circle cx="${xi}" cy="${geo.Y(val(s,i))}" r="4" fill="${s.color}" stroke="var(--panel)" stroke-width="2"/>`; });
    cross.innerHTML=c;
    const dt=new Date(d.days[i]+'T12:00:00');
    tip.innerHTML=`<div class="d">${dt.toLocaleDateString(undefined,{weekday:'short',year:'numeric',month:'short',day:'numeric'})} · ${HIST_ST.mode==='cum'?'running total':'that day'}</div>`+
      on.map(s=>`<div class="r"><span><i style="background:${s.color}"></i>${esc(s.label)}</span><span>${fh(val(s,i))}</span></div>`).join('');
    tip.style.display='block';
    const px=xi*r.width/geo.W, left = px>r.width*0.6 ? px-tip.offsetWidth-14 : px+14;
    tip.style.left=left+'px'; tip.style.top='10px';
  };
  svg.onpointerleave=()=>{ tip.style.display='none'; const c=$('#histX'); if(c) c.innerHTML=''; };
  svg.onwheel=e=>{
    e.preventDefault();
    const [x]=pt(e), [a,b]=view(), i=idxAt(x), span=b-a;
    const ns=Math.max(3,Math.min(n-1,Math.round(span*(e.deltaY>0?1.2:1/1.2))));
    const f=span?(i-a)/span:0.5;
    let na=Math.round(i-f*ns), nb=na+ns; if(na<0){nb-=na;na=0;} if(nb>n-1){na-=nb-(n-1);nb=n-1;}
    HIST_ST.v0=Math.max(0,na); HIST_ST.v1=nb; draw();
  };
  svg.ondblclick=()=>{ HIST_ST.v0=null; HIST_ST.v1=null; HIST_ST.range='all';
    document.querySelectorAll('.hist .hseg[data-k="range"] button').forEach(x=>x.classList.toggle('on',x.dataset.v==='all')); draw(); };
  draw();
  if(!svg._ro){ svg._ro=new ResizeObserver(()=>{ if(document.body.contains(svg)) draw(); }); svg._ro.observe(svg); }
}
"""

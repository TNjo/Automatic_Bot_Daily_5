"""
NEXUS TRADER v2 — Local Auto-Pilot + Live Dashboard
Run: python app.py  |  Open: http://localhost:3000
"""

import json,time,hmac,hashlib,urllib.parse,http.client,ssl,os,sys,threading,math
from datetime import datetime,timezone
from http.server import HTTPServer,BaseHTTPRequestHandler

DIR=os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE=os.path.join(DIR,"config.json")
DATA_DIR=os.path.join(DIR,"data")
TRADE_LOG=os.path.join(DATA_DIR,"trades.json")
STATE_FILE=os.path.join(DATA_DIR,"state.json")
DAILY_LOG=os.path.join(DATA_DIR,"daily_pnl.json")
SUMMARY_FILE=os.path.join(DATA_DIR,"summary.json")
PRICE_FILE=os.path.join(DATA_DIR,"prices.json")
os.makedirs(DATA_DIR,exist_ok=True)

DEFAULT_CONFIG={"_instructions":"1. https://testnet.binance.vision 2. Login GitHub 3. Generate Key 4. Paste below","api_key":"YOUR_TESTNET_API_KEY","api_secret":"YOUR_TESTNET_API_SECRET","symbol":"BTCUSDT","testnet":True,"port":3000,"daily_target":5.0,"daily_loss_limit":-3.0,"trade_amount_usdt":15,"grid_levels":4,"grid_spacing_pct":0.15,"max_open_orders":8,"cycle_seconds":30,"max_balance_pct":30,"max_drawdown_pct":2.0}
lock=threading.Lock()
prices_mem=[]
exchange_filters={"step_size":0.00001,"tick_size":0.01,"min_qty":0.00001,"min_notional":10.0,"qty_decimals":5,"price_decimals":2}

def load_config():
    if not os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE,"w") as f: json.dump(DEFAULT_CONFIG,f,indent=2)
        print("\n  ⚙  config.json created! Add your API keys, then run again.\n  ➜ https://testnet.binance.vision/\n"); sys.exit(0)
    with open(CONFIG_FILE) as f: cfg=json.load(f)
    if cfg.get("api_key","").startswith("YOUR_"):
        print("\n  ⚠ Set API keys in config.json\n  ➜ https://testnet.binance.vision/\n"); sys.exit(1)
    return cfg

def api_req(method,path,params=None,signed=False,cfg=None):
    if params is None: params={}
    host="testnet.binance.vision" if cfg.get("testnet",True) else "api.binance.com"
    headers={"X-MBX-APIKEY":cfg["api_key"]}
    if signed:
        params["timestamp"]=str(int(time.time()*1000)); params["recvWindow"]="10000"
        q=urllib.parse.urlencode(params)
        q+=f"&signature={hmac.new(cfg['api_secret'].encode(),q.encode(),hashlib.sha256).hexdigest()}"
    else: q=urllib.parse.urlencode(params) if params else ""
    url=f"{path}?{q}" if q else path
    conn=http.client.HTTPSConnection(host,context=ssl.create_default_context(),timeout=15)
    try:
        conn.request(method,url,headers=headers); r=conn.getresponse(); b=r.read().decode()
        if r.status>=400:
            print(f"  ✗ API {method} {host}{path} → HTTP {r.status}: {b[:300]}")
            return None
        return json.loads(b) if b else None
    except Exception as e:
        print(f"  ✗ API {method} {host}{path} → {type(e).__name__}: {e}")
        return None
    finally: conn.close()

def lj(p,d=None):
    try:
        if os.path.exists(p):
            with open(p) as f: return json.load(f)
    except: pass
    return d if d is not None else {}

def sj(p,d):
    with open(p,"w") as f: json.dump(d,f)

def get_state():
    return lj(STATE_FILE,{"total_trades":0,"filled_trades":0,"total_pnl":0.0,"today_pnl":0.0,"today_date":datetime.now(timezone.utc).strftime("%Y-%m-%d"),"today_trades":0,"start_balance":0,"peak_balance":0,"max_drawdown":0,"started_at":datetime.now(timezone.utc).isoformat(),"daily_target_hit":False,"consecutive_losses":0,"best_day":0,"worst_day":0,"total_days":0,"profitable_days":0,"previous_fills":[],"bot_status":"starting"})

def log_trade(t):
    with lock: trades=lj(TRADE_LOG,[]); trades.append(t); sj(TRADE_LOG,trades[-1000:])

def log_daily(dt,pnl,tc):
    with lock:
        days=lj(DAILY_LOG,[])
        for d in days:
            if d["date"]==dt: d["pnl"]=round(pnl,2); d["trades"]=tc; sj(DAILY_LOG,days); return
        days.append({"date":dt,"pnl":round(pnl,2),"trades":tc}); sj(DAILY_LOG,days)

def get_price(c): d=api_req("GET","/api/v3/ticker/price",{"symbol":c["symbol"]},cfg=c); return float(d["price"]) if d else None

def get_balance(c):
    d=api_req("GET","/api/v3/account",{},True,c)
    if d:
        b={}
        for x in d.get("balances",[]):
            fr,lk=float(x["free"]),float(x["locked"])
            if fr>0 or lk>0: b[x["asset"]]={"free":fr,"locked":lk,"total":fr+lk}
        return b
    return None

def get_open(c): return api_req("GET","/api/v3/openOrders",{"symbol":c["symbol"]},True,c) or []
def get_fills(c,n=20): return api_req("GET","/api/v3/myTrades",{"symbol":c["symbol"],"limit":n},True,c) or []

def fetch_exchange_filters(cfg):
    """Fetch LOT_SIZE, PRICE_FILTER, MIN_NOTIONAL from exchange info."""
    global exchange_filters
    data=api_req("GET","/api/v3/exchangeInfo",{"symbol":cfg["symbol"]},cfg=cfg)
    if not data: print("  ⚠ Could not fetch exchange filters, using defaults"); return
    for sym in data.get("symbols",[]):
        if sym["symbol"]==cfg["symbol"]:
            for f in sym.get("filters",[]):
                if f["filterType"]=="LOT_SIZE":
                    exchange_filters["step_size"]=float(f["stepSize"])
                    exchange_filters["min_qty"]=float(f["minQty"])
                    # Calculate decimal places from stepSize
                    ss=f["stepSize"]
                    if "." in ss:
                        ss=ss.rstrip("0")
                        exchange_filters["qty_decimals"]=len(ss.split(".")[1]) if "." in ss else 0
                    else:
                        exchange_filters["qty_decimals"]=0
                elif f["filterType"]=="PRICE_FILTER":
                    exchange_filters["tick_size"]=float(f["tickSize"])
                    ts=f["tickSize"]
                    if "." in ts:
                        ts=ts.rstrip("0")
                        exchange_filters["price_decimals"]=len(ts.split(".")[1]) if "." in ts else 0
                    else:
                        exchange_filters["price_decimals"]=0
                elif f["filterType"]=="MIN_NOTIONAL":
                    exchange_filters["min_notional"]=float(f.get("minNotional",10))
            break
    print(f"  ✓ Filters: stepSize={exchange_filters['step_size']} ({exchange_filters['qty_decimals']}dp) tickSize={exchange_filters['tick_size']} ({exchange_filters['price_decimals']}dp) minQty={exchange_filters['min_qty']} minNotional={exchange_filters['min_notional']}")

def floor_to_step(value, step):
    """Floor a value to the nearest step increment."""
    if step <= 0: return value
    return math.floor(value / step) * step

def fmt_qty(qty):
    """Format quantity respecting LOT_SIZE stepSize — floor to step, correct decimals."""
    stepped = floor_to_step(qty, exchange_filters["step_size"])
    return f"{stepped:.{exchange_filters['qty_decimals']}f}"

def fmt_price(px):
    """Format price respecting PRICE_FILTER tickSize."""
    stepped = floor_to_step(px, exchange_filters["tick_size"])
    return f"{stepped:.{exchange_filters['price_decimals']}f}"

def validate_order(qty, px):
    """Check if order passes LOT_SIZE and MIN_NOTIONAL filters."""
    stepped_qty = floor_to_step(qty, exchange_filters["step_size"])
    if stepped_qty < exchange_filters["min_qty"]:
        return False, f"qty {stepped_qty} < minQty {exchange_filters['min_qty']}"
    notional = stepped_qty * px
    if notional < exchange_filters["min_notional"]:
        return False, f"notional ${notional:.2f} < min ${exchange_filters['min_notional']}"
    return True, "OK"

def place(c,side,qty,px):
    ok,reason=validate_order(qty,px)
    if not ok: print(f"  ⚠ Order rejected: {reason}"); return None
    return api_req("POST","/api/v3/order",{"symbol":c["symbol"],"side":side,"type":"LIMIT","timeInForce":"GTC","quantity":fmt_qty(qty),"price":fmt_price(px)},True,c)

def cancel(c,oid): return api_req("DELETE","/api/v3/order",{"symbol":c["symbol"],"orderId":oid},True,c)
def cancel_all(c):
    ords=get_open(c)
    for o in ords: cancel(c,o["orderId"])
    return len(ords)

def check_risk(cfg,st,tv):
    td=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if st["today_date"]!=td:
        if st["today_pnl"]!=0:
            log_daily(st["today_date"],st["today_pnl"],st["today_trades"]); st["total_days"]+=1
            if st["today_pnl"]>0: st["profitable_days"]+=1
            st["best_day"]=max(st["best_day"],st["today_pnl"]); st["worst_day"]=min(st["worst_day"],st["today_pnl"])
        st["today_date"]=td; st["today_pnl"]=0.0; st["today_trades"]=0; st["daily_target_hit"]=False
        print(f"\n  🌅 New day: {td}")
    if st["today_pnl"]>=cfg["daily_target"]: st["daily_target_hit"]=True; return False,"🎯 Target hit! +$"+f"{st['today_pnl']:.2f}"
    if st["today_pnl"]<=cfg["daily_loss_limit"]: return False,"🛑 Loss limit"
    if st["start_balance"]>0:
        dd=(st["peak_balance"]-tv)/st["peak_balance"]*100; st["max_drawdown"]=max(st["max_drawdown"],dd)
        if dd>cfg.get("max_drawdown_pct",2): return False,f"🛑 DD {dd:.1f}%"
    if st["consecutive_losses"]>=5: st["consecutive_losses"]=0; return False,"⏸ Cooldown"
    return True,"OK"

def run_cycle(cfg,st):
    global prices_mem
    now=datetime.now(timezone.utc); px=get_price(cfg)
    if not px: st["bot_status"]="⚠ price error"; return
    prices_mem.append({"t":now.isoformat(),"p":px}); prices_mem=prices_mem[-200:]
    sj(PRICE_FILE,prices_mem)

    bal=get_balance(cfg)
    if not bal: st["bot_status"]="⚠ balance error"; return
    usdt=bal.get("USDT",{}).get("free",0); btc=bal.get("BTC",{}).get("free",0); tot=usdt+(btc*px)
    if st["start_balance"]==0: st["start_balance"]=tot; st["peak_balance"]=tot
    st["peak_balance"]=max(st["peak_balance"],tot); st["total_pnl"]=tot-st["start_balance"]

    fills=get_fills(cfg,20); known=set(st.get("previous_fills",[])); nf=[f for f in fills if f.get("id") not in known]
    for f in nf:
        side="BUY" if f.get("isBuyer") else "SELL"; fp=float(f.get("price",0)); fq=float(f.get("qty",0)); cm=float(f.get("commission",0))
        pnl=fq*px*(cfg["grid_spacing_pct"]/100)*0.5-cm if side=="SELL" else -cm
        st["today_pnl"]+=pnl; st["filled_trades"]+=1; st["today_trades"]+=1
        if pnl>=0: st["consecutive_losses"]=0
        else: st["consecutive_losses"]+=1
        ic="🟢" if pnl>=0 else "🔴"; print(f"  {ic} {side} {fq:.6f} @ ${fp:,.2f} | ${pnl:+.4f}")
        log_trade({"time":now.isoformat(),"side":side,"price":fp,"quantity":fq,"pnl":round(pnl,4),"status":"FILLED"})
    st["previous_fills"]=[f.get("id") for f in fills]

    prog=min(st["today_pnl"]/cfg["daily_target"]*100,100) if cfg["daily_target"]>0 else 0
    br="█"*int(max(prog,0)/5)+"░"*(20-int(max(prog,0)/5))
    print(f"  ⚡ ${px:,.2f} │ Today: ${st['today_pnl']:+.2f} [{br}] {prog:.0f}% │ Trades: {st['today_trades']}")

    ok,reason=check_risk(cfg,st,tot)
    if not ok: st["bot_status"]=reason; print(f"  {reason}"); save_all(cfg,st,px,tot,usdt,btc); return
    st["bot_status"]="🟢 trading"

    oo=get_open(cfg); mu=tot*(cfg.get("max_balance_pct",30)/100); tu=min(cfg["trade_amount_usdt"],mu/cfg["grid_levels"])
    # Ensure trade amount meets MIN_NOTIONAL
    if tu < exchange_filters["min_notional"]: tu=exchange_filters["min_notional"]*1.05
    tq=floor_to_step(tu/px, exchange_filters["step_size"]); sp=px*(cfg["grid_spacing_pct"]/100)
    for o in oo:
        if abs(float(o["price"])-px)/px*100>cfg["grid_spacing_pct"]*cfg["grid_levels"]*2: cancel(cfg,o["orderId"])
    oo=get_open(cfg); slots=cfg["max_open_orders"]-len(oo); pl=0
    for i in range(1,cfg["grid_levels"]+1):
        if pl>=slots: break
        bp=floor_to_step(px-sp*i, exchange_filters["tick_size"])
        if usdt>=tu:
            r=place(cfg,"BUY",tq,bp)
            if r: pl+=1; st["total_trades"]+=1; log_trade({"time":now.isoformat(),"side":"BUY","price":bp,"quantity":tq,"status":"PLACED"})
        if pl>=slots: break
        sp2=floor_to_step(px+sp*i, exchange_filters["tick_size"])
        if btc>=tq:
            r=place(cfg,"SELL",tq,sp2)
            if r: pl+=1; st["total_trades"]+=1; log_trade({"time":now.isoformat(),"side":"SELL","price":sp2,"quantity":tq,"status":"PLACED"})
    save_all(cfg,st,px,tot,usdt,btc)

def save_all(cfg,st,px,tot,usdt,btc):
    with lock: sj(STATE_FILE,st)
    sj(SUMMARY_FILE,{"last_update":datetime.now(timezone.utc).isoformat(),"symbol":cfg["symbol"],"price":px,"balance_usdt":usdt,"balance_btc":btc,"total_value":tot,"start_balance":st["start_balance"],"total_pnl":st["total_pnl"],"today_pnl":st["today_pnl"],"daily_target":cfg["daily_target"],"today_progress_pct":min(st["today_pnl"]/cfg["daily_target"]*100,100) if cfg["daily_target"]>0 else 0,"today_trades":st["today_trades"],"total_trades":st["total_trades"],"filled_trades":st["filled_trades"],"max_drawdown":st["max_drawdown"],"daily_target_hit":st["daily_target_hit"],"profitable_days":st["profitable_days"],"total_days":st["total_days"],"best_day":st["best_day"],"worst_day":st["worst_day"],"uptime_since":st["started_at"],"bot_status":st["bot_status"],"testnet":cfg.get("testnet",True),"grid_levels":cfg["grid_levels"],"grid_spacing_pct":cfg["grid_spacing_pct"],"trade_amount_usdt":cfg["trade_amount_usdt"],"cycle_seconds":cfg.get("cycle_seconds",30),"max_balance_pct":cfg.get("max_balance_pct",30),"max_drawdown_pct":cfg.get("max_drawdown_pct",2),"daily_loss_limit":cfg["daily_loss_limit"]})

def bot_loop(cfg):
    global prices_mem
    prices_mem=lj(PRICE_FILE,[])
    st=get_state(); cy=0
    while True:
        cy+=1; print(f"\n  ═══ #{cy} │ {datetime.now().strftime('%H:%M:%S')} ═══")
        try: run_cycle(cfg,st)
        except Exception as e: print(f"  ✗ {e}"); st["bot_status"]=f"⚠ {str(e)[:40]}"
        time.sleep(300 if st.get("daily_target_hit") else cfg.get("cycle_seconds",30))

# ═══ DASHBOARD ═══════════════════════════════════════════════════════════════

DASH=r"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Nexus Trader</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;500;600&family=Sora:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
<style>
*{margin:0;padding:0;box-sizing:border-box}body{background:#06080d;color:#c8d0e0;font-family:'JetBrains Mono',monospace;min-height:100vh}
body::before{content:'';position:fixed;inset:0;background:radial-gradient(ellipse at 20% 0%,rgba(0,255,136,.04) 0%,transparent 60%),radial-gradient(ellipse at 80% 100%,rgba(0,140,255,.03) 0%,transparent 60%);pointer-events:none}
.w{max-width:680px;margin:0 auto;padding:20px 16px;position:relative;z-index:1}
::-webkit-scrollbar{width:3px}::-webkit-scrollbar-thumb{background:rgba(255,255,255,.08);border-radius:2px}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}@keyframes su{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}@keyframes glow{0%,100%{box-shadow:0 0 20px rgba(0,255,136,.12)}50%{box-shadow:0 0 35px rgba(0,255,136,.22)}}
.cd{background:rgba(255,255,255,.025);border:1px solid rgba(255,255,255,.05);border-radius:14px;padding:18px;margin-bottom:12px;animation:su .4s ease}
.lb{font-size:9px;color:rgba(255,255,255,.3);letter-spacing:2px;text-transform:uppercase;margin-bottom:10px}
</style></head><body><div class="w">

<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:20px">
<div style="display:flex;align-items:center;gap:12px">
<div style="width:36px;height:36px;border-radius:10px;background:linear-gradient(135deg,#00ff88,#00aa55);display:flex;align-items:center;justify-content:center;font-size:15px;animation:glow 3s infinite">⚡</div>
<div><div style="font-family:Sora,sans-serif;font-weight:800;font-size:17px;color:#fff;letter-spacing:-.5px">NEXUS TRADER</div>
<div style="font-size:8px;color:rgba(255,255,255,.25);letter-spacing:2.5px">AUTO-PILOT · $5/DAY</div></div></div>
<div id="bg" style="display:flex;align-items:center;gap:6px;font-size:10px;padding:4px 12px;border-radius:20px;background:rgba(255,170,0,.08);border:1px solid rgba(255,170,0,.2)">
<div id="dt" style="width:6px;height:6px;border-radius:50%;background:#ffaa00;animation:pulse 2s infinite"></div>
<span id="st" style="color:#ffaa00">CONNECTING...</span></div></div>

<div id="tn" style="display:none;background:rgba(255,170,0,.06);border:1px solid rgba(255,170,0,.15);border-radius:8px;padding:7px;text-align:center;font-size:10px;color:#ffaa00;margin-bottom:12px">⚠ TESTNET — Paper Trading</div>

<div class="cd"><div class="lb">Today's Profit</div>
<div id="tp" style="font-family:Sora;font-size:48px;font-weight:800;line-height:1;color:#00ff88">$0.00</div>
<div id="ts" style="font-size:12px;color:rgba(255,255,255,.35);margin-top:6px">target: $5.00</div>
<div style="margin-top:14px"><div style="width:100%;height:8px;border-radius:4px;background:rgba(255,255,255,.05);overflow:hidden">
<div id="br" style="height:100%;border-radius:4px;width:0%;background:linear-gradient(90deg,#00ff88,#00cc66);transition:width .8s"></div></div>
<div style="display:flex;justify-content:space-between;margin-top:6px;font-size:10px;color:rgba(255,255,255,.3)"><span id="pp">0%</span><span id="pt">$5.00</span></div></div></div>

<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px">
<div class="cd" style="margin:0"><div class="lb">Balance</div><div id="bl" style="font-family:Sora;font-size:20px;font-weight:700;color:#fff">—</div></div>
<div class="cd" style="margin:0"><div class="lb">Overall P&L</div><div id="op" style="font-family:Sora;font-size:20px;font-weight:700">—</div></div>
<div class="cd" style="margin:0"><div class="lb">Today Trades</div><div id="tt" style="font-family:Sora;font-size:20px;font-weight:700;color:#fff">0</div></div>
<div class="cd" style="margin:0"><div class="lb">Win Days</div><div id="wd" style="font-family:Sora;font-size:20px;font-weight:700;color:#fff">—</div></div>
<div class="cd" style="margin:0"><div class="lb">Best Day</div><div id="bd" style="font-family:Sora;font-size:20px;font-weight:700;color:#00ff88">—</div></div>
<div class="cd" style="margin:0"><div class="lb">Max Drawdown</div><div id="dd" style="font-family:Sora;font-size:20px;font-weight:700;color:#ff4466">—</div></div>
</div>

<div class="cd"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
<div class="lb" id="sy" style="margin:0">BTC / USDT</div>
<div style="display:flex;align-items:baseline;gap:8px"><div id="px" style="font-family:Sora;font-size:24px;font-weight:700;color:#fff">—</div>
<div id="lu" style="font-size:10px;color:rgba(255,255,255,.25)">—</div></div></div>
<canvas id="ch" style="width:100%;height:180px;display:block;border-radius:8px"></canvas></div>

<div class="cd"><div class="lb">Active Grid Orders</div><div id="gv" style="font-size:11px"><div style="color:rgba(255,255,255,.15);text-align:center;padding:16px">Waiting for data...</div></div></div>

<div class="cd"><div class="lb">Strategy Config</div><div id="sg" style="display:grid;grid-template-columns:1fr 1fr;gap:6px 20px;font-size:11px"></div></div>

<div class="cd"><div class="lb">Daily P&L History</div><div id="db" style="display:flex;align-items:flex-end;gap:4px;height:65px"></div>
<div id="dl" style="display:flex;justify-content:space-between;margin-top:5px;font-size:9px;color:rgba(255,255,255,.15)"></div></div>

<div class="cd"><div class="lb">Recent Filled Trades</div><div id="tl" style="max-height:300px;overflow:auto">
<div style="font-size:11px;color:rgba(255,255,255,.15);text-align:center;padding:20px">Waiting for trades...</div></div></div>

<div style="text-align:center;font-size:9px;color:rgba(255,255,255,.1);margin-top:20px;padding-bottom:20px;letter-spacing:1px">Auto-refreshes every 5s · <span id="lr">—</span></div>
</div>

<script>
function drawChart(P){
 var c=document.getElementById('ch');if(!c||!P||P.length<2)return;
 var x=c.getContext('2d'),r=window.devicePixelRatio||1,rc=c.getBoundingClientRect();
 c.width=rc.width*r;c.height=rc.height*r;x.scale(r,r);
 var w=rc.width,h=rc.height;x.clearRect(0,0,w,h);
 var d=P.map(function(p){return p.p}),mn=Math.min.apply(null,d)*.9999,mx=Math.max.apply(null,d)*1.0001,rn=mx-mn||1;

 x.strokeStyle='rgba(255,255,255,0.03)';x.lineWidth=.5;
 for(var i=0;i<5;i++){var y=i/4*h;x.beginPath();x.moveTo(0,y);x.lineTo(w,y);x.stroke()}

 var g=x.createLinearGradient(0,0,0,h);g.addColorStop(0,'rgba(0,255,136,0.1)');g.addColorStop(1,'rgba(0,255,136,0)');
 x.beginPath();x.moveTo(0,h);
 d.forEach(function(v,i){x.lineTo(i/(d.length-1)*w,h-(v-mn)/rn*h)});
 x.lineTo(w,h);x.closePath();x.fillStyle=g;x.fill();

 x.beginPath();d.forEach(function(v,i){var px=i/(d.length-1)*w,py=h-(v-mn)/rn*h;i===0?x.moveTo(px,py):x.lineTo(px,py)});
 x.strokeStyle='#00ff88';x.lineWidth=2;x.stroke();

 var ly=h-(d[d.length-1]-mn)/rn*h;
 x.beginPath();x.arc(w-1,ly,4,0,Math.PI*2);x.fillStyle='#00ff88';x.fill();
 x.beginPath();x.arc(w-1,ly,9,0,Math.PI*2);x.fillStyle='rgba(0,255,136,0.15)';x.fill();

 x.fillStyle='rgba(255,255,255,0.2)';x.font='9px JetBrains Mono,monospace';x.textAlign='right';
 for(var i=0;i<5;i++){x.fillText('$'+(mx-i/4*rn).toFixed(2),w-6,i/4*h+12)}

 x.textAlign='center';x.fillStyle='rgba(255,255,255,0.12)';
 var step=Math.floor(d.length/4);
 for(var i=0;i<5;i++){var idx=Math.min(i*step,P.length-1);
 if(P[idx]&&P[idx].t){var t=new Date(P[idx].t);x.fillText(t.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}),idx/(d.length-1)*w,h-4)}}
}

function gridViz(p,sp,lv){
 if(!p)return'';var h='';
 for(var i=lv;i>=1;i--){var s=(p+p*(sp/100)*i).toFixed(2);
 h+='<div style="display:flex;align-items:center;gap:8px;padding:3px 0"><span style="font-size:9px;font-weight:600;padding:2px 8px;border-radius:4px;background:rgba(255,68,102,.1);color:#ff4466;width:40px;text-align:center">SELL</span><div style="flex:1;height:1px;background:rgba(255,68,102,.12)"></div><span style="color:rgba(255,255,255,.4);font-variant-numeric:tabular-nums">$'+Number(s).toLocaleString()+'</span></div>'}
 h+='<div style="display:flex;align-items:center;gap:8px;padding:6px 0;font-weight:700"><span style="font-size:9px;padding:2px 8px;border-radius:4px;background:rgba(255,255,255,.08);color:#fff;width:40px;text-align:center">NOW</span><div style="flex:1;height:2px;background:rgba(255,255,255,.12)"></div><span style="color:#00ff88;font-family:Sora;font-size:13px">$'+Number(p).toLocaleString(void 0,{minimumFractionDigits:2})+'</span></div>';
 for(var i=1;i<=lv;i++){var b=(p-p*(sp/100)*i).toFixed(2);
 h+='<div style="display:flex;align-items:center;gap:8px;padding:3px 0"><span style="font-size:9px;font-weight:600;padding:2px 8px;border-radius:4px;background:rgba(0,255,136,.1);color:#00ff88;width:40px;text-align:center">BUY</span><div style="flex:1;height:1px;background:rgba(0,255,136,.1)"></div><span style="color:rgba(255,255,255,.4);font-variant-numeric:tabular-nums">$'+Number(b).toLocaleString()+'</span></div>'}
 return h}

async function R(){try{
 var[s,t,d,p]=await Promise.all([fetch('/api/summary').then(function(r){return r.json()}).catch(function(){return null}),fetch('/api/trades').then(function(r){return r.json()}).catch(function(){return[]}),fetch('/api/daily').then(function(r){return r.json()}).catch(function(){return[]}),fetch('/api/prices').then(function(r){return r.json()}).catch(function(){return[]})]);
 if(!s||!s.symbol)return;

 var dt=document.getElementById('dt'),st=document.getElementById('st'),bg=document.getElementById('bg'),ss=s.bot_status||'';
 if(ss.indexOf('trading')>=0){dt.style.background='#00ff88';bg.style.background='rgba(0,255,136,.08)';bg.style.borderColor='rgba(0,255,136,.2)';st.style.color='#00ff88';st.textContent='LIVE'}
 else if(ss.indexOf('arget')>=0||ss.indexOf('🎯')>=0){dt.style.background='#4dc9f6';bg.style.background='rgba(77,201,246,.08)';bg.style.borderColor='rgba(77,201,246,.2)';st.style.color='#4dc9f6';st.textContent='TARGET HIT ✓';dt.style.animation='none'}
 else{dt.style.background='#ffaa00';bg.style.background='rgba(255,170,0,.08)';bg.style.borderColor='rgba(255,170,0,.2)';st.style.color='#ffaa00';st.textContent=ss.substring(0,25).toUpperCase()}
 if(s.testnet)document.getElementById('tn').style.display='block';

 var tp=s.today_pnl||0,te=document.getElementById('tp');
 te.textContent=(tp>=0?'+':'−')+' $'+Math.abs(tp).toFixed(2);te.style.color=tp>=0?'#00ff88':'#ff4466';
 document.getElementById('ts').textContent=s.daily_target_hit?'🎯 Target reached! Bot paused.':'target: $'+(s.daily_target||5).toFixed(2);
 var pc=Math.min(Math.max(s.today_progress_pct||0,0),100);
 document.getElementById('br').style.width=pc+'%';
 if(s.daily_target_hit)document.getElementById('br').style.background='linear-gradient(90deg,#4dc9f6,#00bbff)';
 document.getElementById('pp').textContent=pc.toFixed(0)+'%';document.getElementById('pt').textContent='$'+(s.daily_target||5).toFixed(2);

 document.getElementById('bl').textContent='$'+(s.total_value||0).toFixed(2);
 var op=s.total_pnl||0,oe=document.getElementById('op');oe.textContent=(op>=0?'+':'')+' $'+Math.abs(op).toFixed(2);oe.style.color=op>=0?'#00ff88':'#ff4466';
 document.getElementById('tt').textContent=s.today_trades||0;
 document.getElementById('wd').textContent=(s.profitable_days||0)+'/'+(s.total_days||0);
 document.getElementById('bd').textContent='+$'+(s.best_day||0).toFixed(2);
 document.getElementById('dd').textContent=(s.max_drawdown||0).toFixed(2)+'%';

 document.getElementById('sy').textContent=(s.symbol||'').replace('USDT',' / USDT');
 document.getElementById('px').textContent='$'+(s.price||0).toLocaleString(void 0,{minimumFractionDigits:2,maximumFractionDigits:2});
 if(s.last_update)document.getElementById('lu').textContent=new Date(s.last_update).toLocaleTimeString();
 if(p&&p.length>=2)drawChart(p);
 if(s.price)document.getElementById('gv').innerHTML=gridViz(s.price,s.grid_spacing_pct||.15,s.grid_levels||4);

 var sc=[['Strategy','Grid Trading'],['Symbol',(s.symbol||'').replace('USDT','/USDT')],['Grid Levels',(s.grid_levels||4)+' levels'],['Spacing',(s.grid_spacing_pct||.15)+'%'],['Trade Size','$'+(s.trade_amount_usdt||15)+' / level'],['Cycle','Every '+(s.cycle_seconds||30)+'s'],['Daily Target','$'+(s.daily_target||5).toFixed(2)],['Loss Limit','$'+(s.daily_loss_limit||-3).toFixed(2)],['Balance Cap',(s.max_balance_pct||30)+'%'],['Max Drawdown',(s.max_drawdown_pct||2)+'%']];
 document.getElementById('sg').innerHTML=sc.map(function(x){return'<div style="display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid rgba(255,255,255,.025)"><span style="color:rgba(255,255,255,.35)">'+x[0]+'</span><span style="color:#fff;font-weight:500">'+x[1]+'</span></div>'}).join('');

 if(d&&d.length>0){var mx=Math.max.apply(null,d.map(function(x){return Math.abs(x.pnl)}));mx=mx||1;
 document.getElementById('db').innerHTML=d.slice(-30).map(function(x){var ht=Math.max(Math.abs(x.pnl)/mx*55,3);return'<div style="flex:1;height:'+ht+'px;border-radius:2px;background:'+(x.pnl>=0?'rgba(0,255,136,.55)':'rgba(255,68,102,.55)')+';transition:height .3s" title="'+x.date+': $'+x.pnl.toFixed(2)+'"></div>'}).join('');
 var sl=d.slice(-30);document.getElementById('dl').innerHTML='<span>'+(sl[0]?sl[0].date.slice(5):'')+'</span><span>today</span>'}

 var fl=(t||[]).filter(function(x){return x.status==='FILLED'}).slice(-20).reverse();
 if(fl.length>0){document.getElementById('tl').innerHTML=fl.map(function(x,i){var ib=x.side==='BUY';var ps=x.pnl!==void 0?((x.pnl>=0?'+':'')+' $'+Math.abs(x.pnl).toFixed(4)):'';var pc2=x.pnl>=0?'#00ff88':'#ff4466';var tm=x.time?new Date(x.time).toLocaleTimeString():'';
 return'<div style="display:flex;justify-content:space-between;align-items:center;padding:7px 0;border-bottom:1px solid rgba(255,255,255,.025);font-size:11px'+(i===0?';animation:su .3s':'')+'"><div style="display:flex;gap:8px;align-items:center"><span style="font-size:9px;font-weight:600;padding:2px 8px;border-radius:4px;background:'+(ib?'rgba(0,255,136,.1)':'rgba(255,68,102,.1)')+';color:'+(ib?'#00ff88':'#ff4466')+'">'+x.side+'</span><span style="color:rgba(255,255,255,.4)">'+(x.quantity||0).toFixed(6)+' @ $'+(x.price||0).toLocaleString()+'</span></div><div style="display:flex;gap:10px;align-items:center"><span style="color:'+pc2+';font-weight:500;font-variant-numeric:tabular-nums">'+ps+'</span><span style="color:rgba(255,255,255,.15);font-size:10px">'+tm+'</span></div></div>'}).join('')}

 document.getElementById('lr').textContent=new Date().toLocaleTimeString();
}catch(e){console.error(e)}}
R();setInterval(R,5000);window.addEventListener('resize',R);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_GET(self):
        if self.path in("/","/dashboard"): self._h(DASH)
        elif self.path=="/api/summary": self._j(lj(SUMMARY_FILE,{}))
        elif self.path=="/api/trades": self._j(lj(TRADE_LOG,[]))
        elif self.path=="/api/daily": self._j(lj(DAILY_LOG,[]))
        elif self.path=="/api/prices": self._j(prices_mem)
        elif self.path=="/health": self._j({"ok":1})
        else: self.send_response(404);self.end_headers()
    def _h(self,c): self.send_response(200);self.send_header("Content-Type","text/html;charset=utf-8");self.end_headers();self.wfile.write(c.encode())
    def _j(self,d): self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Access-Control-Allow-Origin","*");self.end_headers();self.wfile.write(json.dumps(d).encode())

def main():
    cfg=load_config(); port=int(os.environ.get("PORT",cfg.get("port",3000)))
    print(f"""
  ╔══════════════════════════════════════════════════════╗
  ║          ⚡ NEXUS TRADER — LOCAL AUTO-PILOT          ║
  ╠══════════════════════════════════════════════════════╣
  ║   Dashboard:  http://localhost:{port:<5}                ║
  ║   Target:     ${cfg['daily_target']}/day                           ║
  ║   Symbol:     {cfg['symbol']:<10}                         ║
  ║   Mode:       {'TESTNET' if cfg.get('testnet') else '🔴 LIVE'}                                ║
  ║   Stop:       Ctrl+C                                 ║
  ╚══════════════════════════════════════════════════════╝""")
    print(f"\n  Connecting...")
    px=None; attempt=0
    while px is None:
        attempt+=1; px=get_price(cfg)
        if px: print(f"  ✓ {cfg['symbol']} = ${px:,.2f}"); break
        print(f"  ✗ Price fetch failed (attempt {attempt}). Retrying in 30s...")
        time.sleep(30)
    bl=get_balance(cfg)
    if bl:
        print(f"  ✓ Account OK")
        for a,b in bl.items():
            if b["total"]>0.0001: print(f"    {a}: {b['total']:.6f}")
    else: print(f"  ⚠ Account fetch failed — bot will keep retrying in background loop")
    fetch_exchange_filters(cfg)
    threading.Thread(target=bot_loop,args=(cfg,),daemon=True).start()
    print(f"\n  🤖 Bot running every {cfg.get('cycle_seconds',30)}s")
    print(f"  🌐 Open http://localhost:{port}\n")
    try: HTTPServer(("0.0.0.0",port),H).serve_forever()
    except KeyboardInterrupt:
        print(f"\n  ■ Stopping..."); n=cancel_all(cfg); print(f"  ✓ {n} orders cancelled")
        s=lj(STATE_FILE,{}); print(f"  💰 Today: ${s.get('today_pnl',0):+.2f}  │  Total: ${s.get('total_pnl',0):+.2f}")
        print(f"  ✓ Saved. Run again: python app.py\n")

if __name__=="__main__": main()

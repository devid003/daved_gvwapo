import os, time, asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
import aiohttp
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route
from starlette.middleware.base import BaseHTTPMiddleware

TOKEN=os.getenv("RENDER_API_KEY","").strip()
SERVICE=os.getenv("RENDER_SERVICE_ID","").strip()
SITE=(os.getenv("SITE_URL") or os.getenv("RENDER_SITE_URL") or "https://daved-gvwapo.wasmer.app").rstrip("/")
MONITOR_PASSWORD=os.getenv("MONITOR_PASSWORD","").strip()
SECRET=os.getenv("MONITOR_SECRET_KEY","").strip() or os.urandom(32).hex()
CHECKS=[("Website Login", "/login"),("Website Prompt", "/prompts"),("Website Watch", "/watch"),("Website Voiceover", "/voiceover"),("Website Health", "/health")]
app=Starlette()
app.add_middleware(SessionMiddleware,secret_key=SECRET,https_only=True,same_site="lax")

def page(body):
 return HTMLResponse("""<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Syndicate Ops Monitor</title>
<style>*{box-sizing:border-box}body{margin:0;background:#080d18;color:#e9eefb;font:15px system-ui}main{max-width:1120px;margin:auto;padding:28px}h1{font-size:28px}.muted{color:#9aa9c2}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px}.card{background:#111b2d;border:1px solid #25334b;border-radius:15px;padding:20px}.metric{font-size:27px;font-weight:700;margin-top:8px}.health{display:flex;justify-content:space-between;align-items:center;margin:10px 0;padding:14px;background:#111b2d;border-radius:12px}.green{color:#4ade80}.red{color:#fb7185}.yellow{color:#fbbf24}input,button{padding:12px;border-radius:9px;border:1px solid #34445f;background:#0a1221;color:white}button{cursor:pointer}</style><main>"""+body+"</main>")

async def login(request):
 if request.session.get("ok"): return RedirectResponse("/",303)
 if request.method=="POST":
  form=await request.form()
  if MONITOR_PASSWORD and str(form.get("password",""))==MONITOR_PASSWORD:
   request.session["ok"]=True; return RedirectResponse("/",303)
 return page("<h1>Ops Monitor Login</h1><form method=post><input type=password name=password placeholder='Monitor password' required><button>Sign in</button></form>")

async def fetch_metrics(session, endpoint):
 if not TOKEN or not SERVICE: return {"configured":False}
 end=datetime.now(timezone.utc); start=end-timedelta(hours=24)
 params={"resource":SERVICE,"startTime":start.isoformat(),"endTime":end.isoformat(),"resolutionSeconds":300}
 url="https://api.render.com/v1/metrics/"+endpoint+"?"+urlencode(params)
 async with session.get(url,headers={"Authorization":"Bearer "+TOKEN,"Accept":"application/json"},timeout=15) as r:
  return {"configured":True,"status":r.status,"data":await r.json(content_type=None)}

async def dashboard(request):
 if not request.session.get("ok"): return RedirectResponse("/login",303)
 results=[]
 timeout=aiohttp.ClientTimeout(total=30)  # Wasmer can take a while to wake a sleeping app
 async with aiohttp.ClientSession(timeout=timeout) as s:
  async def check(label,path):
   try:
    async with s.get(SITE+path,allow_redirects=True) as r:
     return {"name":label,"status":"healthy" if r.status<500 else "down","code":r.status,"url":path}
   except Exception as e: return {"name":label,"status":"down","code":"NETWORK","detail":(type(e).__name__+": "+str(e))[:160],"url":path}
  results=await asyncio.gather(*(check(n,p) for n,p in CHECKS))
  cpu=await fetch_metrics(s,"cpu")
  req=await fetch_metrics(s,"http-requests")
 statuses=sum(1 for x in results if x["status"]=="healthy")
 cpu_json=cpu.get("data",[])
 req_json=req.get("data",[])
 def total_points(data):
  total=0
  def walk(v):
   nonlocal total
   if isinstance(v,dict):
    for k,x in v.items():
     if k.lower() in ("value","cpu","count","requests") and isinstance(x,(int,float)): total+=x
     else: walk(x)
   elif isinstance(v,list):
    for x in v: walk(x)
  walk(data); return round(total,2)
 cpu_sum=total_points(cpu_json); request_sum=total_points(req_json)
 body=f"""<h1>Syndicate Operations Monitor</h1><p class=muted>Render service · live probe + rolling 24-hour Render metrics · refreshed manually</p>
 <div class=grid><section class=card><div class=muted>Website checks</div><div class=metric>{statuses}/{len(results)}</div><div class={'green' if statuses==len(results) else 'red'}>{'ALL CHECKS HEALTHY' if statuses==len(results) else 'DEGRADED / DOWN'}</div></section>
 <section class=card><div class=muted>HTTP request metric</div><div class=metric>{request_sum if req.get('status')==200 else '—'}</div><div class=muted>24h API payload aggregate (provider format)</div></section>
 <section class=card><div class=muted>CPU metric</div><div class=metric>{cpu_sum if cpu.get('status')==200 else '—'}</div><div class=muted>24h API payload aggregate; not instantaneous CPU %</div></section>
 <section class=card><div class=muted>Active members / prompts consumed</div><div class=metric>— / —</div><div class=yellow>Needs a secured telemetry endpoint from Render app</div></section>
 <section class=card><div class=muted>DB storage / DB activity</div><div class=metric>—</div><div class=yellow>Configure Render Postgres resource ID + metrics stream/API</div></section>
 </div><h2>Website components</h2>"""
 for x in results:
  good=x["status"]=="healthy"
  body+=f'<div class=health><div><b>{x["name"]}</b><div class=muted>{SITE}{x["url"]} · HTTP {x["code"]}{(" · "+x["detail"]) if x.get("detail") else ""}</div></div><strong class={"green" if good else "red"}>{"● HEALTHY" if good else "● UNHEALTHY"}</strong></div>'
 body+='<p class=muted>Checks are HTTP probes; 4xx/redirect after follow-up are treated as reachable (healthy), 5xx/network failure red. <a style="color:#9cc4ff" href="/logout">Logout</a></p><form method=get><button>Refresh checks</button></form>'
 return page(body)

async def logout(request):
 request.session.clear(); return RedirectResponse("/login",303)

app.routes.extend([Route("/login",login,methods=["GET","POST"]),Route("/",dashboard),Route("/logout",logout)])

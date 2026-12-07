"""
web_analytics.py - self-hosted website analytics in ONE file (Flask + SQLite).

What it does
  1. Serves /tracker.js  -> a small script you paste into any website.
  2. Receives events at /collect and stores them in SQLite.
  3. Serves a dashboard at /dashboard?key=YOUR_KEY with all analytics.

Run
  pip install flask
  DASHBOARD_KEY=mysecret python web_analytics.py
  Open  http://localhost:5000/demo                      (test page)
  Open  http://localhost:5000/dashboard?key=mysecret    (analytics)

Add to your website (before </head>)
  <script async src="https://YOUR-SERVER/tracker.js?site=mysite"></script>

Track custom things
  <button data-track="book_demo_click">Book demo</button>
  window.track("video_played", {label: "intro video"});
"""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from flask import Blueprint, Flask, Response, jsonify, request

# ----------------------------------------------------------------- config ---
DB_PATH = os.environ.get("ANALYTICS_DB", "analytics.db")
DASH_KEY = os.environ.get("DASHBOARD_KEY", "change-me")      # CHANGE THIS
IP_SALT = os.environ.get("IP_SALT", "change-this-salt")      # CHANGE THIS
TZ_OFFSET = int(os.environ.get("TZ_OFFSET_MIN", "330")) * 60  # 330 = IST (UTC+5:30)

# Events that count as "conversions" (shown on the dashboard)
CONVERSIONS = ("phone_click", "location_click", "whatsapp_click",
               "email_click", "form_submit")
NON_INTERACTION = ("pageview", "page_exit")
BOT_RE = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse|preview|curl|wget|python-requests",
                    re.I)

app = Flask(__name__)


# --------------------------------------------------------------- database ---
def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER, site TEXT, visitor_id TEXT, session_id TEXT, pv_id TEXT,
            name TEXT, url TEXT, path TEXT, title TEXT, referrer TEXT, ref_domain TEXT,
            channel TEXT, utm_source TEXT, utm_medium TEXT, utm_campaign TEXT,
            device TEXT, browser TEXT, os TEXT, country TEXT, ip_hash TEXT,
            label TEXT, value REAL, scroll INTEGER)""")
        for col in ("ts", "site", "visitor_id", "session_id", "name", "pv_id"):
            c.execute(f"CREATE INDEX IF NOT EXISTS ix_{col} ON events({col})")


# ---------------------------------------------------------------- helpers ---
def parse_ua(ua):
    l = ua.lower()
    if "ipad" in l or "tablet" in l or ("android" in l and "mobile" not in l):
        device = "Tablet"
    elif "mobi" in l or "iphone" in l or "android" in l:
        device = "Mobile"
    else:
        device = "Desktop"
    for key, name in (("edg/", "Edge"), ("opr/", "Opera"), ("samsungbrowser", "Samsung Internet"),
                      ("chrome/", "Chrome"), ("crios", "Chrome"), ("firefox/", "Firefox"),
                      ("fxios", "Firefox"), ("safari/", "Safari")):
        if key in l:
            browser = name
            break
    else:
        browser = "Other"
    for key, name in (("windows", "Windows"), ("android", "Android"), ("iphone", "iOS"),
                      ("ipad", "iOS"), ("mac os", "macOS"), ("cros", "ChromeOS"),
                      ("linux", "Linux")):
        if key in l:
            os_ = name
            break
    else:
        os_ = "Other"
    return device, browser, os_


SEARCH = {"google", "bing", "duckduckgo", "yahoo", "baidu", "ecosia", "yandex"}
SOCIAL = ("facebook.com", "instagram.com", "twitter.com", "t.co", "x.com", "linkedin.com",
          "lnkd.in", "youtube.com", "reddit.com", "pinterest.com", "whatsapp.com", "wa.me")


def classify_channel(ref_domain, site_host, medium):
    m = (medium or "").lower()
    if m in ("cpc", "ppc", "paid", "paidsearch", "display"):
        return "Paid"
    if m == "email":
        return "Email"
    if m in ("social", "paid-social"):
        return "Social"
    if not ref_domain:
        return "Direct"
    if ref_domain == site_host:
        return "Internal"
    if SEARCH & set(ref_domain.split(".")):
        return "Organic Search"
    if any(ref_domain == s or ref_domain.endswith("." + s) for s in SOCIAL):
        return "Social"
    return "Referral"


def clean_domain(url):
    try:
        h = (urlparse(url).hostname or "").lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def authed():
    supplied = request.args.get("key") or request.headers.get("X-API-Key") or ""
    return hmac.compare_digest(supplied, DASH_KEY)


@app.after_request
def cors(resp):
    if request.path == "/collect" or request.path == "/tracker.js":
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


# --------------------------------------------------------------- collector ---
@app.route("/collect", methods=["POST", "OPTIONS"])
def collect():
    if request.method == "OPTIONS":
        return ("", 204)
    ua = request.headers.get("User-Agent", "")
    if BOT_RE.search(ua):
        return ("", 204)
    try:
        d = json.loads(request.get_data(as_text=True))
        name = str(d["name"])[:60]
        url = str(d.get("url", ""))[:500]
    except Exception:
        return ("", 400)

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    utm = lambda k: (qs.get(k, [""])[0])[:80]
    ref = str(d.get("ref", ""))[:500]
    ref_domain = clean_domain(ref)
    site_host = clean_domain(url)
    device, browser, os_ = parse_ua(ua)
    ip = (request.headers.get("X-Forwarded-For", request.remote_addr or "")).split(",")[0].strip()
    ip_hash = hashlib.sha256(f"{IP_SALT}{ip}{ua}".encode()).hexdigest()[:16]   # raw IP never stored
    country = (request.headers.get("CF-IPCountry") or request.headers.get("X-Country") or "Unknown")

    row = (int(time.time()), str(d.get("site", "default"))[:40], str(d.get("vid", ""))[:64],
           str(d.get("sid", ""))[:64], str(d.get("pv", ""))[:64], name, url, parsed.path or "/",
           str(d.get("title", ""))[:200], ref, ref_domain,
           classify_channel(ref_domain, site_host, utm("utm_medium")),
           utm("utm_source"), utm("utm_medium"), utm("utm_campaign"),
           device, browser, os_, country, ip_hash,
           str(d.get("label", ""))[:300], float(d.get("value") or 0), int(d.get("scroll") or 0))
    with db() as c:
        c.execute("""INSERT INTO events(ts,site,visitor_id,session_id,pv_id,name,url,path,title,
                     referrer,ref_domain,channel,utm_source,utm_medium,utm_campaign,device,browser,
                     os,country,ip_hash,label,value,scroll)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", row)
    return ("", 204)


# ------------------------------------------------------------- tracker JS ---
TRACKER_JS = r"""
(function(){
  if (window.__ta) return; window.__ta = 1;
  var ENDPOINT = "__ENDPOINT__/collect", SITE = "__SITE__";
  function uid(){ return (window.crypto && crypto.randomUUID) ? crypto.randomUUID()
                   : Math.random().toString(36).slice(2) + Date.now().toString(36); }
  function get(k){ try { return localStorage.getItem(k); } catch(e){ return null; } }
  function set(k,v){ try { localStorage.setItem(k,v); } catch(e){} }

  var vid = get("ta_vid"); if (!vid){ vid = uid(); set("ta_vid", vid); }
  var sess; try { sess = JSON.parse(get("ta_s")); } catch(e){}
  var now = Date.now();
  if (!sess || now - sess.last > 30*60*1000) sess = {id: uid(), last: now};   // 30 min timeout
  function touch(){ sess.last = Date.now(); set("ta_s", JSON.stringify(sess)); }
  touch();

  var pv = uid(), maxScroll = 0, active = 0, lastTick = Date.now(), visible = !document.hidden;

  function send(name, extra){
    touch();
    var p = {site: SITE, vid: vid, sid: sess.id, pv: pv, name: name, url: location.href,
             title: document.title, ref: document.referrer};
    for (var k in (extra||{})) p[k] = extra[k];
    var body = JSON.stringify(p);
    if (navigator.sendBeacon) navigator.sendBeacon(ENDPOINT, new Blob([body], {type: "text/plain"}));
    else fetch(ENDPOINT, {method: "POST", body: body, keepalive: true, mode: "no-cors"});
  }
  window.track = function(name, extra){ send(name, extra); };

  function pageview(){ pv = uid(); maxScroll = 0; active = 0; lastTick = Date.now(); send("pageview"); }
  pageview();

  // SPA support (React / Vue / Next client-side routing)
  ["pushState","replaceState"].forEach(function(fn){
    var orig = history[fn];
    history[fn] = function(){ exit(); var r = orig.apply(this, arguments); setTimeout(pageview, 0); return r; };
  });
  window.addEventListener("popstate", function(){ exit(); setTimeout(pageview, 0); });

  // scroll depth + engaged time
  window.addEventListener("scroll", function(){
    var h = document.documentElement, total = h.scrollHeight - h.clientHeight;
    var pct = total > 0 ? Math.round((window.scrollY / total) * 100) : 100;
    if (pct > maxScroll) maxScroll = Math.min(pct, 100);
  }, {passive: true});
  setInterval(function(){ if (visible) active += (Date.now() - lastTick) / 1000; lastTick = Date.now(); }, 1000);
  function exit(){ send("page_exit", {value: Math.round(active), scroll: maxScroll}); }
  document.addEventListener("visibilitychange", function(){
    visible = !document.hidden; lastTick = Date.now(); if (document.hidden) exit();
  });
  window.addEventListener("pagehide", exit);

  // click classification
  var MAPS = /(google\.[a-z.]+\/maps|maps\.google|goo\.gl\/maps|maps\.app\.goo\.gl|maps\.apple\.com|waze\.com|openstreetmap\.org|^geo:)/i;
  var FILES = /\.(pdf|docx?|xlsx?|pptx?|zip|csv|mp4|mp3)(\?|$)/i;
  document.addEventListener("click", function(e){
    var el = e.target.closest ? e.target.closest("a,button,[data-track]") : null;
    if (!el) return;
    var custom = el.getAttribute("data-track");
    var text = (el.innerText || el.value || el.getAttribute("aria-label") || "").trim().slice(0, 80);
    if (custom) send(custom, {label: text});
    var href = el.getAttribute("href") || "";
    if (!href) return;
    var h = el.href || href;
    if (/^tel:/i.test(href))            send("phone_click",    {label: href.replace(/^tel:/i, "")});
    else if (/^mailto:/i.test(href))    send("email_click",    {label: href.replace(/^mailto:/i, "").split("?")[0]});
    else if (/wa\.me|whatsapp\.com|^whatsapp:/i.test(h)) send("whatsapp_click", {label: h});
    else if (MAPS.test(h))              send("location_click", {label: h});
    else if (FILES.test(h))             send("download_click", {label: h});
    else if (el.hostname && el.hostname !== location.hostname) send("outbound_click", {label: h});
  }, true);

  // form submissions
  document.addEventListener("submit", function(e){
    var f = e.target;
    send("form_submit", {label: f.id || f.getAttribute("name") || f.getAttribute("action") || "form"});
  }, true);
})();
"""


@app.route("/tracker.js")
def tracker_js():
    site = re.sub(r"[^\w.-]", "", request.args.get("site", "default"))[:40] or "default"
    endpoint = request.host_url.rstrip("/")
    js = TRACKER_JS.replace("__ENDPOINT__", endpoint).replace("__SITE__", site)
    return Response(js, mimetype="application/javascript",
                    headers={"Cache-Control": "public, max-age=3600"})


# --------------------------------------------------------------- analytics ---
def q(c, sql, **p):
    return [dict(r) for r in c.execute(sql, p)]


def compute_stats(days, site):
    now = int(time.time())
    p = dict(since=now - days * 86400, site=site, off=TZ_OFFSET)
    W = "ts >= :since AND (:site = '' OR site = :site)"
    conv_in = ",".join(f"'{n}'" for n in CONVERSIONS)
    skip_in = ",".join(f"'{n}'" for n in NON_INTERACTION)
    out = {}
    with db() as c:
        out["sites"] = [r["site"] for r in c.execute("SELECT DISTINCT site FROM events ORDER BY site")]

        # ---- overview
        pageviews = c.execute(f"SELECT COUNT(*) n FROM events WHERE name='pageview' AND {W}", p).fetchone()["n"]
        visitors = c.execute(f"SELECT COUNT(DISTINCT visitor_id) n FROM events WHERE {W}", p).fetchone()["n"]
        new_visitors = c.execute(
            """SELECT COUNT(*) n FROM (SELECT visitor_id, MIN(ts) f FROM events
               WHERE (:site='' OR site=:site) GROUP BY visitor_id HAVING f >= :since)""", p).fetchone()["n"]
        sessions = q(c, f"""SELECT session_id, MIN(ts) st, MAX(ts) en,
                            SUM(name='pageview') pv,
                            SUM(name NOT IN ({skip_in})) inter,
                            SUM(name IN ({conv_in})) conv
                            FROM events WHERE {W} GROUP BY session_id""", **p)
        n_sess = len(sessions)
        bounces = sum(1 for s in sessions if s["pv"] <= 1 and s["inter"] == 0)
        conv_sess = sum(1 for s in sessions if s["conv"] > 0)
        avg_sess = sum(s["en"] - s["st"] for s in sessions) / n_sess if n_sess else 0
        page_time = c.execute(f"""SELECT AVG(d) t, AVG(s) sc FROM (
                SELECT pv_id, MAX(value) d, MAX(scroll) s FROM events
                WHERE name='page_exit' AND {W} GROUP BY pv_id)""", p).fetchone()
        live = c.execute("SELECT COUNT(DISTINCT visitor_id) n FROM events WHERE ts >= ?",
                         (now - 300,)).fetchone()["n"]
        out["overview"] = {
            "pageviews": pageviews, "visitors": visitors, "sessions": n_sess,
            "new_visitors": new_visitors, "returning_visitors": max(visitors - new_visitors, 0),
            "pages_per_session": round(pageviews / n_sess, 2) if n_sess else 0,
            "bounce_rate": round(100 * bounces / n_sess, 1) if n_sess else 0,
            "avg_session_sec": round(avg_sess), "avg_time_on_page_sec": round(page_time["t"] or 0),
            "avg_scroll_pct": round(page_time["sc"] or 0),
            "conversion_rate": round(100 * conv_sess / n_sess, 1) if n_sess else 0,
            "live_visitors": live,
        }

        # ---- daily + hourly traffic
        day_expr = "strftime('%Y-%m-%d', ts + :off, 'unixepoch')"
        rows = q(c, f"""SELECT {day_expr} d, SUM(name='pageview') pageviews,
                        COUNT(DISTINCT visitor_id) visitors, COUNT(DISTINCT session_id) sessions
                        FROM events WHERE {W} GROUP BY d""", **p)
        by_day = {r["d"]: r for r in rows}
        conv_rows = q(c, f"""SELECT {day_expr} d, name, COUNT(*) n FROM events
                             WHERE name IN ({conv_in}) AND {W} GROUP BY d, name""", **p)
        conv_day = {}
        for r in conv_rows:
            conv_day.setdefault(r["d"], {})[r["name"]] = r["n"]
        today = datetime.fromtimestamp(now + TZ_OFFSET, tz=timezone.utc).date()
        daily = []
        for i in range(days - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            r = by_day.get(d, {})
            daily.append({"date": d, "pageviews": r.get("pageviews", 0), "visitors": r.get("visitors", 0),
                          "sessions": r.get("sessions", 0), "conversions": conv_day.get(d, {})})
        out["daily"] = daily
        hours = {r["h"]: r["n"] for r in q(c, f"""SELECT CAST(strftime('%H', ts + :off, 'unixepoch') AS INT) h,
                                                 COUNT(*) n FROM events WHERE name='pageview' AND {W} GROUP BY h""", **p)}
        out["hourly"] = [hours.get(h, 0) for h in range(24)]

        # ---- pages
        pages = q(c, f"""SELECT path, COUNT(*) views, COUNT(DISTINCT visitor_id) visitors
                         FROM events WHERE name='pageview' AND {W} GROUP BY path ORDER BY views DESC LIMIT 15""", **p)
        times = {r["path"]: r for r in q(c, f"""SELECT path, AVG(d) t, AVG(s) sc FROM (
                    SELECT path, pv_id, MAX(value) d, MAX(scroll) s FROM events
                    WHERE name='page_exit' AND {W} GROUP BY pv_id) GROUP BY path""", **p)}
        for r in pages:
            t = times.get(r["path"], {})
            r["avg_time"] = round(t.get("t") or 0)
            r["avg_scroll"] = round(t.get("sc") or 0)
        out["pages"] = pages
        out["entry_pages"] = q(c, f"""SELECT path, COUNT(*) sessions FROM (
                SELECT session_id, path, MIN(ts) FROM events WHERE name='pageview' AND {W} GROUP BY session_id)
                GROUP BY path ORDER BY sessions DESC LIMIT 10""", **p)

        # ---- acquisition
        out["channels"] = q(c, f"""SELECT channel name, COUNT(*) n FROM (
                SELECT session_id, channel, MIN(ts) FROM events WHERE name='pageview' AND {W} GROUP BY session_id)
                WHERE channel != 'Internal' GROUP BY channel ORDER BY n DESC""", **p)
        out["referrers"] = q(c, f"""SELECT ref_domain name, COUNT(*) n FROM events
                WHERE name='pageview' AND ref_domain != '' AND channel != 'Internal' AND {W}
                GROUP BY ref_domain ORDER BY n DESC LIMIT 10""", **p)
        out["campaigns"] = q(c, f"""SELECT utm_source source, utm_medium medium, utm_campaign campaign,
                COUNT(DISTINCT session_id) sessions FROM events
                WHERE name='pageview' AND utm_source != '' AND {W}
                GROUP BY utm_source, utm_medium, utm_campaign ORDER BY sessions DESC LIMIT 10""", **p)

        # ---- audience
        for key, col in (("devices", "device"), ("browsers", "browser"), ("os", "os"), ("countries", "country")):
            out[key] = q(c, f"""SELECT {col} name, COUNT(DISTINCT visitor_id) n FROM events
                                WHERE {W} GROUP BY {col} ORDER BY n DESC LIMIT 10""", **p)

        # ---- conversions & clicks
        out["conversions"] = q(c, f"""SELECT name, COUNT(*) total, COUNT(DISTINCT visitor_id) visitors
                FROM events WHERE name IN ({conv_in}) AND {W} GROUP BY name ORDER BY total DESC""", **p)
        out["conversions_by_page"] = q(c, f"""SELECT path,
                SUM(name='phone_click') phone, SUM(name='location_click') location,
                SUM(name='whatsapp_click') whatsapp, SUM(name='email_click') email,
                SUM(name='form_submit') forms FROM events
                WHERE name IN ({conv_in}) AND {W} GROUP BY path ORDER BY COUNT(*) DESC LIMIT 15""", **p)
        out["top_clicks"] = q(c, f"""SELECT name, label, COUNT(*) n FROM events
                WHERE name NOT IN ({skip_in}) AND {W} GROUP BY name, label ORDER BY n DESC LIMIT 20""", **p)
        out["recent"] = q(c, """SELECT ts, name, path, label, device, country FROM events
                                ORDER BY id DESC LIMIT 20""")
    return out


@app.route("/api/stats")
def api_stats():
    if not authed():
        return jsonify(error="unauthorized"), 401
    days = max(1, min(int(request.args.get("days", 30)), 365))
    return jsonify(compute_stats(days, request.args.get("site", "")))


@app.route("/api/export.csv")
def export_csv():
    if not authed():
        return jsonify(error="unauthorized"), 401
    with db() as c:
        cur = c.execute("SELECT * FROM events ORDER BY id")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([d[0] for d in cur.description])
        w.writerows(cur)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=events.csv"})


# --------------------------------------------------------------- dashboard ---
DASHBOARD_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Website Analytics</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{--bg:#f6f7f9;--card:#fff;--tx:#1b1f24;--mut:#6b7280;--bd:#e5e7eb;--ac:#2563eb;--gr:#10b981;--or:#f59e0b}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--tx:#e6e8ec;--mut:#9aa3b2;--bd:#262b36;--ac:#60a5fa}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--tx)}
header{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:14px 20px}
h1{font-size:18px;margin:0}select,a.btn{background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:6px 10px;text-decoration:none;font:inherit}
main{padding:0 20px 30px;max-width:1300px;margin:auto}
.grid{display:grid;gap:12px}.kpis{grid-template-columns:repeat(auto-fit,minmax(150px,1fr));margin-bottom:12px}
.two{grid-template-columns:repeat(auto-fit,minmax(380px,1fr));margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px;min-width:0}
.kpi .v{font-size:24px;font-weight:600}.kpi .l{color:var(--mut);font-size:12px}
h2{font-size:13px;margin:0 0 10px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:5px 6px;border-bottom:1px solid var(--bd);font-size:13px;word-break:break-word}
th{color:var(--mut);font-weight:500}.scroll{overflow-x:auto}canvas{max-height:260px}
.live{color:var(--gr);font-weight:600}
</style></head><body>
<header><h1>Website Analytics <span class="live" id="live"></span></h1>
<div><select id="site"><option value="">All sites</option></select>
<select id="days"><option value="1">Today</option><option value="7">7 days</option>
<option value="30" selected>30 days</option><option value="90">90 days</option></select>
<a class="btn" id="csv" href="#">Export CSV</a></div></header>
<main>
<div class="grid kpis" id="kpis"></div>
<div class="grid two"><div class="card"><h2>Traffic</h2><canvas id="cTraffic"></canvas></div>
<div class="card"><h2>Conversions per day</h2><canvas id="cConv"></canvas></div></div>
<div class="grid two"><div class="card"><h2>Conversions (calls, location, WhatsApp, email, forms)</h2><div class="scroll"><table id="tConv"></table></div></div>
<div class="card"><h2>Conversions by page</h2><div class="scroll"><table id="tConvPage"></table></div></div></div>
<div class="grid two"><div class="card"><h2>Top pages</h2><div class="scroll"><table id="tPages"></table></div></div>
<div class="card"><h2>Entry pages</h2><div class="scroll"><table id="tEntry"></table></div></div></div>
<div class="grid two"><div class="card"><h2>Traffic sources</h2><canvas id="cChan"></canvas></div>
<div class="card"><h2>Visits by hour of day</h2><canvas id="cHour"></canvas></div></div>
<div class="grid two"><div class="card"><h2>Referrers</h2><div class="scroll"><table id="tRef"></table></div></div>
<div class="card"><h2>UTM campaigns</h2><div class="scroll"><table id="tCamp"></table></div></div></div>
<div class="grid two"><div class="card"><h2>Devices</h2><canvas id="cDev"></canvas></div>
<div class="card"><h2>Browsers</h2><canvas id="cBro"></canvas></div></div>
<div class="grid two"><div class="card"><h2>Operating systems</h2><div class="scroll"><table id="tOs"></table></div></div>
<div class="card"><h2>Countries</h2><div class="scroll"><table id="tCtry"></table></div></div></div>
<div class="grid two"><div class="card"><h2>Top clicks &amp; events</h2><div class="scroll"><table id="tClicks"></table></div></div>
<div class="card"><h2>Live event feed</h2><div class="scroll"><table id="tRecent"></table></div></div></div>
</main>
<script>
const key=new URLSearchParams(location.search).get('key')||'';
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dur=s=>s>=60?Math.floor(s/60)+'m '+(s%60)+'s':s+'s';
const PAL=['#2563eb','#10b981','#f59e0b','#ef4444','#8b5cf6','#06b6d4','#ec4899','#84cc16'];
const LBL={phone_click:'Phone clicks',location_click:'Location clicks',whatsapp_click:'WhatsApp clicks',email_click:'Email clicks',form_submit:'Form submits'};
const charts={};
function chart(id,cfg){if(charts[id])charts[id].destroy();charts[id]=new Chart($(id),cfg);}
function table(id,cols,rows){$(id).innerHTML='<tr>'+cols.map(c=>'<th>'+c[0]+'</th>').join('')+'</tr>'+
 (rows.length?rows.map(r=>'<tr>'+cols.map(c=>'<td>'+esc(c[2]?c[2](r[c[1]],r):r[c[1]])+'</td>').join('')+'</tr>').join(''):'<tr><td colspan="'+cols.length+'">No data yet</td></tr>');}
function pie(id,rows,type){chart(id,{type:type||'doughnut',data:{labels:rows.map(r=>r.name),datasets:[{data:rows.map(r=>r.n),backgroundColor:PAL}]},options:{plugins:{legend:{position:'right'}}}});}
async function load(){
  const days=$('days').value,site=$('site').value;
  const r=await fetch('/api/stats?days='+days+'&site='+encodeURIComponent(site)+'&key='+encodeURIComponent(key));
  if(!r.ok){document.body.innerHTML='<p style="padding:30px">Unauthorized - add ?key=YOUR_DASHBOARD_KEY to the URL.</p>';return;}
  const d=await r.json(),o=d.overview;
  if($('site').options.length===1)d.sites.forEach(s=>$('site').add(new Option(s,s)));
  $('live').textContent='\u25CF '+o.live_visitors+' online now';
  const k=[['Visitors',o.visitors],['Page views',o.pageviews],['Sessions',o.sessions],['New visitors',o.new_visitors],
   ['Returning visitors',o.returning_visitors],['Pages / session',o.pages_per_session],['Bounce rate',o.bounce_rate+'%'],
   ['Avg session',dur(o.avg_session_sec)],['Avg time on page',dur(o.avg_time_on_page_sec)],['Avg scroll depth',o.avg_scroll_pct+'%'],
   ['Conversion rate',o.conversion_rate+'%']];
  const tot=n=>d.conversions.find(c=>c.name===n)?.total||0;
  k.push(['Phone clicks',tot('phone_click')],['Location clicks',tot('location_click')],['WhatsApp clicks',tot('whatsapp_click')],['Form submits',tot('form_submit')]);
  $('kpis').innerHTML=k.map(x=>'<div class="card kpi"><div class="v">'+esc(x[1])+'</div><div class="l">'+x[0]+'</div></div>').join('');
  const labels=d.daily.map(x=>x.date.slice(5));
  chart('cTraffic',{type:'line',data:{labels,datasets:[
    {label:'Page views',data:d.daily.map(x=>x.pageviews),borderColor:PAL[0],tension:.3},
    {label:'Visitors',data:d.daily.map(x=>x.visitors),borderColor:PAL[1],tension:.3},
    {label:'Sessions',data:d.daily.map(x=>x.sessions),borderColor:PAL[2],tension:.3}]},options:{interaction:{mode:'index',intersect:false}}});
  chart('cConv',{type:'bar',data:{labels,datasets:Object.keys(LBL).map((n,i)=>({label:LBL[n],backgroundColor:PAL[i],data:d.daily.map(x=>x.conversions[n]||0)}))},
    options:{scales:{x:{stacked:true},y:{stacked:true,beginAtZero:true}}}});
  table('tConv',[['Action','name',v=>LBL[v]||v],['Total','total'],['Unique visitors','visitors']],d.conversions);
  table('tConvPage',[['Page','path'],['Calls','phone'],['Location','location'],['WhatsApp','whatsapp'],['Email','email'],['Forms','forms']],d.conversions_by_page);
  table('tPages',[['Page','path'],['Views','views'],['Visitors','visitors'],['Avg time','avg_time',dur],['Scroll','avg_scroll',v=>v+'%']],d.pages);
  table('tEntry',[['Entry page','path'],['Sessions','sessions']],d.entry_pages);
  pie('cChan',d.channels);
  chart('cHour',{type:'bar',data:{labels:[...Array(24).keys()].map(h=>h+':00'),datasets:[{label:'Page views',data:d.hourly,backgroundColor:PAL[0]}]},options:{plugins:{legend:{display:false}}}});
  table('tRef',[['Referrer','name'],['Views','n']],d.referrers);
  table('tCamp',[['Source','source'],['Medium','medium'],['Campaign','campaign'],['Sessions','sessions']],d.campaigns);
  pie('cDev',d.devices);pie('cBro',d.browsers);
  table('tOs',[['OS','name'],['Visitors','n']],d.os);
  table('tCtry',[['Country','name'],['Visitors','n']],d.countries);
  table('tClicks',[['Event','name',v=>LBL[v]||v],['Target / label','label'],['Count','n']],d.top_clicks);
  table('tRecent',[['Time','ts',v=>new Date(v*1000).toLocaleTimeString()],['Event','name'],['Page','path'],['Device','device'],['Country','country']],d.recent);
  $('csv').href='/api/export.csv?key='+encodeURIComponent(key);
}
$('days').onchange=load;$('site').onchange=load;load();setInterval(load,30000);
</script></body></html>"""


@app.route("/dashboard")
def dashboard():
    if not authed():
        return Response("Unauthorized. Use /dashboard?key=YOUR_DASHBOARD_KEY", 401)
    return Response(DASHBOARD_HTML, mimetype="text/html")


# ------------------------------------------------------- LocalSignal adapter ---
WEBSITE_EVENT_TYPES = {
    "page_view",
    "phone_click",
    "directions_click",
    "outbound_click",
}


def initialize_database(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS website_event_daily (
            client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
            event_date TEXT NOT NULL,
            event_type TEXT NOT NULL,
            page_path TEXT NOT NULL,
            event_count INTEGER NOT NULL DEFAULT 0 CHECK (event_count >= 0),
            PRIMARY KEY (client_id, event_date, event_type, page_path)
        )
        """
    )


def get_client_website_summary(connection, client_id, days):
    client = connection.execute(
        "SELECT website FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    if not client:
        return None

    end = datetime.now(timezone.utc).date()
    start_date = (end - timedelta(days=days - 1)).isoformat()
    end_date = end.isoformat()
    totals = connection.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN event_type = 'page_view'
                THEN event_count ELSE 0 END), 0) AS page_views,
            COALESCE(SUM(CASE WHEN event_type = 'phone_click'
                THEN event_count ELSE 0 END), 0) AS phone_clicks,
            COALESCE(SUM(CASE WHEN event_type = 'directions_click'
                THEN event_count ELSE 0 END), 0) AS directions_clicks,
            COALESCE(SUM(CASE WHEN event_type = 'outbound_click'
                THEN event_count ELSE 0 END), 0) AS outbound_clicks
        FROM website_event_daily
        WHERE client_id = ? AND event_date BETWEEN ? AND ?
        """,
        (client_id, start_date, end_date),
    ).fetchone()
    return {
        "tracking_available": bool(client["website"].strip()),
        "page_views": totals["page_views"],
        "phone_clicks": totals["phone_clicks"],
        "directions_clicks": totals["directions_clicks"],
        "outbound_clicks": totals["outbound_clicks"],
    }


def _origin_parts(value):
    try:
        parsed = urlparse(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def create_blueprint(database, require_admin):
    blueprint = Blueprint("website_analytics", __name__)

    @blueprint.post("/api/website-events")
    def collect_website_event():
        try:
            payload = json.loads(request.get_data(as_text=True))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return jsonify(error="Submit a valid website event."), 400
        if not isinstance(payload, dict):
            return jsonify(error="Submit a valid website event."), 400

        client_id = payload.get("client_id")
        event_type = payload.get("event_type")
        page_path = payload.get("page_path")
        if isinstance(client_id, bool) or not isinstance(client_id, int) or client_id < 1:
            return jsonify(error="Submit a valid client ID."), 400
        if not isinstance(event_type, str) or event_type not in WEBSITE_EVENT_TYPES:
            return jsonify(error="Submit a supported website event."), 400
        if not isinstance(page_path, str):
            return jsonify(error="Submit a valid page path."), 400

        try:
            parsed_path = urlparse(page_path)
        except ValueError:
            return jsonify(error="Submit a valid page path."), 400
        if parsed_path.scheme or parsed_path.netloc:
            return jsonify(error="Submit a page path, not a full URL."), 400
        page_path = parsed_path.path or "/"
        if not page_path.startswith("/") or len(page_path) > 500:
            return jsonify(error="Submit a valid page path."), 400

        request_origin = request.headers.get("Origin", "")
        try:
            parsed_origin = urlparse(request_origin)
        except ValueError:
            return jsonify(error="Website origin is not authorized."), 403
        if (
            parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            return jsonify(error="Website origin is not authorized."), 403
        with database() as connection:
            client = connection.execute(
                "SELECT website FROM clients WHERE id = ?", (client_id,)
            ).fetchone()
            if not client:
                return jsonify(error="Client not found."), 404
            configured_origin = _origin_parts(client["website"])
            if not configured_origin or _origin_parts(request_origin) != configured_origin:
                return jsonify(error="Website origin is not authorized."), 403

            event_date = datetime.now(timezone.utc).date().isoformat()
            connection.execute(
                """
                INSERT INTO website_event_daily
                    (client_id, event_date, event_type, page_path, event_count)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT (client_id, event_date, event_type, page_path)
                DO UPDATE SET event_count = event_count + 1
                """,
                (client_id, event_date, event_type, page_path),
            )

        response = Response(status=204)
        response.headers["Access-Control-Allow-Origin"] = request_origin
        response.headers["Vary"] = "Origin"
        return response

    @blueprint.get("/api/clients/<int:client_id>/website-analytics")
    @require_admin
    def client_website_analytics(client_id):
        days = request.args.get("days", default=30, type=int)
        if days not in {7, 30, 90}:
            return jsonify(error="Choose a 7, 30, or 90 day period."), 400

        with database() as connection:
            summary = get_client_website_summary(connection, client_id, days)
        if summary is None:
            return jsonify(error="Client not found."), 404
        return jsonify(summary)

    return blueprint


# ---------------------------------------------------------------- demo page ---
DEMO_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Demo Business</title>
<script async src="/tracker.js?site=demo"></script>
<style>body{font:16px system-ui;max-width:640px;margin:40px auto;padding:0 16px}a,button{margin:6px 8px 6px 0}</style></head>
<body><h1>Demo Dental Clinic</h1><p>Open the dashboard in another tab and click around.</p>
<a href="tel:+919999999999">Call us +91 99999 99999</a><br>
<a href="https://www.google.com/maps/place/Bengaluru" target="_blank">Get directions</a><br>
<a href="https://wa.me/919999999999" target="_blank">WhatsApp us</a><br>
<a href="mailto:hello@example.com">Email us</a><br>
<button data-track="book_appointment_click">Book appointment</button>
<form onsubmit="event.preventDefault()" id="contact"><input placeholder="Your name"><button>Send enquiry</button></form>
<p style="height:900px">Scroll down to test scroll depth...</p><p>The end.</p></body></html>"""


@app.route("/demo")
def demo():
    return Response(DEMO_HTML, mimetype="text/html")


@app.route("/")
def index():
    return Response("Analytics server running. See /demo and /dashboard?key=...", mimetype="text/plain")


if __name__ == "__main__":
    init_db()
    if DASH_KEY == "change-me":
        print("WARNING: set DASHBOARD_KEY and IP_SALT environment variables before going live.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
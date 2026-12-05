from __future__ import annotations
import json, os, threading
import urllib.error, urllib.parse, urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Form, Request
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, RedirectResponse
import uvicorn

from collector import run_collection
from refresh_coordinator import browser_refresh_lock

HERE = Path(__file__).resolve().parent
STATUS_FILE = HERE / "tpn_run_status.json"
load_dotenv(HERE/".env")

APP_VERSION = "v19.5-no-hanging-diagnostics"
app = FastAPI(title="TPN Dashboard Automation")

# Next Day stays at /; Scan Status is mounted at /scan-status.
# Dedicated Day remains a separate manual-upload dashboard, not mounted here.
from scan_status.server import app as scan_status_app, start_scheduler as start_scan_status_scheduler
app.mount("/scan-status", scan_status_app)

lock = threading.Lock()
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/London"))

def _default_status():
    return {
        "last_attempt": None,
        "last_success": None,
        "last_error": None,
        "running": False,
        "current_stage": "Idle",
    }

def _save_status():
    """Persist diagnostics so a process restart does not erase the last stage."""
    try:
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATUS_FILE)
    except Exception as exc:
        print(f"[status] Could not persist status: {exc}", flush=True)

def _load_status():
    st = _default_status()
    if not STATUS_FILE.exists():
        return st
    try:
        previous = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        if isinstance(previous, dict):
            st.update({k: previous.get(k) for k in st.keys() if k in previous})
            if previous.get("running"):
                previous_stage = previous.get("current_stage") or "Unknown stage"
                st["running"] = False
                st["current_stage"] = f"Service restarted after: {previous_stage}"
                if not previous.get("last_error"):
                    st["last_error"] = (
                        "Previous refresh ended because the service process restarted "
                        f"while at stage: {previous_stage}"
                    )
    except Exception as exc:
        st["last_error"] = f"Could not read previous status file: {exc}"
    return st

status = _load_status()
_save_status()

def _local_now():
    tz_name = os.getenv("TIMEZONE", "Europe/London")
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now().astimezone()

def _snapshot_payload():
    p = HERE / "data.js"
    if not p.exists():
        return None
    try:
        txt = p.read_text(encoding="utf-8")
        marker = "window.TPN_SNAPSHOT = "
        if not txt.startswith(marker):
            return None
        payload = txt[len(marker):].strip()
        if payload.endswith(";"):
            payload = payload[:-1]
        snap = json.loads(payload)
        return snap if isinstance(snap, dict) else None
    except Exception:
        return None

def _snapshot_is_fresh():
    """Fresh means generated today in the configured local timezone."""
    snap = _snapshot_payload()
    if not snap:
        return False
    generated_at = snap.get("generated_at")
    if not generated_at:
        return False
    try:
        dt = datetime.fromisoformat(str(generated_at))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_local_now().tzinfo)
        return dt.astimezone(_local_now().tzinfo).date() == _local_now().date()
    except Exception:
        return False

def _start_refresh_background(reason="automatic"):
    if status.get("running") or lock.locked():
        return False
    def worker():
        try:
            print(f"[refresh] Background refresh requested: {reason}", flush=True)
            do_refresh()
        except Exception as exc:
            # do_refresh records normal collector failures itself. This catches
            # anything unexpected outside that path without silently hiding it.
            print(
                f"[refresh] Background worker exited with "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
    threading.Thread(target=worker, daemon=True).start()
    return True

def do_refresh():
    if not lock.acquire(blocking=False):
        return {"ok": False, "message": "Refresh already running"}
    status["running"] = True
    status["current_stage"] = "Starting"
    status["last_attempt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _save_status()
    print(f"[refresh] Started at {status['last_attempt']}", flush=True)
    try:
        def update_stage(name):
            status["current_stage"] = name
            _save_status()
            print(f"[refresh] Stage: {name}", flush=True)
        update_stage('Waiting for shared browser refresh slot')
        with browser_refresh_lock:
            result = run_collection(stage_callback=update_stage)
        status["last_success"] = datetime.now().astimezone().isoformat(timespec="seconds")
        status["last_error"] = None
        status["current_stage"] = "Completed"
        _save_status()
        print(f"[refresh] Completed at {status['last_success']}", flush=True)
        return result
    except Exception as e:
        status["last_error"] = f"{type(e).__name__}: {e}"
        if status.get("current_stage") != "Failed":
            status["current_stage"] = "Failed"
        _save_status()
        print(f"[refresh] ERROR: {status['last_error']}", flush=True)
        raise
    finally:
        status["running"] = False
        _save_status()
        lock.release()


# Shared acknowledgement service backed directly by Upstash Redis.
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
ACK_HASH_KEY = "tpn:team:acknowledgements"
ACK_AUDIT_KEY = "tpn:team:acknowledgement:audit"

def _ack_json(payload, status_code=200):
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store, max-age=0"},
    )

def _clean_text(value, max_len):
    return str(value or "").strip()[:max_len]

def _safe_docket(value):
    docket = _clean_text(value, 80)
    if not docket:
        return None
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-")
    return docket if all(ch in allowed for ch in docket) else None

def _upstash(command):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        raise RuntimeError("Upstash Redis is not configured in Render")
    req = urllib.request.Request(
        UPSTASH_URL,
        data=json.dumps(command).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {UPSTASH_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "mcmurrays-tpn-dashboard/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Upstash HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"Upstash unavailable: {type(exc).__name__}") from exc

    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception as exc:
        raise RuntimeError("Invalid response from Upstash Redis") from exc
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    return payload.get("result") if isinstance(payload, dict) else None

@app.get("/api/acknowledgements")
def acknowledgement_list(docket: str | None = None, t: str | None = None):
    try:
        if docket:
            safe = _safe_docket(docket)
            if not safe:
                return _ack_json({"ok": False, "error": "Invalid docket."}, 400)
            raw = _upstash(["HGET", ACK_HASH_KEY, safe])
            record = json.loads(raw) if raw else None
            return _ack_json({"ok": True, "acknowledgement": record})

        raw = _upstash(["HGETALL", ACK_HASH_KEY]) or []
        acknowledgements = {}
        if isinstance(raw, list):
            for i in range(0, len(raw), 2):
                if i + 1 >= len(raw):
                    break
                try:
                    acknowledgements[str(raw[i])] = json.loads(raw[i + 1])
                except Exception:
                    continue
        return _ack_json({
            "ok": True,
            "acknowledgements": acknowledgements,
            "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
            "backend": "upstash",
        })
    except Exception as exc:
        print(f"[ack] GET failed: {type(exc).__name__}: {exc}", flush=True)
        return _ack_json({"ok": False, "error": f"Could not load acknowledgements: {exc}"}, 502)

@app.post("/api/acknowledgements")
async def acknowledgement_save(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _ack_json({"ok": False, "error": "Invalid JSON body."}, 400)
    if not isinstance(body, dict):
        return _ack_json({"ok": False, "error": "Invalid JSON body."}, 400)

    docket = _safe_docket(body.get("docket"))
    action = _clean_text(body.get("action"), 20).lower()
    user = _clean_text(body.get("user"), 80)
    note = _clean_text(body.get("note"), 500)

    if not docket:
        return _ack_json({"ok": False, "error": "A valid docket is required."}, 400)
    if action not in {"acknowledge", "unacknowledge"}:
        return _ack_json({"ok": False, "error": "Action must be acknowledge or unacknowledge."}, 400)
    if not user:
        return _ack_json({"ok": False, "error": "User name is required."}, 400)

    now = datetime.now(TZ).isoformat(timespec="seconds")
    record = {
        "docket": docket,
        "acknowledged": action == "acknowledge",
        "user": user,
        "time": now,
        "note": note,
    }

    try:
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        _upstash(["HSET", ACK_HASH_KEY, docket, encoded])
        audit = json.dumps({**record, "action": action}, ensure_ascii=False, separators=(",", ":"))
        _upstash(["LPUSH", ACK_AUDIT_KEY, audit])
        _upstash(["LTRIM", ACK_AUDIT_KEY, "0", "1999"])
        return _ack_json({"ok": True, "acknowledgement": record, "backend": "upstash"})
    except Exception as exc:
        print(f"[ack] POST failed: {type(exc).__name__}: {exc}", flush=True)
        return _ack_json({"ok": False, "error": f"Could not save acknowledgement: {exc}"}, 502)


@app.get("/")
def home():
    return FileResponse(HERE/"dashboard.html", media_type="text/html", headers={"Cache-Control": "no-store"})

@app.get("/dashboard.html")
def dashboard():
    return FileResponse(HERE/"dashboard.html", media_type="text/html", headers={"Cache-Control": "no-store"})

@app.get("/data.js")
def data_js():
    if not _snapshot_is_fresh():
        _start_refresh_background("stale or missing data requested")
        return JSONResponse(
            {
                "ok": False,
                "fresh": False,
                "message": "Refreshing latest TPN data. Stale repository snapshot is not being served.",
                "status": status,
                "data": _data_info(),
            },
            status_code=503,
            headers={"Cache-Control":"no-store, max-age=0"}
        )
    return FileResponse(
        HERE/"data.js",
        media_type="application/javascript",
        headers={"Cache-Control":"no-store, max-age=0"}
    )

def _memory_info():
    info = {}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                info["process_rss_mb"] = round(int(line.split()[1]) / 1024, 1)
                break
    except Exception:
        pass
    for name, key in (("/sys/fs/cgroup/memory.current", "container_current_mb"),
                      ("/sys/fs/cgroup/memory.max", "container_limit_mb")):
        try:
            value = Path(name).read_text().strip()
            if value != "max":
                info[key] = round(int(value) / 1024 / 1024, 1)
            else:
                info[key] = "max"
        except Exception:
            pass
    return info

def _data_info():
    p = HERE/"data.js"
    info = {"exists": p.exists()}
    if not p.exists():
        return info
    try:
        txt = p.read_text(encoding="utf-8")
        info["size_bytes"] = len(txt.encode("utf-8"))
        marker = "window.TPN_SNAPSHOT = "
        if txt.startswith(marker):
            payload = txt[len(marker):].strip()
            if payload.endswith(";"):
                payload = payload[:-1]
            snap = json.loads(payload)
            rows = snap.get("rows") if isinstance(snap, dict) else None
            info["source"] = snap.get("source") if isinstance(snap, dict) else None
            info["generated_at"] = snap.get("generated_at") if isinstance(snap, dict) else None
            info["rows"] = len(rows) if isinstance(rows, list) else None
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info

@app.get("/health")
def health():
    data_info = _data_info()
    data_info["fresh"] = _snapshot_is_fresh()
    return JSONResponse({
        "service":"tpn-dashboard",
        "version":APP_VERSION,
        "status":status,
        "memory":_memory_info(),
        "data":data_info
    })

@app.post("/refresh")
def refresh(x_refresh_token: str | None = Header(default=None)):
    expected = os.getenv("REFRESH_TOKEN")
    if not expected or x_refresh_token != expected:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    if status.get("running"):
        return JSONResponse({"ok": False, "message": "Refresh already running"}, status_code=409)

    def worker():
        try:
            do_refresh()
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"ok": True, "message": "Refresh started"})

def admin_page(message: str = "", ok: bool | None = None, show_screenshot: bool = False) -> str:
    if ok is True:
        banner = f'<div class="banner success">{message}</div>'
    elif ok is False:
        banner = f'<div class="banner error">{message}</div>'
    else:
        banner = ""

    screenshot_block = ""
    if show_screenshot:
        p = HERE/"tpn_failure.png"
        if p.exists():
            # The image is served through a short-lived page-local route that is only
            # revealed after the token has been validated by POST.
            import base64
            encoded = base64.b64encode(p.read_bytes()).decode("ascii")
            screenshot_block = f"""
            <h3>Last TPN Failure Screenshot</h3>
            <p class="small">This is exactly what the Playwright browser captured when the TPN run failed.</p>
            <img src="data:image/png;base64,{encoded}" alt="TPN failure screenshot"
                 style="max-width:100%;height:auto;border:1px solid #cbd5e1;border-radius:8px">
            """
        else:
            screenshot_block = """
            <h3>Last TPN Failure Screenshot</h3>
            <div class="banner error">No TPN failure screenshot is currently available.</div>
            """

    st = json.dumps(status, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TPN Manual Refresh</title>
<style>
body{{font-family:Arial,sans-serif;background:#f4f7fb;margin:0;padding:32px;color:#1f2937}}
.card{{max-width:900px;margin:0 auto;background:white;padding:28px;border-radius:14px;
box-shadow:0 4px 18px rgba(0,0,0,.08)}}
h1{{margin-top:0}}
label{{display:block;font-weight:700;margin-bottom:8px}}
input{{width:100%;box-sizing:border-box;padding:12px;border:1px solid #cbd5e1;border-radius:8px}}
button{{margin-top:14px;padding:12px 18px;border:0;border-radius:8px;background:#1f4e78;color:white;
font-weight:700;cursor:pointer}}
.banner{{padding:12px 14px;border-radius:8px;margin-bottom:16px}}
.success{{background:#e8f5e9}}
.error{{background:#fdecec}}
pre{{white-space:pre-wrap;background:#f8fafc;padding:12px;border-radius:8px;font-size:13px}}
.small{{font-size:13px;color:#64748b}}
hr{{border:0;border-top:1px solid #e2e8f0;margin:28px 0}}
</style>
</head>
<body>
<div class="card">
<h1>TPN Manual Refresh</h1>
<p>Enter the Render <strong>REFRESH_TOKEN</strong> and click the button below.</p>
{banner}

<form method="post" action="/admin-refresh">
<label for="token">Refresh token</label>
<input id="token" name="token" type="password" autocomplete="off" required>
<button type="submit">Run TPN Refresh Now</button>
</form>

<hr>

<form method="post" action="/admin-show-failure">
<label for="token2">Refresh token</label>
<input id="token2" name="token" type="password" autocomplete="off" required>
<button type="submit">Show Last TPN Failure Screenshot</button>
</form>

<p class="small">The token is submitted only to this service for validation and is not stored by this page.</p>

<h3>Current service status</h3>
<pre>{st}</pre>

{screenshot_block}

<p><a href="/health">Open health check</a> · <a href="/">Open dashboard</a></p>
</div>
</body>
</html>"""

@app.get("/admin-refresh", response_class=HTMLResponse)
def admin_refresh_page():
    return HTMLResponse(admin_page())

@app.post("/admin-refresh", response_class=HTMLResponse)
def admin_refresh_run(token: str = Form(...)):
    expected = os.getenv("REFRESH_TOKEN")
    if not expected or token != expected:
        return HTMLResponse(admin_page("Invalid refresh token.", False), status_code=401)

    if status.get("running"):
        return HTMLResponse(admin_page("A TPN refresh is already running. Check /health for progress.", False), status_code=409)

    def worker():
        try:
            do_refresh()
        except Exception:
            # Error details are already captured in shared status by do_refresh().
            pass

    threading.Thread(target=worker, daemon=True).start()
    return HTMLResponse(
        admin_page(
            "TPN refresh started in the background. Open the health check to follow current_stage.",
            True
        )
    )

@app.post("/admin-show-failure", response_class=HTMLResponse)
def admin_show_failure(token: str = Form(...)):
    expected = os.getenv("REFRESH_TOKEN")
    if not expected or token != expected:
        return HTMLResponse(admin_page("Invalid refresh token.", False), status_code=401)
    p = HERE/"tpn_failure.png"
    if not p.exists():
        return HTMLResponse(admin_page("No TPN failure screenshot is currently available.", False), status_code=404)
    return HTMLResponse(admin_page("Showing the last captured TPN failure screenshot below.", True, True))

@app.get("/failure-screenshot")
def failure_screenshot(x_refresh_token: str | None = Header(default=None)):
    expected = os.getenv("REFRESH_TOKEN")
    if not expected or x_refresh_token != expected:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    p = HERE/"tpn_failure.png"
    if not p.exists():
        raise HTTPException(status_code=404, detail="No failure screenshot available")
    return FileResponse(p, media_type="image/png")

scheduler = None

def start_scheduler():
    global scheduler
    if scheduler is not None:
        return
    if os.getenv("ENABLE_SCHEDULER","true").lower() != "true":
        return

    tz = os.getenv("TIMEZONE","Europe/London")
    hours = os.getenv("REFRESH_HOURS","7-17").strip()

    scheduler = BackgroundScheduler(timezone=tz)
    scheduler.add_job(
        do_refresh,
        "cron",
        day_of_week="mon-fri",
        hour=hours,
        minute=0,
        second=0,
        id="tpn_refresh",
        max_instances=1,
        coalesce=True
    )
    # Wake the free service shortly before its own :10 manifest job.
    def wake_palletways():
        try:
            with urllib.request.urlopen("https://scan-statuss.onrender.com/palletways-ready", timeout=90):
                print("[palletways-wake] Service reachable", flush=True)
        except OSError as error:
            print(f"[palletways-wake] Request failed: {error}", flush=True)

    scheduler.add_job(
        wake_palletways, "cron", day_of_week="mon-fri", hour="8-18",
        minute=8, id="palletways_wake", max_instances=1, coalesce=True,
        misfire_grace_time=60,
    )
    scheduler.start()

@app.on_event("startup")
def startup_tasks():
    start_scheduler()
    start_scan_status_scheduler()
    if not _snapshot_is_fresh():
        _start_refresh_background("service startup found stale or missing snapshot")

if __name__ == "__main__":
    port = int(os.getenv("PORT","8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)

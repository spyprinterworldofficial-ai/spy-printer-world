"""The worker must not hammer Supabase while idle (that used up the free plan), yet react instantly to new jobs.
A fake Supabase Realtime server pushes job changes. Run: python3 tests/test_quiet_polling.py"""
import json, os, sys, threading, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.update(SUPABASE_URL="http://127.0.0.1:1", SUPABASE_SERVICE_ROLE_KEY="eyJfake.jwt.key", PRINTER_ID="p-123",
                  CUPS_PRINTER_NAME="q", IDLE_POLL_SECONDS="2", FALLBACK_POLL_SECONDS="0.5")
import supabase as _sb
_sb.create_client = lambda *a, **k: types.SimpleNamespace()
from websockets.sync.server import serve
import print_worker as W
import realtime_wake

ok = bad = 0
def check(n, c):
    global ok, bad; ok += bool(c); bad += (not c); print(("PASS " if c else "FAIL ") + n)

# ---------------- fake Supabase Realtime (Phoenix protocol) ----------------
srv_state = {"joins": [], "clients": [], "refuse": False, "heartbeats": 0}
def handler(ws):
    ws.socket.settimeout(None)  # like Supabase: an idle client is fine (the worker's global 15 s default applies here too)
    try:
        _handle(ws)
    except Exception:
        pass  # connections the test drops on purpose
def _handle(ws):
    for raw in ws:
        m = json.loads(raw)
        if m["event"] == "phx_join":
            srv_state["joins"].append(m)
            status = "error" if srv_state["refuse"] else "ok"
            ws.send(json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"], "payload": {"status": status, "response": {}}}))
            if status == "ok":
                srv_state["clients"].append(ws)
        elif m["event"] == "heartbeat":
            srv_state["heartbeats"] += 1
server = serve(handler, "127.0.0.1", 0)
port = server.socket.getsockname()[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
def push(status):
    for ws in list(srv_state["clients"]):
        try:
            ws.send(json.dumps({"topic": "x", "event": "postgres_changes",
                                "payload": {"data": {"type": "UPDATE", "table": "print_jobs", "record": {"status": status}}}}))
        except Exception:
            pass

# ---------------- the watcher ----------------
got = []
w = realtime_wake.JobWatcher(f"http://127.0.0.1:{port}", "eyJfake.jwt.key", "p-123", got.append, log=lambda *a: None).start()
for _ in range(50):
    if w.connected: break
    time.sleep(0.1)
j = srv_state["joins"][0]["payload"] if srv_state["joins"] else {}
pc = (j.get("config") or {}).get("postgres_changes") or [{}]
check("connects and subscribes to this printer's jobs only", w.connected and pc[0].get("table") == "print_jobs"
      and pc[0].get("filter") == "printer_id=eq.p-123" and j.get("access_token") == "eyJfake.jwt.key")
check("on connect it asks the worker to check everything once", None in got)
got.clear(); push("PAID"); time.sleep(0.3)
check("a paid job reaches the worker at once", got == ["PAID"])

# ---------------- the loops ----------------
calls = {"count": [], "print": []}
W.fetch_counting_jobs = lambda: calls["count"].append(time.time()) or []
W.fetch_next_job = lambda: calls["print"].append(time.time()) or None
W.hb.update(write_ok=True, printer_ok=True)
W.watcher = w
w.on_change = lambda st: (got.append(st), W.on_job_change(st))  # as main_loop wires it
W.count_wake.clear(); W.print_wake.clear()
threading.Thread(target=W.counting_dispatch_loop, daemon=True).start()
threading.Thread(target=W.print_loop, daemon=True).start()
time.sleep(0.3)
c0, p0 = len(calls["count"]), len(calls["print"])
time.sleep(4.2)  # idle with Realtime connected: one check per IDLE_POLL_SECONDS (2 s here, 30 s for real)
c1, p1 = len(calls["count"]) - c0, len(calls["print"]) - p0
check(f"idle: only the safety check ({c1} upload checks, {p1} payment checks in 4 s; was ~3 and ~4 before)", c1 <= 3 and p1 <= 3)
t = time.time(); push("COUNTING"); time.sleep(0.4)
check("new upload: checked within a fraction of a second", any(x > t for x in calls["count"]) and min(x for x in calls["count"] if x > t) - t < 0.3)
t = time.time(); push("PAID"); time.sleep(0.4)
check("payment: checked within a fraction of a second", any(x > t for x in calls["print"]) and min(x for x in calls["print"] if x > t) - t < 0.3)
n = len(calls["print"]); push("READY"); push("COMPLETED"); time.sleep(0.4)
check("unrelated changes (READY, COMPLETED) don't trigger checks", len(calls["print"]) == n)

# busy: a job came back -> keep polling fast until the queue is empty
seq = [{"id": "j"}, {"id": "j"}, None]
W.fetch_next_job = lambda: calls["print"].append(time.time()) or (seq.pop(0) if seq else None)
W.process_job = lambda job: None
n = len(calls["print"]); push("PAID"); time.sleep(2.6)
check("while jobs are queued it keeps checking every second", len(calls["print"]) - n >= 3)

# Realtime connected but silent (e.g. the table isn't published): the safety check finds an unannounced upload
W.run_counting_job = lambda job, *a, **k: None
sneak = [[{"id": "unannounced-1", "file_type": "PDF"}]]  # returned once, then nothing
W.fetch_counting_jobs = lambda: calls["count"].append(time.time()) or (sneak.pop() if sneak else [])
time.sleep(2.6)  # one idle safety check (2 s here)
check("a job Realtime didn't announce: worker stops relying on Realtime", w.connected and w.trusted is False)
time.sleep(0.6)
n = len(calls["count"]); time.sleep(2.0)
check(f"... and checks every few seconds instead ({len(calls['count']) - n} checks in 2 s)", len(calls["count"]) - n >= 3)
push("COUNTING"); time.sleep(0.4)
check("as soon as Realtime announces a change again, it is trusted again", w.trusted is True)
time.sleep(0.5)
n = len(calls["count"]); time.sleep(3.0)
check(f"... and goes back to quiet polling ({len(calls['count']) - n} checks in 3 s)", len(calls["count"]) - n <= 2)

# Realtime lost -> fall back to frequent checks (nothing missed)
srv_state["refuse"] = True
for ws in list(srv_state["clients"]):
    ws.close()
srv_state["clients"].clear()
time.sleep(1.0)
n = len(calls["count"]); time.sleep(2.0)
check(f"Realtime down: falls back to checking every few seconds ({len(calls['count']) - n} checks in 2 s)", not w.connected and len(calls["count"]) - n >= 3)
srv_state["refuse"] = False
for _ in range(80):
    if w.connected: break
    time.sleep(0.1)
check("reconnects by itself", w.connected)
joins = len(srv_state["joins"]); time.sleep(20)  # Supabase sends nothing while idle; the worker's 15 s socket default must not drop it
check("an idle connection stays up (no reconnects in 20 s of silence)", w.connected and len(srv_state["joins"]) == joins)

# requests per printer per day at the real settings, idle
hb, idle = 86400 / 15, 86400 / 30
print(f"     idle requests/day per printer: ~{hb + 2 * idle + idle:,.0f} (heartbeat {hb:,.0f}, upload checks {2 * idle:,.0f}, payment checks {idle:,.0f}); before: ~218,000")
print(f"\n{ok} passed, {bad} failed"); sys.exit(1 if bad else 0)

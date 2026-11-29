"""Remote update ("Update all printers"): real git repos (a GitHub stand-in + a Pi clone), a fake database, and the
real update_guard.sh. Run: python3 tests/test_remote_update.py"""
import json, os, subprocess, sys, tempfile, threading, time
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import remote_update
import realtime_wake

ok = bad = 0
def check(n, c):
    global ok, bad; ok += bool(c); bad += (not c); print(("PASS " if c else "FAIL ") + n)

# ---------------- fake Supabase table API (just what the updater uses) ----------------
class Q:
    def __init__(self, db, t): self.db, self.t, self.f, self.op, self.v = db, t, [], "select", None
    def select(self, *_): return self
    def update(self, v): self.op, self.v = "update", v; return self
    def eq(self, k, v): self.f.append(lambda r: r.get(k) == v); return self
    def in_(self, k, vs): self.f.append(lambda r: r.get(k) in vs); return self
    def gte(self, k, v): self.f.append(lambda r: (r.get(k) or "") >= v); return self
    def order(self, *_ , **__): return self
    def execute(self):
        rows = [r for r in self.db.rows[self.t] if all(f(r) for f in self.f)]
        if self.op == "update":
            for r in rows: r.update(self.v)
        return type("R", (), {"data": [dict(r) for r in rows]})
class DB:
    def __init__(self): self.rows = {"printer_updates": [], "printers": [{"id": "p1"}]}
    def table(self, t): return Q(self, t)
    def request(self):
        rid = len(self.rows["printer_updates"]) + 1
        self.rows["printer_updates"].append({"id": rid, "printer_id": "p1", "status": "requested", "requested_at": remote_update._now()})
        return rid
    def get(self, rid): return next(r for r in self.rows["printer_updates"] if r["id"] == rid)

# ---------------- repos ----------------
tmp = Path(tempfile.mkdtemp())
def sh(*a, cwd=None): return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()
origin, dev, pi = tmp / "origin.git", tmp / "dev", tmp / "pi"
sh("git", "init", "-q", "--bare", "-b", "main", str(origin))
sh("git", "clone", "-q", str(origin), str(dev))
for d in (dev,):
    sh("git", "config", "user.email", "t@t", cwd=d); sh("git", "config", "user.name", "t", cwd=d)
WORKER_OK = 'import sys\nif "--selftest" in sys.argv: sys.exit(0)\n'
WORKER_BAD = 'import sys\nraise SystemExit("boom: missing setting")\n'
def commit(files, msg):
    for name, text in files.items():
        p = dev / "pi" / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
    sh("git", "add", "-A", cwd=dev); sh("git", "commit", "-qm", msg, cwd=dev); sh("git", "push", "-q", "origin", "HEAD:main", cwd=dev)
    return sh("git", "rev-parse", "HEAD", cwd=dev)
v1 = commit({"print_worker.py": WORKER_OK, "requirements.txt": "requests\n", "update_guard.sh": (HERE.parent / "update_guard.sh").read_text()}, "v1")
sh("git", "clone", "-q", str(origin), str(pi))
pidir = pi / "pi"
head = lambda: sh("git", "rev-parse", "HEAD", cwd=pi)
marker = tmp / "marker"

# python stand-in: records "pip install", runs the real interpreter otherwise
calls = []
fakepy = tmp / "py.sh"
fakepy.write_text(f'#!/bin/bash\necho "$@" >> {tmp}/py.log\nif [ "$1" = "-m" ] && [ "$2" = "pip" ]; then exit ${{PIP_EXIT:-0}}; fi\nexec {sys.executable} "$@"\n')
fakepy.chmod(0o755)

def updater(db, idle=lambda: True, healthy=lambda: True):
    restarted = []
    u = remote_update.Updater(lambda: db, "p1", idle=idle, healthy=healthy, log=lambda *a: None,
                              restart=lambda: restarted.append(True), python=str(fakepy), pi_dir=pidir, marker=marker)
    return u, restarted

# 1. nothing new
db = DB(); u, restarted = updater(db)
rid = db.request(); u.check()
check("nothing new on GitHub -> 'up to date', no restart", db.get(rid)["status"] == "up_to_date" and not restarted and head() == v1)

# 2. a real update, while a print is running
v2 = commit({"print_worker.py": WORKER_OK + "# v2\n"}, "v2")
busy = {"on": True}
db = DB(); u, restarted = updater(db, idle=lambda: not busy["on"])
rid = db.request()
th = threading.Thread(target=u.check); th.start(); time.sleep(1.5)
check("while a print runs: new code fetched and tested, worker paused, not restarted yet",
      u.pausing and not restarted and head() == v2 and "waiting for the current print" in (db.get(rid).get("message") or ""))
busy["on"] = False; th.join(10)
r = db.get(rid)
check("print finished -> restarts with the new version", restarted and r["status"] == "restarting" and r["from_version"].split()[0] == v1[:7]
      and r["to_version"].split()[0] == v2[:7] and f"old={v1}" in marker.read_text())
# the new worker starts
db2 = db; u2, _ = updater(db2)
u2._after_restart()
r = db.get(rid)
check("new worker reports 'done' + its version, clears the marker", r["status"] == "done" and r["to_version"].startswith(v2[:7])
      and not marker.exists() and db.rows["printers"][0]["code_version"].startswith(v2[:7]))

# 3. new code fails its start-up test -> back to the old commit, printing never stopped
v3 = commit({"print_worker.py": WORKER_BAD}, "v3 broken")
db = DB(); u, restarted = updater(db); rid = db.request(); u.check()
r = db.get(rid)
check("broken new version: stays on the working version, reports why", r["status"] == "failed" and head() == v2 and not restarted
      and "boom" in r["message"] and not u.pausing)
v4 = commit({"print_worker.py": WORKER_OK + "# v4\n"}, "v4 fixed")

# 4. requirements changed -> pip install; pip failure -> back to old
commit({"requirements.txt": "requests\nnewlib\n"}, "v5 needs a package")
os.environ["PIP_EXIT"] = "1"
db = DB(); u, restarted = updater(db); rid = db.request(); u.check()
check("pip install fails -> stays on the working version", db.get(rid)["status"] == "failed" and "pip" in db.get(rid)["message"] and head() == v2)
os.environ["PIP_EXIT"] = "0"
db = DB(); u, restarted = updater(db); rid = db.request(); u.check()
log = (tmp / "py.log").read_text()
check("requirements changed -> packages installed, then updated", db.get(rid)["status"] == "restarting" and "-m pip install" in log and restarted)
v5 = head(); marker.unlink(missing_ok=True)

# 5. Pi has its own edits to a file the update changes -> refuses, nothing changed
(pidir / "print_worker.py").write_text(WORKER_OK + "# edited on the Pi\n")
commit({"print_worker.py": WORKER_OK + "# v6\n"}, "v6")
db = DB(); u, restarted = updater(db); rid = db.request(); u.check()
check("local edits on the Pi -> refuses with a clear message", db.get(rid)["status"] == "failed" and "own changes" in db.get(rid)["message"]
      and head() == v5 and not restarted)
sh("git", "checkout", "--", ".", cwd=pi)

# 6. several requests at once -> one update
db = DB(); u, restarted = updater(db); a, b = db.request(), db.request(); u.check()
check("pressed twice -> one update, the extra request closed", db.get(a)["status"] == "up_to_date" and db.get(b)["status"] == "restarting")
v6 = head(); marker.unlink(missing_ok=True)

# 7. GitHub unreachable
sh("git", "remote", "set-url", "origin", str(tmp / "nowhere.git"), cwd=pi)
db = DB(); u, restarted = updater(db); rid = db.request(); u.check()
check("no internet / GitHub down -> 'couldn't download', unchanged", db.get(rid)["status"] == "failed" and "download" in db.get(rid)["message"] and head() == v6)
sh("git", "remote", "set-url", "origin", str(origin), cwd=pi)

# 8. new version can't even start -> update_guard.sh puts the old one back after 3 tries; the old one reports it
commit({"print_worker.py": WORKER_OK + "# v7\n"}, "v7")
db = DB(); u, restarted = updater(db, healthy=lambda: False); rid = db.request(); u.check()
v7 = head()
env = {**os.environ, "SPY_UPDATE_MARKER": str(marker)}
guard = lambda: subprocess.run(["bash", str(pidir / "update_guard.sh")], env=env, capture_output=True, text=True)
for _ in range(3): guard()
check("guard: first 3 failed starts keep the new version", head() == v7 and "attempts=3" in marker.read_text())
out = guard().stdout
check("guard: 4th start -> back to the previous version", head() == v6 and "rolledback=1" in marker.read_text() and "went back" in out)
u3, _ = updater(db); u3._after_restart()
check("old version reports the failed update and clears the marker", db.get(rid)["status"] == "failed" and "went back" in db.get(rid)["message"] and not marker.exists())
check("normal start without an update: guard does nothing", guard().returncode == 0 and head() == v6)

# 9. power cut mid-update
db = DB(); db.rows["printer_updates"].append({"id": 9, "printer_id": "p1", "status": "updating"})
u, _ = updater(db); u._after_restart()
check("update interrupted by a reboot -> marked failed, can be pressed again", db.get(9)["status"] == "failed" and "Interrupted" in db.get(9)["message"])

# 10. Realtime: requests arrive on their own channel; a missing table never breaks job delivery
from websockets.sync.server import serve
state = {"joins": [], "ws": None, "refuse_updates": False}
def handler(ws):
    ws.socket.settimeout(None)
    try:
        for raw in ws:
            m = json.loads(raw)
            if m["event"] == "phx_join":
                state["joins"].append(m); state["ws"] = ws
                bad_ = state["refuse_updates"] and "updates" in m["topic"]
                ws.send(json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"],
                                    "payload": {"status": "error" if bad_ else "ok", "response": {"reason": "no such table"} if bad_ else {}}}))
    except Exception:
        pass
srv = serve(handler, "127.0.0.1", 0); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.socket.getsockname()[1]
pokes, jobs, logs = [], [], []
w = realtime_wake.JobWatcher(f"http://127.0.0.1:{port}", "eyJk", "p1", jobs.append, log=logs.append, on_update=lambda: pokes.append(1)).start()
for _ in range(50):
    if len(state["joins"]) >= 2: break
    time.sleep(0.1)
up = next((j for j in state["joins"] if "updates" in j["topic"]), None)
check("subscribes to this printer's update requests on a separate channel",
      up and up["payload"]["config"]["postgres_changes"][0]["table"] == "printer_updates"
      and up["payload"]["config"]["postgres_changes"][0]["filter"] == "printer_id=eq.p1")
n0 = len(pokes)
state["ws"].send(json.dumps({"topic": up["topic"], "event": "postgres_changes", "payload": {"data": {"table": "printer_updates"}}}))
time.sleep(0.3)
check("an update request reaches the updater at once (and isn't taken for a job)", len(pokes) == n0 + 1 and jobs == [None])
srv.shutdown()
state.update(joins=[], refuse_updates=True)
srv = serve(handler, "127.0.0.1", 0); threading.Thread(target=srv.serve_forever, daemon=True).start()
jobs2, logs2 = [], []
w2 = realtime_wake.JobWatcher(f"http://127.0.0.1:{srv.socket.getsockname()[1]}", "eyJk", "p1", jobs2.append, log=logs2.append, on_update=lambda: None).start()
time.sleep(1)
jt = next(j for j in state["joins"] if "jobs" in j["topic"])
state["ws"].send(json.dumps({"topic": jt["topic"], "event": "postgres_changes", "payload": {"data": {"record": {"status": "PAID"}}}}))
time.sleep(0.3)
check("SQL not run yet: update channel refused, jobs still arrive, one clear log line",
      w2.connected and "PAID" in jobs2 and sum("remote-update SQL" in l for l in logs2) == 1)

print(f"\n{ok} passed, {bad} failed")
sys.exit(1 if bad else 0)

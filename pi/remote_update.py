"""Remote update: the admin app's "Update all printers" button, without SSH.

The admin app adds a row to `printer_updates` for each printer. This Pi hears it through Realtime (or a check every
5 min), then:
  1. git fetch. Nothing new -> "up to date".
  2. Fast-forwards to the new commit, installs requirements.txt if it changed, and starts the new code once with
     --selftest. Any failure here -> goes back to the old commit and reports "failed". Printing never stopped.
  3. Stops taking new jobs, waits until the current print / file check is finished, then exits. systemd starts the
     new version.
  4. The new version reports "done" once it is talking to Supabase. If it can't start at all, update_guard.sh
     (systemd ExecStartPre) puts the old commit back after 3 tries, and the old version reports "failed".
"""
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PI_DIR = Path(__file__).resolve().parent
MARKER = Path(os.environ.get("SPY_UPDATE_MARKER", Path.home() / ".spy-update"))  # same path as update_guard.sh
CHECK_EVERY = int(os.environ.get("UPDATE_CHECK_SECONDS", "300"))


def _now():
    return datetime.now(timezone.utc).isoformat()


class Updater:
    def __init__(self, new_client, printer_id: str, idle, healthy, log=print, restart=None, python=sys.executable,
                 pi_dir: Path = PI_DIR, marker: Path = MARKER):
        self.new_client, self.printer_id, self.log = new_client, printer_id, log
        self.pi_dir, self.marker = Path(pi_dir), Path(marker)
        self.idle, self.healthy = idle, healthy          # idle(): no print / check running; healthy(): Supabase reachable
        self.restart = restart or (lambda: os._exit(3))  # systemd (Restart=always) starts the new code
        self.python = python
        self.pausing = False                             # worker loops: don't start new jobs
        self._wake = threading.Event()
        self._db = None

    # ---------------------------------------------------------------- helpers
    @property
    def db(self):
        if self._db is None:
            self._db = self.new_client()  # own client: the Supabase client isn't thread-safe
        return self._db

    def git(self, *args, timeout=60):
        r = subprocess.run(["git", *args], cwd=self.pi_dir, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else f"git {args[0]} failed")
        return r.stdout.strip()

    def version(self):
        try:
            return self.git("log", "-1", "--format=%h %cs")  # "a1b2c3d 2026-11-29"
        except Exception:
            return "unknown"

    def _set(self, rid, **fields):
        try:
            self.db.table("printer_updates").update(fields).eq("id", rid).execute()
        except Exception as e:
            self.log(f"[update] could not report ({e})")

    def _report_version(self):
        try:
            self.db.table("printers").update({"code_version": self.version(), "code_updated_at": _now()}).eq("id", self.printer_id).execute()
        except Exception as e:
            self.log(f"[update] could not save code version (run the remote-update SQL?) — {e}")

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        threading.Thread(target=self._run, daemon=True, name="remote-update").start()
        return self

    def poke(self):
        """Realtime: a new update request for this printer (or reconnected: check)."""
        self._wake.set()

    def _run(self):
        try:
            self._after_restart()
        except Exception as e:
            self.log(f"[update] startup report failed: {e}")
        while True:
            try:
                self.check()
            except Exception as e:
                self.log(f"[update] check failed: {e}")
            self._wake.wait(CHECK_EVERY)
            self._wake.clear()

    def _after_restart(self):
        """Finish the report of an update that restarted this worker, and tidy up interrupted ones."""
        state = self._read_marker()
        if state:
            rid = int(state.get("request", 0) or 0)
            if state.get("rolledback") == "1":
                self.log(f"[update] the new version didn't start; went back to {state.get('old')}")
                self._set(rid, status="failed", finished_at=_now(), to_version=self.version(),
                          message="The new version didn't start on this printer, so it went back to the previous version. Check the Pi's log.")
                self.marker.unlink(missing_ok=True)
            else:
                deadline = time.time() + 180
                while not self.healthy() and time.time() < deadline:
                    time.sleep(2)
                if self.healthy():
                    v = self.version()
                    self.log(f"[update] running the new version {v}")
                    self._set(rid, status="done", finished_at=_now(), to_version=v, message=f"Updated to {v}")
                    self.marker.unlink(missing_ok=True)
                # not healthy: leave the marker; update_guard.sh counts the attempts
        self._report_version()
        # an update cut short (power cut, crash) never finishes by itself
        try:
            self.db.table("printer_updates").update({"status": "failed", "finished_at": _now(),
                "message": "Interrupted (the Pi restarted during the update). Press update again."}) \
                .eq("printer_id", self.printer_id).in_("status", ["updating", "restarting"]).execute()
        except Exception:
            pass

    def check(self):
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        rows = self.db.table("printer_updates").select("id").eq("printer_id", self.printer_id).eq("status", "requested") \
            .gte("requested_at", since).order("id").execute().data or []
        if not rows:
            return
        *older, rid = [r["id"] for r in rows]  # newest wins
        for o in older:  # pressed several times: one update covers them all
            self._set(o, status="up_to_date", finished_at=_now(), message="Covered by a newer request")
        claimed = self.db.table("printer_updates").update({"status": "updating", "started_at": _now(), "from_version": self.version()}) \
            .eq("id", rid).eq("status", "requested").execute().data
        if claimed:
            self.update(rid)

    # ---------------------------------------------------------------- the update
    def update(self, rid):
        old = self.git("rev-parse", "HEAD")
        self.log(f"[update] request {rid}: fetching from GitHub")
        try:
            self.git("fetch", "--quiet", timeout=180)
            new = self.git("rev-parse", "@{u}")
        except Exception as e:
            return self._set(rid, status="failed", finished_at=_now(), message=f"Couldn't download from GitHub: {e}")
        if new == old or self._is_ancestor(new, old):
            self.log("[update] already up to date")
            return self._set(rid, status="up_to_date", finished_at=_now(), to_version=self.version(), message="Already up to date")
        try:
            self.git("merge", "--ff-only", "@{u}")
        except Exception as e:
            return self._set(rid, status="failed", finished_at=_now(),
                             message=f"This Pi has its own changes, so it can't update by itself (update it once by hand): {e}")
        try:
            changed = self.git("diff", "--name-only", old, "HEAD").splitlines()
            req = (self.pi_dir / "requirements.txt").relative_to(Path(self.git("rev-parse", "--show-toplevel"))).as_posix()
            if req in changed:
                self._set(rid, message="Installing new Python packages")
                r = subprocess.run([self.python, "-m", "pip", "install", "-q", "-r", "requirements.txt"], cwd=self.pi_dir,
                                   capture_output=True, text=True, timeout=900)
                if r.returncode != 0:
                    raise RuntimeError("pip install failed: " + (r.stderr.strip().splitlines() or ["?"])[-1])
            r = subprocess.run([self.python, "print_worker.py", "--selftest"], cwd=self.pi_dir, capture_output=True, text=True, timeout=240)
            if r.returncode != 0:
                raise RuntimeError("the new version failed its start-up test: " + ((r.stderr or r.stdout).strip().splitlines() or ["?"])[-1])
        except Exception as e:
            self.git("reset", "--hard", old)
            self.log(f"[update] failed, stayed on the old version: {e}")
            return self._set(rid, status="failed", finished_at=_now(), to_version=self.version(), message=str(e)[:500])

        newv = self.version()
        self.pausing = True  # no new prints / checks; finish what's running
        self.log(f"[update] {newv} ready — restarting as soon as the current job is finished")
        waited = 0
        while not self.idle():
            if waited % 60 == 0:
                self._set(rid, message=f"Ready ({newv}); waiting for the current print to finish")
            time.sleep(1)
            waited += 1
        self.marker.write_text(f"request={rid}\nold={old}\nnew={self.git('rev-parse', 'HEAD')}\nattempts=0\n")
        self._set(rid, status="restarting", to_version=newv, message=f"Restarting with {newv}")
        self.log("[update] restarting the worker")
        self.restart()

    def _is_ancestor(self, a, b):
        """True if commit a is already contained in b (this Pi is ahead of GitHub: nothing to do)."""
        r = subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=self.pi_dir, capture_output=True)
        return r.returncode == 0

    def _read_marker(self):
        try:
            return dict(l.split("=", 1) for l in self.marker.read_text().splitlines() if "=" in l)
        except FileNotFoundError:
            return None

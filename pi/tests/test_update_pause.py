"""While a remote update waits to restart, the worker finishes running jobs and starts no new ones; it counts running
jobs correctly. Run: python3 tests/test_update_pause.py"""
import os, sys, threading, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.update(SUPABASE_URL="http://127.0.0.1:1", SUPABASE_SERVICE_ROLE_KEY="eyJfake", PRINTER_ID="p1", CUPS_PRINTER_NAME="q",
                  FALLBACK_POLL_SECONDS="0.2", PRINT_POLL_SECONDS="0.2", COUNT_POLL_SECONDS="0.2")
import supabase as _sb
_sb.create_client = lambda *a, **k: types.SimpleNamespace()
import print_worker as W

ok = bad = 0
def check(n, c):
    global ok, bad; ok += bool(c); bad += (not c); print(("PASS " if c else "FAIL ") + n)

seen = {"print": 0, "count": 0, "active_in_print": None, "active_in_count": None}
paid = [{"id": "j1"}]
def fake_process(job):
    seen["active_in_print"] = W._active; time.sleep(0.5)
def fake_counting(job):
    seen["active_in_count"] = W._active; time.sleep(0.5)
W.fetch_next_job = lambda: (seen.__setitem__("print", seen["print"] + 1), paid.pop() if paid else None)[1]
counting = [{"id": "c1"}]
W.fetch_counting_jobs = lambda: (seen.__setitem__("count", seen["count"] + 1), [counting.pop()] if counting else [])[1]
W.process_job = fake_process
W.process_counting_job = fake_counting
W.supabase.borrow = lambda: None; W.supabase.give_back = lambda: None
W.hb.update(write_ok=True, printer_ok=True)
W.updater = types.SimpleNamespace(pausing=True)
threading.Thread(target=W.print_loop, daemon=True).start()
threading.Thread(target=W.counting_dispatch_loop, daemon=True).start()
time.sleep(1)
check("update waiting: no new prints or file checks are started", seen["print"] == 0 and seen["count"] == 0 and W._active == 0)
W.updater.pausing = False
time.sleep(0.25)
check("a print and a file check running are both counted", W._active == 2 and seen["active_in_print"] >= 1 and seen["active_in_count"] >= 1)
time.sleep(1)
check("when they finish the count is back to 0 (the update may restart now)", W._active == 0)
print(f"\n{ok} passed, {bad} failed")
sys.exit(1 if bad else 0)

"""Supabase Realtime: Supabase TELLS this Pi the moment one of its jobs is uploaded or paid.

Without this the worker asked the database 2-3 times a second, around the clock ("any new job?" — "no"). That
was ~200,000 requests per printer per day and used up the free plan's egress and log quota. With it, the worker
only asks often while something is happening, plus one safety check every 30 s.
If the connection fails, the worker simply goes back to checking every few seconds.
"""
import json
import threading
import time

from websockets.sync.client import connect


class JobWatcher:
    def __init__(self, url: str, key: str, printer_id: str, on_change, log=print, on_update=None):
        self.url, self.key, self.printer_id = url, key, printer_id
        self.on_change, self.log = on_change, log  # on_change(status or None): None = "check everything"
        self.on_update = on_update  # "update this printer" requests from the admin app (own channel, optional)
        self._update_warned = False
        self.connected = False
        # Connected isn't enough: the worker only relies on Realtime (and checks rarely) while it is actually
        # announcing job changes. The worker sets this False when it finds a job Realtime didn't announce.
        self.trusted = True

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def _run(self):
        backoff = 2
        while True:
            try:
                self._session()
                backoff = 2
            except Exception as e:
                if self.connected:
                    self.log(f"[realtime] disconnected ({type(e).__name__}: {e}) — checking every few seconds meanwhile")
                elif backoff == 2:
                    self.log(f"[realtime] can't connect ({type(e).__name__}: {e}) — checking every few seconds meanwhile")
            self.connected = False
            self.on_change(None)  # don't miss anything that happened while disconnected
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _session(self):
        base = self.url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
        with connect(f"{base}/realtime/v1/websocket?apikey={self.key}&vsn=1.0.0",
                     open_timeout=10, close_timeout=2) as ws:
            # The worker sets a global 15 s socket timeout (so downloads can't hang). Supabase sends nothing while
            # idle, so on some websockets versions that timeout would drop this connection every 15 s. Our own
            # heartbeat below keeps it alive instead.
            ws.socket.settimeout(None)
            payload = {"config": {"broadcast": {"self": False}, "presence": {"key": ""}, "private": False,
                                  "postgres_changes": [{"event": "*", "schema": "public", "table": "print_jobs",
                                                        "filter": f"printer_id=eq.{self.printer_id}"}]}}
            if self.key.startswith("eyJ"):  # legacy JWT key: also authorises the database changes
                payload["access_token"] = self.key
            topic = f"realtime:pi-jobs-{self.printer_id}"
            ws.send(json.dumps({"topic": topic, "event": "phx_join", "ref": "1", "join_ref": "1", "payload": payload}))
            deadline = time.time() + 15
            while True:  # the join reply
                msg = json.loads(ws.recv(timeout=max(1, deadline - time.time())))
                if msg.get("event") == "phx_reply" and msg.get("ref") == "1":
                    if msg.get("payload", {}).get("status") != "ok":
                        raise RuntimeError(f"join refused: {msg.get('payload')}")
                    break
            self.connected = True
            self.log("[realtime] connected: uploads and payments reach this Pi instantly")
            self.on_change(None)
            # Update requests on their own channel: if that table is missing (SQL not run yet), only this one fails.
            up_topic = f"realtime:pi-updates-{self.printer_id}"
            if self.on_update:
                up = {"config": {"broadcast": {"self": False}, "presence": {"key": ""}, "private": False,
                                 "postgres_changes": [{"event": "INSERT", "schema": "public", "table": "printer_updates",
                                                       "filter": f"printer_id=eq.{self.printer_id}"}]}}
                if self.key.startswith("eyJ"):
                    up["access_token"] = self.key
                ws.send(json.dumps({"topic": up_topic, "event": "phx_join", "ref": "2", "join_ref": "2", "payload": up}))
                self.on_update()  # catch a request made while disconnected
            ref = 2
            while True:
                try:
                    msg = json.loads(ws.recv(timeout=25))
                except TimeoutError:
                    ref += 1  # keep the connection alive
                    ws.send(json.dumps({"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": str(ref)}))
                    continue
                ev, p = msg.get("event"), msg.get("payload") or {}
                if msg.get("topic") == up_topic:
                    if ev == "postgres_changes":
                        self.on_update()
                    elif ev == "phx_reply" and p.get("status") != "ok" and not self._update_warned:
                        self._update_warned = True
                        self.log(f"[realtime] update requests not available ({p.get('response')}) — run the remote-update SQL; checking every 5 min instead")
                    continue
                if ev == "postgres_changes":
                    if not self.trusted:
                        self.trusted = True
                        self.log("[realtime] job changes are arriving again: back to instant pick-up, quiet polling")
                    rec = (p.get("data") or {}).get("record") or {}
                    self.on_change(rec.get("status"))
                elif ev in ("phx_error", "phx_close") or (ev == "system" and p.get("status") == "error"):
                    raise RuntimeError(f"channel closed: {p}")

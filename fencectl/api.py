from __future__ import annotations

import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import AuthError
from .controller import Controller, StateError
from .models import Mode


def make_server(ctrl: Controller, host: str, port: int, token: str) -> ThreadingHTTPServer:
    """Small JSON API. Bound to localhost by default; every call needs the bearer token,
    and arm/disarm/fence calls also need a valid PIN. Put it behind HTTPS if exposed."""
    if not token or len(token) < 16:
        raise ValueError("api.token must be set (16+ characters)")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):   # keep PINs and tokens out of logs
            pass

        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self) -> bool:
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got, f"Bearer {token}")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4096:
                raise ValueError("body too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            path, _, qs = self.path.partition("?")
            if path == "/status":
                return self._send(200, ctrl.status())
            if path == "/events":
                n = 50
                if qs.startswith("n="):
                    n = max(1, min(500, int(qs[2:] or 50)))
                return self._send(200, [{"ts": e.ts, "kind": e.kind, "severity": e.severity.name,
                                         "zone": e.zone, "detail": e.detail}
                                        for e in ctrl.log.recent(n)])
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            try:
                b = self._body()
                if self.path == "/arm":
                    ctrl.arm(b.get("pin", ""), Mode(b.get("mode", "AWAY").upper()),
                             bool(b.get("force", False)))
                elif self.path == "/disarm":
                    ctrl.disarm(b.get("pin", ""))
                elif self.path == "/panic":
                    ctrl.panic()
                elif self.path == "/fence":
                    ctrl.fence_set(b.get("pin", ""), b.get("zone"), bool(b["enabled"]), b.get("minutes"))
                elif self.path == "/bypass":
                    ctrl.bypass(b.get("pin", ""), b["sensor"], bool(b["on"]))
                else:
                    return self._send(404, {"error": "not found"})
                self._send(200, ctrl.status())
            except AuthError as e:
                self._send(429 if "locked" in str(e) else 403, {"error": str(e)})
            except StateError as e:
                self._send(409, {"error": str(e)})
            except (ValueError, KeyError, json.JSONDecodeError) as e:
                self._send(400, {"error": f"bad request: {e}"})

    return ThreadingHTTPServer((host, port), H)

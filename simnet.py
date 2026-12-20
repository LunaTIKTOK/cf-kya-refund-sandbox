"""Loopback-only real-time mock provider with bounded fault injection."""

import argparse
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from provider import Provider, ProviderRejected


class ProviderUnavailable(Exception):
    """No authoritative answer. An effect may have occurred."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderUnavailable("redirect refused")


class NetworkProvider:
    def __init__(self, url, timeout=0.2):
        u = urllib.parse.urlsplit(url)
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", url) or not u.port:
            raise ValueError("simulator accepts only an explicit loopback port")
        self.url, self.timeout = url, timeout
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def _request(self, path, payload=None):
        req = urllib.request.Request(
            self.url + path,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            data=None
            if payload is None
            else json.dumps(payload, separators=(",", ":")).encode(),
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                body = response.read(65537)
                if len(body) > 65536:
                    raise ProviderUnavailable("simulator response oversized")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ProviderUnavailable("malformed response")
                return data
        except urllib.error.HTTPError as e:
            if e.code == 404 and path.startswith("/receipt?"):
                try:
                    body = json.loads(e.read(4096))
                except Exception:
                    body = {}
                if body == {"status": "not_found_authoritative"}:
                    return None
            if e.code == 409 and path == "/refund":
                try:
                    body = json.loads(e.read(4096))
                except Exception:
                    body = {}
                if isinstance(body, dict) and body.get("status") == "rejected":
                    raise ProviderRejected(
                        str(body.get("detail", "simulated refusal"))
                    ) from e
            raise ProviderUnavailable(f"simulator HTTP {e.code}") from e
        except (OSError, TimeoutError, ValueError) as e:
            raise ProviderUnavailable(type(e).__name__) from e

    def lookup(self, op_id):
        r = self._request("/receipt?" + urllib.parse.urlencode({"op": op_id}))
        if r is None:
            return None
        if r.get("status") != "confirmed" or not isinstance(r.get("receipt"), dict):
            raise ProviderUnavailable("receipt not confirmed")
        return r["receipt"]

    def list_receipts(self):
        r = self._request("/status")
        if r.get("status") != "ok" or not isinstance(r.get("receipts"), list):
            raise ProviderUnavailable("status not verified")
        return r["receipts"]

    def refund(self, op_id, order_id, amount_cents, digest):
        r = self._request(
            "/refund",
            dict(
                op_id=op_id, order_id=order_id, amount_cents=amount_cents, digest=digest
            ),
        )
        if r.get("status") != "confirmed" or not isinstance(r.get("receipt"), dict):
            raise ProviderUnavailable("refund status not verified")
        return r["receipt"]


class SimulatedSettlement:
    def __init__(self, path, mode, delay, visibility):
        self.provider = Provider(path)
        self.mode, self.delay, self.visibility = mode, delay, visibility
        self.mutex = Lock()
        self.first = True
        self.visibility_after = {}
        self.refund_calls = 0

    def post(self, payload):
        with self.mutex:
            first, self.first = self.first, False
            self.refund_calls += 1
            if first and self.mode == "before":
                # Test a blackhole without sending anything to the ledger.
                pass
            else:
                r = self.provider.refund(**payload)
                if first and self.mode == "after":
                    self.visibility_after[r["op_id"]] = (
                        time.monotonic() + self.visibility
                    )
        if first and self.mode in ("before", "after"):
            time.sleep(self.delay)
        if first and self.mode == "before":
            return 503, {"status": "unknown"}
        return 200, {"status": "confirmed", "receipt": r}

    def get(self, op):
        with self.mutex:
            if time.monotonic() < self.visibility_after.get(op, 0):
                return 503, {"status": "confirmation_delayed"}
            r = self.provider.lookup(op)
            if r is None:
                return 404, {"status": "not_found_authoritative"}
            return 200, {"status": "confirmed", "receipt": r}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def say(self, code, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        state = self.server.state
        path, _, query = self.path.partition("?")
        if path == "/status":
            with state.mutex:
                body = {
                    "status": "ok",
                    "receipts": state.provider.list_receipts(),
                    "refund_calls_this_session": state.refund_calls,
                }
            self.say(200, body)
        elif path == "/receipt":
            values = urllib.parse.parse_qs(query).get("op", [])
            if len(values) != 1 or not re.fullmatch("[a-f0-9]{64}", values[0]):
                self.say(400, {"status": "invalid"})
                return
            self.say(*state.get(values[0]))
        else:
            self.say(404, {"status": "unknown_path"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if self.path != "/refund" or not 1 <= n <= 4096:
                raise ValueError("invalid size or route")
            p = json.loads(self.rfile.read(n))
            if not isinstance(p, dict) or set(p) != {
                "op_id",
                "order_id",
                "amount_cents",
                "digest",
            }:
                raise ValueError("invalid payload")
            self.say(*self.server.state.post(p))
        except (TypeError, ValueError):
            self.say(400, {"status": "invalid"})
        except ProviderRejected as e:
            self.say(409, {"status": "rejected", "detail": str(e)})


def main():
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--state", type=Path, required=True)
    a.add_argument("--port", type=int, default=0)
    a.add_argument("--fault", choices=("none", "before", "after"), default="none")
    a.add_argument("--delay", type=float, default=0.65)
    a.add_argument("--visibility", type=float, default=1.0)
    p = a.parse_args()
    if not 0 <= p.delay <= 10 or not 0 <= p.visibility <= 10:
        a.error("fault timings must lie between 0 and 10 seconds")
    p.state.parent.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", p.port), Handler) as server:
        server.state = SimulatedSettlement(p.state, p.fault, p.delay, p.visibility)
        print(
            json.dumps(
                {"simulator": True, "url": f"http://127.0.0.1:{server.server_port}"}
            ),
            flush=True,
        )
        server.serve_forever()


if __name__ == "__main__":
    main()

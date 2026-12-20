"""Stripe-shaped, loopback-only test rail; never uses or accepts Stripe API credentials."""

import argparse
import hashlib
import hmac
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from provider import Provider, ProviderRejected
from simnet import NetworkProvider, ProviderUnavailable

VERSION = "2026-11-18.endive"
ACCOUNT = "acct_SIMPetitLapin"
CHARGE = "ch_SIMPetitLapin"
PAYMENT = "pi_SIMPetitLapin"
CURRENCY = "usd"
REFUND_RE = r"re_SIM[0-9a-f]{64}"
HEX = r"[a-f0-9]{64}"
MAX_BODY = 65536
ALLOWED_EVENTS = {"refund.created", "refund.updated", "refund.failed"}


def canonical(x):
    return json.dumps(x, separators=(",", ":"), sort_keys=True).encode()


def stripe_headers(secret, body, stamp):
    mac = hmac.new(
        secret, str(stamp).encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return f"t={stamp},v1={mac}"


def auth(secret):
    if not isinstance(secret, bytes) or not re.fullmatch(
        rb"simwh_[0-9a-f]{64}", secret
    ):
        raise ValueError("required: simulator-only webhook secret file")


def verified_event(secret, raw, header, now=None):
    auth(secret)
    if (
        not isinstance(raw, bytes)
        or not 0 < len(raw) <= MAX_BODY
        or not isinstance(header, str)
        or len(header) > 2048
    ):
        raise ValueError("invalid webhook envelope")
    parts = [sv.split("=", 1) for sv in header.split(",") if "=" in sv]
    ts = [v for k, v in parts if k == "t"]
    sigs = [v for k, v in parts if k == "v1" and re.fullmatch(HEX, v)]
    if len(ts) != 1 or not re.fullmatch(r"\d{1,12}", ts[0]) or not sigs:
        raise ValueError("invalid webhook signature")
    stamp = int(ts[0])
    now = int(time.time()) if now is None else now
    if abs(now - stamp) > 300:
        raise ValueError("webhook signature timestamp outside tolerance")
    expected = stripe_headers(secret, raw, stamp).rsplit("=", 1)[1]
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise ValueError("invalid webhook signature")

    def no_dup(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ValueError("duplicate JSON key")
            d[k] = v
        return d

    event = json.loads(raw, object_pairs_hook=no_dup)
    if (
        not isinstance(event, dict)
        or event.get("object") != "event"
        or event.get("livemode") is not False
        or event.get("account") != ACCOUNT
        or event.get("api_version") != VERSION
        or event.get("type") not in ALLOWED_EVENTS
        or not isinstance(event.get("id"), str)
        or not re.fullmatch(r"evt_SIM[0-9a-f]{64}", event["id"])
    ):
        raise ValueError(
            "event must match pinned test fixture mode, account, version and type"
        )
    data = event.get("data")
    return event, refund_shape(data.get("object") if isinstance(data, dict) else None)


def refund_shape(obj):
    if (
        not isinstance(obj, dict)
        or obj.get("object") != "refund"
        or not isinstance(obj.get("id"), str)
        or not re.fullmatch(REFUND_RE, obj["id"])
        or obj.get("charge") != CHARGE
        or obj.get("payment_intent") != PAYMENT
        or obj.get("currency") != CURRENCY
        or type(obj.get("amount")) is not int
        or not 1 <= obj["amount"] <= 8000
        or obj.get("status")
        not in {"pending", "requires_action", "succeeded", "failed", "canceled"}
    ):
        raise ValueError("refund object outside fixture scope")
    m = obj.get("metadata")
    if not isinstance(m, dict):
        raise ValueError("refund metadata missing")
    for k in ("cfkya_op", "cfkya_digest"):
        if not isinstance(m.get(k), str) or not re.fullmatch(HEX, m[k]):
            raise ValueError("refund operation or digest invalid")
    return dict(
        refund_id=obj["id"],
        op=m["cfkya_op"],
        digest=m["cfkya_digest"],
        amount=obj["amount"],
        status=obj["status"],
    )


class Inbox:
    def __init__(self, path):
        self.path = path

    def db(self):
        d = sqlite3.connect(self.path, timeout=10)
        d.row_factory = sqlite3.Row
        d.execute("""CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, raw_sha TEXT NOT NULL,
          op TEXT NOT NULL, refund_id TEXT NOT NULL, action_digest TEXT NOT NULL,
          amount INTEGER NOT NULL, status TEXT NOT NULL)""")
        return d

    def accept(self, event, ref, body):
        raw_sha = hashlib.sha256(body).hexdigest()
        with closing(self.db()) as d, d:
            d.execute("BEGIN IMMEDIATE")
            old = d.execute(
                "SELECT raw_sha FROM events WHERE event_id=?", (event["id"],)
            ).fetchone()
            if old is not None:
                if old[0] != raw_sha:
                    raise ValueError("event ID collision")
                return {"result": "duplicate_event"}
            link = d.execute(
                "SELECT DISTINCT op,refund_id,action_digest,amount FROM events "
                "WHERE op=? OR refund_id=?",
                (ref["op"], ref["refund_id"]),
            ).fetchall()
            expected = (ref["op"], ref["refund_id"], ref["digest"], ref["amount"])
            if any(tuple(x) != expected for x in link):
                raise ValueError("conflicting refund binding")
            d.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                (event["id"], raw_sha, *expected, ref["status"]),
            )
        return {"result": "observed", "refund_id": ref["refund_id"]}

    def find(self, op):
        with closing(self.db()) as d:
            return d.execute(
                "SELECT refund_id,action_digest,amount FROM events WHERE op=? LIMIT 1",
                (op,),
            ).fetchone()


class StripeFixtureRail(NetworkProvider):
    def __init__(self, url, inbox, timeout=0.2):
        super().__init__(url, timeout)
        self.inbox = inbox

    def _get(self, path):
        return self._request(path)

    def check_charge(self):
        charge = self._get("/v1/charges/" + CHARGE)
        if (
            charge.get("object") != "charge"
            or charge.get("id") != CHARGE
            or charge.get("livemode") is not False
            or charge.get("currency") != CURRENCY
            or charge.get("payment_intent") != PAYMENT
            or charge.get("paid") is not True
            or type(charge.get("amount")) is not int
            or charge["amount"] != 8000
        ):
            raise ProviderUnavailable(
                "independently retrieved charge did not match test mode and terms"
            )

    def lookup(self, op):
        record = self.inbox.find(op)
        if record is None:
            return None
        self.check_charge()
        try:
            r = refund_shape(self._get("/v1/refunds/" + record["refund_id"]))
        except ValueError as ex:
            raise ProviderUnavailable("refund verification failed") from ex
        expected = (record["refund_id"], op, record["action_digest"], record["amount"])
        if (r["refund_id"], r["op"], r["digest"], r["amount"]) != expected or r[
            "status"
        ] != "succeeded":
            raise ProviderUnavailable("refund not independently confirmed")
        # Existing orchestrator expects a canonical simulator token, not a real provider receipt.
        # Actual synthetic Stripe-shaped refund ID remains in the correlated immutable inbox.
        return {
            "op_id": op,
            "order_id": "demo-order",
            "amount_cents": r["amount"],
            "digest": r["digest"],
            "receipt_id": "sim_" + hashlib.sha256(op.encode()).hexdigest(),
            "provider_refund_id": r["refund_id"],
        }

    def refund(self, op_id, order_id, amount_cents, digest):
        if order_id != "demo-order" or not re.fullmatch(HEX, op_id):
            raise ProviderUnavailable("operation outside fixture")
        self.check_charge()
        # Stripe-like form fields and idempotency header, without authorization credentials.
        values = {
            "charge": CHARGE,
            "amount": str(amount_cents),
            "metadata[cfkya_op]": op_id,
            "metadata[cfkya_digest]": digest,
        }
        req = urllib.request.Request(
            self.url + "/v1/refunds",
            data=urllib.parse.urlencode(values).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Stripe-Version": VERSION,
                "Idempotency-Key": op_id,
                "X-Local-Fixture-Mode": "test",
            },
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                response.read(MAX_BODY + 1)
        except (urllib.error.URLError, OSError, ValueError) as ex:
            raise ProviderUnavailable("fixture submission outcome unconfirmed") from ex
        # A returning HTTP call is not settlement. Require separately authenticated event and GET.
        raise ProviderUnavailable(
            "waiting for independently verified webhook and refund"
        )

    def list_receipts(self):
        # Read-only view of eligible confirmations, not raw provider objects.
        with closing(self.inbox.db()) as d:
            ops = [x[0] for x in d.execute("SELECT DISTINCT op FROM events")]
        settled = []
        for op in ops:
            try:
                result = self.lookup(op)
            except ProviderUnavailable:
                continue
            if result:
                settled.append(result)
        return settled


def fixture_refund(row, status="succeeded"):
    op = row["op_id"]
    return {
        "id": "re_SIM" + op,
        "object": "refund",
        "charge": CHARGE,
        "payment_intent": PAYMENT,
        "currency": CURRENCY,
        "amount": row["amount_cents"],
        "status": status,
        "metadata": {"cfkya_op": op, "cfkya_digest": row["digest"]},
    }


def fixture_event(obj, kind="refund.updated"):
    event_id = "evt_SIM" + hashlib.sha256(canonical([kind, obj])).hexdigest()
    return {
        "id": event_id,
        "object": "event",
        "livemode": False,
        "account": ACCOUNT,
        "api_version": VERSION,
        "type": kind,
        "data": {"object": obj},
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, code, data):
        body = canonical(data)
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/v1/charges/" + CHARGE:
            return self.send(
                200,
                {
                    "id": CHARGE,
                    "object": "charge",
                    "livemode": False,
                    "currency": CURRENCY,
                    "amount": 8000,
                    "paid": True,
                    "payment_intent": PAYMENT,
                },
            )
        if self.path.startswith("/v1/refunds/"):
            rid = self.path.split("/")[-1]
            if not re.fullmatch(REFUND_RE, rid):
                return self.send(404, {"status": "not_found"})
            r = self.server.provider.lookup(rid.removeprefix("re_SIM"))
            if r:
                return self.send(200, fixture_refund(r, self.server.status))
        self.send(404, {"status": "not_found"})

    def do_POST(self):
        if self.path != "/v1/refunds":
            return self.send(404, {"status": "not_found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 1 <= n <= 4096:
                raise ValueError()
            x = urllib.parse.parse_qs(self.rfile.read(n).decode(), strict_parsing=True)
            if (
                self.headers.get("X-Local-Fixture-Mode") != "test"
                or self.headers.get("Authorization")
                or self.headers.get("Stripe-Version") != VERSION
                or self.headers.get_content_type()
                != "application/x-www-form-urlencoded"
                or set(x)
                != {"charge", "amount", "metadata[cfkya_op]", "metadata[cfkya_digest]"}
                or any(len(v) != 1 for v in x.values())
            ):
                raise ValueError()
            op = self.headers.get("Idempotency-Key", "")
            if (
                x["charge"] != [CHARGE]
                or x["metadata[cfkya_op]"] != [op]
                or not re.fullmatch(HEX, op)
                or not re.fullmatch(r"[0-9]{1,4}", x["amount"][0])
            ):
                raise ValueError()
            r = self.server.provider.refund(
                op, "demo-order", int(x["amount"][0]), x["metadata[cfkya_digest]"][0]
            )
            return self.send(200, fixture_refund(r, self.server.status))
        except (TypeError, ValueError, KeyError, ProviderRejected):
            self.send(400, {"status": "rejected"})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--port", type=int, default=0)
    p.add_argument(
        "--refund-status",
        choices=("pending", "succeeded", "failed"),
        default="succeeded",
    )
    a = p.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", a.port), Handler) as s:
        s.provider = Provider(a.state)
        s.status = a.refund_status
        print(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{s.server_port}",
                    "mode": "loopback-fixture-only",
                }
            ),
            flush=True,
        )
        s.serve_forever()


if __name__ == "__main__":
    main()

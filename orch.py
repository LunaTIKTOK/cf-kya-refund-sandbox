"""Local, synthetic refund orchestration CLI. No network or credentials."""

import argparse
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from provider import Provider, ProviderRejected
from recovery import Lookup, Step, recovery_step

ORDER = "demo-order"
CASES = {"return-1": 5000, "return-2": 2500, "return-3": 2000}
AGENTS = {"proposer", "challenger"}
POLICY = 1
EVIDENCE_REVISION = "fixture-charge-revision-1"
CAP = 8000


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def sha(obj):
    return hashlib.sha256(encode(obj).encode()).hexdigest()


def epoch():
    return int(time.time())


def db_connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def audit(db, name, **data):
    row = db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    seq, prev = (1, "0" * 64) if row is None else (row["seq"] + 1, row["hash"])
    payload = {"seq": seq, "prev": prev, "kind": name, "ts": epoch(), "data": data}
    db.execute(
        "INSERT INTO audit VALUES (?, ?, ?)", (seq, encode(payload), sha(payload))
    )


def verify_audit(db):
    prev = "0" * 64
    for seq, row in enumerate(db.execute("SELECT * FROM audit ORDER BY seq"), 1):
        payload = json.loads(row["payload"])
        if (
            row["seq"] != seq
            or payload["seq"] != seq
            or payload["prev"] != prev
            or row["hash"] != sha(payload)
        ):
            return False
        prev = row["hash"]
    return True


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS workflow (
      op TEXT PRIMARY KEY, request TEXT NOT NULL, digest TEXT NOT NULL, owner TEXT NOT NULL,
      proposal_model TEXT NOT NULL, review_model TEXT, reviewed INTEGER NOT NULL DEFAULT 0,
      approved_until INTEGER, approval_digest TEXT, revoked INTEGER NOT NULL DEFAULT 0,
      intent INTEGER NOT NULL DEFAULT 0, receipt TEXT,
      provider_attempt_reserved INTEGER NOT NULL DEFAULT 0,
      provider_unknown INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, payload TEXT NOT NULL, hash TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS backend (id INTEGER PRIMARY KEY CHECK(id=1), address TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS signed_grants (op TEXT PRIMARY KEY, token TEXT NOT NULL);
    """)
    expected = {"provider_attempt_reserved", "provider_unknown"}
    if not expected <= {row[1] for row in db.execute("PRAGMA table_info(workflow)")}:
        raise ValueError(
            "v0.2 requires a new state directory; v0.1 state was not migrated"
        )


def bind_backend(db, address):
    with tx(db):
        row = db.execute("SELECT address FROM backend WHERE id=1").fetchone()
        if row is None:
            db.execute("INSERT INTO backend VALUES (1,?)", (address,))
            audit(db, "backend_bound", address=address)
        elif row[0] != address:
            raise ValueError(
                "provider address differs from the state directory binding"
            )


def identify(case):
    if case not in CASES:
        raise ValueError("unknown return evidence")
    evidence = {
        "source": "synthetic returns registry",
        "revision": 1,
        "return_id": case,
        "order_id": ORDER,
        "eligible_cents": CASES[case],
    }
    op = sha(["refund", ORDER, case])
    req = {
        "operation_id": op,
        "order_id": ORDER,
        "return_id": case,
        "action": "refund",
        "amount_cents": CASES[case],
        "evidence_digest": sha(evidence),
        "policy": POLICY,
    }
    return op, req, evidence


def get(db, op):
    w = db.execute("SELECT * FROM workflow WHERE op=?", (op,)).fetchone()
    if w is None:
        raise ValueError("no proposal")
    return w


def proposed(db, case, actor, model):
    if actor not in AGENTS or not model:
        raise ValueError("unknown actor or model")
    op, req, evidence = identify(case)
    with tx(db):
        prior = db.execute(
            "SELECT owner,digest FROM workflow WHERE op=?", (op,)
        ).fetchone()
        if prior:
            if prior["digest"] != sha(req):
                raise ValueError("operation conflict")
            audit(
                db,
                "duplicate_proposal",
                op=op,
                actor=actor,
                model=model,
                original=prior["owner"],
            )
            return {"op_id": op, "result": "duplicate"}
        db.execute(
            "INSERT INTO workflow (op,request,digest,owner,proposal_model) VALUES (?,?,?,?,?)",
            (op, encode(req), sha(req), actor, model),
        )
        audit(
            db,
            "proposed",
            op=op,
            actor=actor,
            model=model,
            request=req,
            evidence=evidence,
        )
    return {"op_id": op, "result": "proposed"}


def review(db, case, actor, model):
    op, req, evidence = identify(case)
    with tx(db):
        w = get(db, op)
        if actor not in AGENTS or actor == w["owner"] or not model:
            raise ValueError("independent reviewer required")
        if w["digest"] != sha(req) or json.loads(w["request"]) != req:
            raise ValueError("evidence no longer matches proposal")
        if w["intent"] or w["approved_until"] is not None or w["reviewed"]:
            raise ValueError("review is frozen after first independent review")
        db.execute(
            "UPDATE workflow SET reviewed=1,review_model=? WHERE op=?", (model, op)
        )
        audit(
            db,
            "reviewed",
            op=op,
            actor=actor,
            model=model,
            proposal_model=w["proposal_model"],
            digest=w["digest"],
            evidence_sha=sha(evidence),
        )
    return {"result": "reviewed"}


def signed_action(w, req):
    from delegation import Action

    return Action(
        w["owner"],
        "refund",
        sha(req),
        req["amount_cents"],
        "USD",
        "ch_SIMPetitLapin",
        EVIDENCE_REVISION,
    )


def grant_for(db, op):
    from delegation import Action, Grant

    row = db.execute("SELECT token FROM signed_grants WHERE op=?", (op,)).fetchone()
    if row is None:
        raise ValueError("signed grant missing")
    try:
        v = json.loads(row["token"])
        return Grant(v["id"], Action(**v["action"]), v["expires"], v["mac"])
    except (KeyError, TypeError, ValueError) as ex:
        raise ValueError("invalid signed grant") from ex


def seed_evidence(db, gate, req):
    # Trusted fixture seeding is one-time; never restore stale evidence after a change.
    if gate is not None:
        db.execute(
            "INSERT OR IGNORE INTO evidence VALUES (?,?)",
            ("ch_SIMPetitLapin", EVIDENCE_REVISION),
        )


def revoke_grant(db, case, gate):
    op, _, _ = identify(case)
    if gate is None:
        raise ValueError("signed fixture required")
    with tx(db):
        grant = grant_for(db, op)
        db.execute("INSERT OR IGNORE INTO revoked VALUES (?)", (grant.id,))
        audit(db, "delegation_revoked", op=op, grant_id=grant.id)
    return {"result": "delegation_revoked"}


def change_evidence(db, case, gate):
    op, _, _ = identify(case)
    if gate is None:
        raise ValueError("signed fixture required")
    with tx(db):
        get(db, op)
        revision = "changed-" + str(time.time_ns())
        db.execute(
            "INSERT OR REPLACE INTO evidence VALUES (?,?)",
            ("ch_SIMPetitLapin", revision),
        )
        audit(db, "fixture_evidence_changed", op=op, revision=revision)
    return {"result": "fixture_evidence_changed"}


def approve(db, case, ttl, gate=None):
    op, req, _ = identify(case)
    with tx(db):
        w = get(db, op)
        if (
            not w["reviewed"]
            or w["revoked"]
            or w["receipt"]
            or w["approved_until"] is not None
            or not 1 <= ttl <= 600
        ):
            raise ValueError("approval not permitted")
        deadline = epoch() + ttl
        db.execute(
            "UPDATE workflow SET approved_until=?,approval_digest=? WHERE op=?",
            (deadline, sha(req), op),
        )
        audit(
            db,
            "approved",
            op=op,
            actor="synthetic human operator",
            digest=sha(req),
            expires=deadline,
        )
        if gate is not None:
            seed_evidence(db, gate, req)
            actual = signed_action(w, req)
            token = gate.issue(actual, deadline)
            binding = gate._check(db, token, actual, w["owner"])
            db.execute(
                "INSERT INTO signed_grants VALUES (?,?)", (op, encode(asdict(token)))
            )
            db.execute("INSERT INTO queue VALUES (?,?)", (token.id, binding))
            audit(
                db,
                "delegation_bound",
                op=op,
                grant_id=token.id,
                actor=w["owner"],
                expires=deadline,
                evidence=req["evidence_digest"],
            )
    return {"result": "approved"}


def revoke(db, case):
    op, _, _ = identify(case)
    with tx(db):
        get(db, op)
        db.execute("UPDATE workflow SET revoked=1 WHERE op=?", (op,))
        audit(db, "revoked", op=op, actor="synthetic human operator")
    return {"result": "revoked"}


def validate(db, w, req, gate=None):
    if w["revoked"]:
        return "approval revoked"
    if not w["reviewed"] or not w["approval_digest"]:
        return "independent review and approval required"
    if epoch() >= w["approved_until"]:
        return "approval expired"
    if (
        w["approval_digest"] != sha(req)
        or w["digest"] != sha(req)
        or w["request"] != encode(req)
    ):
        return "request, business evidence or policy changed"
    if gate is not None:
        try:
            grant = grant_for(db, req["operation_id"])
            binding = gate._check(db, grant, signed_action(w, req), w["owner"])
            queued = db.execute(
                "SELECT digest FROM queue WHERE id=?", (grant.id,)
            ).fetchone()
            if queued is None or queued[0] != binding:
                return "delegation queue binding missing"
        except ValueError as ex:
            return "delegation gate: " + str(ex)
    booked = sum(
        json.loads(x[0])["amount_cents"]
        for x in db.execute("SELECT receipt FROM workflow WHERE receipt IS NOT NULL")
    )
    if booked + req["amount_cents"] > CAP:
        return "order refund cap"
    return None


def checked_receipt(r, op, req):
    expected = {
        "op_id": op,
        "order_id": ORDER,
        "amount_cents": req["amount_cents"],
        "digest": sha(req),
    }
    receipt_id = "sim_" + hashlib.sha256(op.encode("utf-8")).hexdigest()
    keys = {*expected, "receipt_id"}
    if isinstance(r, dict) and "provider_refund_id" in r:
        if r["provider_refund_id"] != "re_SIM" + op:
            raise ValueError("provider refund ID outside fixture scope")
        keys.add("provider_refund_id")
    if (
        not isinstance(r, dict)
        or set(r) != keys
        or type(r["amount_cents"]) is not int
        or any(r[k] != v for k, v in expected.items())
        or r["receipt_id"] != receipt_id
    ):
        raise ValueError("provider receipt mismatch; manual investigation required")


def pending(db, op, stage, reason):
    db.execute("UPDATE workflow SET provider_unknown=1 WHERE op=?", (op,))
    audit(db, "provider_unknown", op=op, stage=stage, reason=reason)
    return {"result": "pending", "reason": reason, "op_id": op}


def acknowledge(db, op, req, found, result, remote):
    try:
        checked_receipt(found, op, req)
    except ValueError:
        if not remote:
            raise
        return pending(db, op, result, "provider receipt unavailable or does not match")
    db.execute(
        "UPDATE workflow SET receipt=?,provider_unknown=0 WHERE op=?",
        (encode(found), op),
    )
    audit(db, result, op=op, receipt=found)
    return {"result": result, "receipt": found}


def send_effect(db, provider, op, req, crash, remote, unavailable_error):
    try:
        found = provider.refund(op, ORDER, req["amount_cents"], sha(req))
    except ProviderRejected as ex:
        audit(db, "provider_rejected", op=op, reason=str(ex))
        return {"result": "denied", "reason": str(ex)}
    except unavailable_error:
        return pending(db, op, "refund", "provider refund outcome unconfirmed")
    if crash:
        os._exit(86)
    return acknowledge(db, op, req, found, "committed", remote)


def dispatch(
    db,
    provider,
    case,
    crash=False,
    crash_intent=False,
    remote=False,
    unavailable_error=(),
    gate=None,
):
    op, req, _ = identify(case)
    with tx(db):
        if not verify_audit(db):
            raise ValueError("audit chain invalid")
        w = get(db, op)
        if not w["intent"]:
            problem = validate(db, w, req, gate)
            if problem:
                audit(db, "denied", op=op, reason=problem)
                return {"result": "denied", "reason": problem}
            db.execute("UPDATE workflow SET intent=1 WHERE op=?", (op,))
            audit(db, "dispatch_intent", op=op, digest=sha(req))
    if crash_intent:
        os._exit(85)

    # Lookup comes first; an existing effect is reconciled even if approval elapsed
    # or was revoked after acceptance. A lost HTTP response is not a denial.
    with tx(db):
        if not verify_audit(db):
            raise ValueError("audit chain invalid")
        w = get(db, op)
        state = {
            "receipt": bool(w["receipt"]),
            "unknown": bool(w["provider_unknown"]),
            "reservation": w["provider_attempt_reserved"],
        }
        route = recovery_step(**state)
        if route is Step.RETURN_RECEIPT:
            found = json.loads(w["receipt"])
            checked_receipt(found, op, req)
            return {"result": "already_acknowledged", "receipt": found}
        if route is Step.RETURN_REJECTION:
            return {
                "result": "denied",
                "reason": "provider previously rejected this operation",
            }
        try:
            found = provider.lookup(op)
            lookup = Lookup.FOUND if found is not None else Lookup.MISSING
        except unavailable_error:
            found, lookup = None, Lookup.UNAVAILABLE

        route = recovery_step(**state, lookup=lookup)
        if route is Step.RECONCILE:
            return acknowledge(db, op, req, found, "reconciled", remote)
        if route is Step.HOLD_LOOKUP:
            return pending(db, op, "lookup", "provider lookup unavailable")
        if route is Step.HOLD_UNKNOWN:
            return pending(
                db,
                op,
                "lookup",
                "no matching receipt visible; do not resend automatically",
            )
        if route is Step.HOLD_RESERVED:
            audit(db, "provider_in_flight", op=op)
            return {
                "result": "pending",
                "reason": "provider submission reserved; do not resend",
                "op_id": op,
            }
        if route is not Step.RECHECK_APPROVAL:
            raise ValueError("unexpected recovery transition")
        problem = validate(db, w, req, gate)
        if problem:
            audit(db, "denied", op=op, reason=problem)
            return {"result": "denied", "reason": problem}
        if not remote:
            return send_effect(db, provider, op, req, crash, remote, unavailable_error)
        # Durable write-ahead reservation: only this invocation may submit.
        # A replacement invocation can reconcile but cannot resend even if the
        # process died between reservation and recording an ambiguous outcome.
        db.execute("UPDATE workflow SET provider_attempt_reserved=1 WHERE op=?", (op,))
        audit(db, "provider_attempt_reserved", op=op, digest=sha(req))

    # Recheck business authorization after dropping the transaction for the
    # durable reservation. Serialize against local revocation through send.
    with tx(db):
        if not verify_audit(db):
            raise ValueError("audit chain invalid")
        w = get(db, op)
        if w["receipt"]:
            found = json.loads(w["receipt"])
            checked_receipt(found, op, req)
            return {"result": "already_acknowledged", "receipt": found}
        if w["provider_unknown"]:
            return pending(
                db,
                op,
                "before_refund",
                "a concurrent provider lookup became unconfirmed; dispatch held",
            )
        problem = validate(db, w, req, gate)
        if problem:
            audit(db, "denied", op=op, reason=problem)
            db.execute(
                "UPDATE workflow SET provider_attempt_reserved=0,provider_unknown=0 WHERE op=?",
                (op,),
            )
            return {"result": "denied", "reason": problem}
        result = send_effect(db, provider, op, req, crash, remote, unavailable_error)
        if result["result"] == "denied":
            db.execute(
                "UPDATE workflow SET provider_attempt_reserved=2,provider_unknown=0 WHERE op=?",
                (op,),
            )
        return result


def inspect(db, provider, unavailable_error=()):
    try:
        receipts = provider.list_receipts()
        state = "reachable"
    except unavailable_error:
        receipts = None
        state = "unavailable"
    return {
        "audit_valid": verify_audit(db),
        "audit": [
            json.loads(r["payload"])
            for r in db.execute("SELECT payload FROM audit ORDER BY seq")
        ],
        "workflows": [
            dict(x) for x in db.execute("SELECT * FROM workflow ORDER BY op")
        ],
        "provider_receipts": receipts,
        "provider_status": state,
    }


def webhook(db, provider, raw_path, signature, secret_file):
    from stripe_rail import MAX_BODY, verified_event

    with raw_path.open("rb") as f:
        raw = f.read(MAX_BODY + 1)
    with secret_file.open("rb") as f:
        secret = f.read(80).strip()
    event, ref = verified_event(secret, raw, signature)
    with tx(db):
        if not verify_audit(db):
            raise ValueError("audit chain invalid")
        w = get(db, ref["op"])
        req = json.loads(w["request"])
        if (
            not w["intent"]
            or w["provider_attempt_reserved"] != 1
            or ref["digest"] != w["digest"]
            or ref["amount"] != req["amount_cents"]
            or ref["refund_id"] != "re_SIM" + ref["op"]
        ):
            raise ValueError("refund webhook does not bind to a submitted operation")
        result = provider.inbox.accept(event, ref, raw)
        # This does not settle: a separate dispatch command must retrieve the refund
        # as test-mode from the configured provider and confirm it independently.
        if result["result"] == "observed":
            audit(
                db,
                "webhook_observed",
                op=ref["op"],
                event_id=event["id"],
                provider_refund_id=ref["refund_id"],
                status=ref["status"],
            )
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", type=Path, required=True)
    p.add_argument(
        "--delegation-key-file",
        type=Path,
        help="private synthetic simdg_ fixture secret (HMAC)",
    )
    rails = p.add_mutually_exclusive_group()
    rails.add_argument(
        "--provider-url",
        help="optional isolated local HTTP simulator URL (loopback only)",
    )
    rails.add_argument(
        "--stripe-fixture-url",
        help="Stripe-shaped offline test fixture URL (loopback only)",
    )
    sub = p.add_subparsers(dest="command", required=True)
    for verb in (
        "propose",
        "review",
        "approve",
        "revoke",
        "dispatch",
        "status",
        "revoke-grant",
        "change-evidence",
    ):
        a = sub.add_parser(verb)
        if verb != "status":
            a.add_argument("case", choices=CASES)
        if verb in ("propose", "review"):
            a.add_argument("--actor", required=True, choices=AGENTS)
            a.add_argument("--model", required=True)
        if verb == "approve":
            a.add_argument("--ttl", type=int, default=600)
        if verb == "dispatch":
            g = a.add_mutually_exclusive_group()
            g.add_argument("--crash-after-provider-commit", action="store_true")
            g.add_argument("--crash-after-intent", action="store_true")
    w = sub.add_parser(
        "stripe-webhook",
        help="ingest raw signed event from the Stripe-shaped fixture only",
    )
    w.add_argument("--body", type=Path, required=True)
    w.add_argument("--signature", required=True)
    w.add_argument("--secret-file", type=Path, required=True)
    args = p.parse_args()
    if args.command == "stripe-webhook" and not args.stripe_fixture_url:
        p.error("stripe-webhook requires --stripe-fixture-url")
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with db_connect(args.state_dir / "orchestration.sqlite") as db:
        try:
            init(db)
            remote = (
                args.provider_url is not None or args.stripe_fixture_url is not None
            )
            unavailable_error = ()
            if args.stripe_fixture_url:
                from stripe_rail import Inbox, ProviderUnavailable, StripeFixtureRail

                provider = StripeFixtureRail(
                    args.stripe_fixture_url,
                    Inbox(args.state_dir / "fixture-inbox.sqlite"),
                )
                unavailable_error = ProviderUnavailable
            elif remote:
                from simnet import NetworkProvider, ProviderUnavailable

                provider = NetworkProvider(args.provider_url, timeout=0.2)
                unavailable_error = ProviderUnavailable
            else:
                provider = Provider(args.state_dir / "provider.sqlite")
            address = (
                "stripe-shaped " + args.stripe_fixture_url
                if args.stripe_fixture_url
                else args.provider_url
                if remote
                else "isolated local SQLite simulator"
            )
            gate = None
            if args.delegation_key_file:
                import re

                from delegation import Gate

                with args.delegation_key_file.open("rb") as f:
                    wire = f.read(80).strip()
                if not re.fullmatch(rb"simdg_[0-9a-f]{64}", wire):
                    raise ValueError("delegation key must be a synthetic simdg_ secret")
                key = bytes.fromhex(wire[6:].decode())
                pin = hashlib.sha256(b"CF-KYA binding v0.4:" + key).hexdigest()
                bind_backend(db, "signed-v04:" + pin + "@" + address)
                gate = Gate(args.state_dir / "orchestration.sqlite", key)
            else:
                bind_backend(db, address)
            if args.command == "propose":
                r = proposed(db, args.case, args.actor, args.model)
            elif args.command == "review":
                r = review(db, args.case, args.actor, args.model)
            elif args.command == "approve":
                r = approve(db, args.case, args.ttl, gate)
            elif args.command == "revoke":
                r = revoke(db, args.case)
            elif args.command == "revoke-grant":
                r = revoke_grant(db, args.case, gate)
            elif args.command == "change-evidence":
                r = change_evidence(db, args.case, gate)
            elif args.command == "dispatch":
                r = dispatch(
                    db,
                    provider,
                    args.case,
                    args.crash_after_provider_commit,
                    args.crash_after_intent,
                    remote,
                    unavailable_error,
                    gate,
                )
            elif args.command == "stripe-webhook":
                r = webhook(db, provider, args.body, args.signature, args.secret_file)
            else:
                r = inspect(db, provider, unavailable_error)
        except (ValueError, RuntimeError, sqlite3.Error, OSError) as ex:
            print(encode({"result": "error", "reason": str(ex)}))
            return 2
    print(encode(r))
    return {"denied": 2, "pending": 3}.get(r.get("result"), 0)


if __name__ == "__main__":
    raise SystemExit(main())

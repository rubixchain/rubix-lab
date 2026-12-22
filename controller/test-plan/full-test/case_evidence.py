#!/usr/bin/env python3
"""
case_evidence.py - the database check every case gets, and the evidence it
leaves behind.

A case asserts what it was written to assert, usually through the API. That is
not enough on its own: an API can answer "success" for a transfer whose rows
never landed, or a case can pass while the wallet underneath it is malformed.
So the runner wraps EVERY case the same way:

    begin()   before the case: the wallet rows of every participant (senders,
              receivers AND quorums), and where the operation log stands
    finish()  after the case: the same rows again, plus every transaction and
              FT mint the case made (rubix_client.OPS), then these checks:

      persisted    every successful transaction's ID is in the `transactions`
                   table on the sender's node, and credited to the receiver's DID
                   on its node (`transaction_units`)
      conserved    across the participants, RBT held (free + locked + pledged
                   + committed + burnt-for-FT) changed by exactly what came in
                   from outside (the faucet) minus what went out to DIDs
                   outside the case. Burnt is left out: a split burns the parent
                   and creates children worth the same.
      no_locks     no RBT is left Locked that was not Locked before
      rows_valid   every new token has a chain row and a legal value, and
                   token_denom moved with the free rows

A case that passed its own assertion but fails any of these is a FAIL. The
readings behind every check go into the run's evidence file.

One more check is REPORTED but does not decide the verdict, because the
fullnodes are observers, not part of a transfer:

      fullnode     each successful transaction is in fullnode_transactions
                   (accepted) or fullnode_invalid_transactions (rejected, with
                   the reason) on EVERY fullnode. Each one subscribes to all
                   published transactions (core/core.go, -fullnode) and
                   validates them on its own, with several workers in parallel
                   and up to 3 attempts ~6s apart, so two transactions on the
                   same token close together can be checked out of order and
                   rejected with a previous-transaction mismatch. That is a
                   fullnode finding, and this shows which case, which
                   transaction, which fullnode and why. Fullnodes reaching
                   different verdicts on the same transaction is reported as
                   a disagreement - a finding in itself.
"""

import re
import time

import db_client as db
import rubix_client as rc

SETTLE_SECONDS = 30          # how long to wait for a transaction row to land
FULLNODE_HOSTS = []          # set by test_runner from hosts.txt (role fullnode)
FULLNODE_WAIT = 30           # a fullnode retries ~6s, then may be queued
VERDICT_CHECKS = ("persisted", "conserved", "no_locks", "rows_valid")
_HELD = ("free", "locked", "pledged", "committed", "burnt_for_ft")


def participants(unit):
    """[(role, entry)] - each DID once, quorums included."""
    seen, out = set(), []
    for role, entries in (("quorum", unit.quorums), ("sender", unit.senders),
                          ("receiver", unit.receivers)):
        for e in entries:
            if e["did"] not in seen:
                seen.add(e["did"])
                out.append((role, e))
    return out


def _capture(host, did):
    """The row snapshot, or None when the database cannot be read (an
    infrastructure problem, reported as such - never a verdict)."""
    try:
        return db.capture(host, did)
    except Exception:
        return None


def _capture_all(parts):
    """{did: snapshot} for every participant, read in parallel - a ladder
    case has 200 of them, and one after another took minutes per side."""
    from concurrent.futures import ThreadPoolExecutor
    entries = [e for _r, e in parts]
    if not entries:
        return {}
    with ThreadPoolExecutor(max_workers=min(32, len(entries))) as ex:
        snaps = list(ex.map(lambda e: _capture(e["host"], e["did"]), entries))
    return dict((e["did"], s) for e, s in zip(entries, snaps))


# Nodes a case picks for itself after begin() read the unit's (FAIL-01's trio):
# {test_id: [(role, entry, rows before)]}. Until 2026-11-05 FAIL-01's check read
# the unit's seats, which it never uses, and so checked no operation at all.
JOINED = {}


def join(test_id, role, entry):
    """Name a node the case is about to use. Its rows are read now, as begin()
    read the unit's, and finish() checks it like the unit's own participants -
    so call it before the case's first operation on it."""
    have = JOINED.setdefault(test_id, [])
    if all(e["did"] != entry["did"] for _r, e, _s in have):
        have.append((role, entry, _capture(entry["host"], entry["did"])))


def begin(unit):
    state = {"op_index": len(rc.OPS), "before": {}, "started": time.time()}
    state["before"] = _capture_all(participants(unit))
    return state


def _held(snap):
    return sum(snap["totals"].get(k, 0.0) for k in _HELD)


def _wait_for_rows(ops, host_of):
    """Wait until every successful transaction is recorded on the sender's node
    and credited to the receiver on its node (db.received - a `transactions` row
    there can come from the pledge of the token's previous hop instead).
    Returns {txid: {host: found}}."""
    want, credit = {}, {}           # credit: {txid: {host: the receiver DID}}
    for op in ops:
        if op["kind"] != "tx" or not op["status"] or not op["txid"]:
            continue
        hosts = set()
        if op["initiator"] in host_of:
            hosts.add(host_of[op["initiator"]])
        if op["owner"] and op["owner"] != op["initiator"] and op["owner"] in host_of:
            hosts.add(host_of[op["owner"]])
            credit.setdefault(op["txid"], {})[host_of[op["owner"]]] = op["owner"]
        want[op["txid"]] = dict((h, False) for h in hosts)
    deadline = time.time() + SETTLE_SECONDS
    while True:
        # One query per node for all of its missing transactions, not one per
        # transaction: a ladder case makes hundreds.
        missing, uncredited = {}, {}
        for txid, hosts in want.items():
            for h, found in hosts.items():
                if found:
                    continue
                did = credit.get(txid, {}).get(h)
                if did:
                    uncredited.setdefault(h, []).append((txid, did))
                else:
                    missing.setdefault(h, []).append(txid)
        for h, ids in missing.items():
            try:
                for txid in db.transactions_present(h, ids):
                    want[txid][h] = True
            except Exception:
                pass
        for h, pairs in uncredited.items():
            try:
                for txid, _did in db.received(h, pairs):
                    want[txid][h] = True
            except Exception:
                pass
        if all(all(v.values()) for v in want.values()) or time.time() > deadline:
            return want
        time.sleep(2)


# Evidence a case adds itself (e.g. the fullnode comparison), keyed by Test ID.
EXTRA = {}


def attach(test_id, key, data):
    """Let a case put its own readings into the evidence file."""
    EXTRA.setdefault(test_id, {})[key] = data


def role_labels(unit):
    """{host: "sender" / "receiver 2" / "quorum" ...} - how the report names
    machines, instead of IP addresses."""
    labels = {}
    for role, entries in (("quorum", unit.quorums), ("sender", unit.senders),
                          ("receiver", unit.receivers)):
        for i, e in enumerate(entries):
            name = role if len(entries) == 1 else "{} {}".format(role, i + 1)
            labels.setdefault(e["host"], name)
    return labels


def plain(text, labels):
    """Replace a participant's IP address in a case's own wording with the role
    it played. Hosts that are not participants keep their address: a fleet-wide
    case (GEN-IN-15 and the like) has no roles, and the host IS the finding."""
    text = text or ""
    for host in sorted(labels, key=len, reverse=True):
        # "quorum 192.168.1.5" -> "the quorum", not "quorum the quorum"
        text = re.sub(r"\b(?:the\s+)?(?:quorum|sender|receiver)s?\s+" + re.escape(host) + r"\b",
                      "the " + labels[host], text)
        text = re.sub(re.escape(host) + r"\b", "the " + labels[host], text)
    return text


# Refusals with a known cause in the product, recognised by their text so a
# case's note says what they are instead of each run rediscovering them.
# (marker in the node's message, short label for the Note column, full
# explanation for the end-of-run summary). Markers are the start of a phrase,
# so a message cut short still counts. Lines are those of the fleet's build,
# vaishnav/custom-testnet @ 532c413b (re-checked 2026-10-29). The minter
# allowlist refusal on second-hand part tokens is fixed in that build (f890aa01,
# 257a9e9d, 4601dd04); the one listed below is a whole faucet token (R-31).
KNOWN_PRODUCT_BUGS = (
    ("failed to get quorum DID for t",
     "ex-quorum cannot spend tokens it pledged (checks.go:309)",
     "the sender was a quorum earlier and is spending a token it pledged then, now "
     "unpledged and Free; core looks that token up in the CURRENT transaction's "
     "pledges instead of the pledge transaction (core/consensus/checks.go:309, "
     "FindDIDByTokenID(txnInfo.Quorums ...)), so it always refuses"),
    ("is marked unpledged but not found in quorum tokens",
     "unpledged token not in its pledge transaction (checks.go:298)",
     "the token's last chain entry is an unpledge pointing at a pledge transaction, "
     "and that transaction's quorum tokens do not list it (core/consensus/checks.go:298), "
     "so every transfer of the token is refused, under any load - the earlier branch "
     "of the ex-quorum check (checks.go:309)"),
    ("ValidateMinterAllowlist: token",
     "faucet token's minter read as another DID (minter_allowlist.go:250)",
     "a whole token inside the faucet DID's allowlisted range is refused because the "
     "quorum takes a different DID as its minter (core/consensus/minter_allowlist.go:250); "
     "on 2026-11-03 the same token, 60001_103300, was refused naming the same DID at "
     "100 and at 500 senders, so it follows that token, not the load"),
    ("invalid epoch",
     "zero clock tolerance (checks.go:62)",
     "the quorum rejects a transaction stamped even a second ahead of its own clock "
     "(core/consensus/checks.go:62, Epoch > time.Now(), whole seconds), so a sender "
     "whose clock runs a fraction of a second ahead of its quorum's is refused "
     "whenever a second ticks over between the two readings"),
    ("deadlock detected (SQLSTATE 40P01)",
     "token_denom deadlock on concurrent splits (Go map order)",
     "two splits or pledges at once on one DID - a quorum pledging fractional amounts "
     "for several transfers, or one wallet deploying or minting several things - "
     "update its token_denom rows one by one in Go map order, which is random "
     "(core/wallet/persist_genesis_tx.go:209, post_consensus_persistence.go:672, :703), so "
     "Postgres finds a lock cycle and kills one. Sorting the denominations before the "
     "updates removes it. A pledge also decrements token_denom in a second DB "
     "transaction after the pledge itself is committed (core/pledge_v2.go:287): when "
     "that one fails, the counter stays above the real Free tokens"),
    ("so once again genesis transaction is not allowed",
     "NFT/SC operation sent as a new deploy (transaction_builder.go:369)",
     "the sending node did not hold the token in its own tokens table, so the "
     "transaction builder treated the execute/transfer as a DEPLOY of that ID with no "
     "previous transaction (core/transaction_builder.go:369); a quorum that has seen "
     "the token refuses it, one that has not accepts a second genesis "
     "(core/consensus/checks.go:841) which the fullnodes then reject"),
    ("did not exist with the peer",
     "peer unreachable, error swallowed (ipfsport/peer.go:205)",
     "the node could not reach the other node over IPFS at all - on 2026-10-22 a node "
     "left deaf by an IPFS auto-restart, which never re-registers its p2p listener "
     "(core/ipfs_recovery.go; controller/p2p-check.sh finds them). SendJSONRequest "
     "redeclares err inside its retry loop (core/ipfsport/peer.go:205), so after every "
     "attempt fails it returns nil with an empty answer, which getPeer reads as 'the DID "
     "is not on that peer' (core/peer.go:200)"),
    ("transaction amount exceeds 3 decimal places",
     "float sum of contract values (parts.go:55)",
     "a multi-contract request is checked on the float sum of its values "
     "(core/parts/parts.go:55-58): 0.1 + 0.2 = 0.30000000000000004 fails the 3dp check"),
)
KNOWN_BUG_EXPLANATION = dict((label, words) for _m, label, words in KNOWN_PRODUCT_BUGS)


def known_bug_refusals(ops):
    """{short label: count} for refused operations whose message is a known bug."""
    out = {}
    for o in ops:
        if o.get("kind") != "tx" or o.get("status"):
            continue
        for marker, label, _words in KNOWN_PRODUCT_BUGS:
            if marker in (o.get("message") or ""):
                out[label] = out.get(label, 0) + 1
                break
    return out


def explain_fullnode_reason(reason):
    """A rejection reason in a few plain words."""
    r = reason or ""
    if "chain mismatch" in r or "TokenChainIntigrityCheck" in r:
        return "prev-txn mismatch, fullnode behind"
    if "marked unpledged but not found" in r:
        return "unpledged token not in its pledge txn"
    if "signature" in r.lower():
        return "signature check failed"
    if "minter" in r.lower() or "allowlist" in r.lower():
        return "minter allowlist rejected the token"
    return re.sub(r"\s+", " ", r.replace("failed to validate transaction:", "")).strip()[:120]


_INVARIANT_PLAIN = (
    ("NO chain row", "a new token has no history record (tokenchain row)"),
    ("not a legal denomination", "a token holds a value no real token can have"),
    ("value changed in place", "a token's value was changed in place"),
    ("parent is still Free", "a token was split but its parent is still spendable - the same value exists twice"),
    ("token_denom moved", "the denomination counter (token_denom) disagrees with the actual tokens"),
)


def _plain_invariant(problem):
    for key, words in _INVARIANT_PLAIN:
        if key in problem:
            return words
    return problem[:120]


# What each database check read, in plain words - in the evidence and the PDF.
CHECK_HOW = {
    "db": "read every participant's rows in `tokens` and `tokenchain` on its own node before the "
          "case and after it",
    "persisted": "each accepted transaction's ID looked up in `transactions` on the sender's node, and a "
                 "`transaction_units` row crediting the receiver's DID looked up on the receiver's node",
    "conserved": "each participant's held RBT (its `tokens` rows Free, Locked, Committed, Pledged, "
                 "QuorumPledged, BurntForFT) summed before and after; the change compared with what came "
                 "in and went out in the case's transactions",
    "no_locks": "each participant's Locked RBT rows in `tokens` compared before and after",
    "rows_valid": "every changed row checked: a new token has a `tokenchain` row, its value is a legal "
                  "token value (1, 0.5, 0.1, 0.05, 0.01, 0.005, 0.001), a split parent is no longer Free, "
                  "no value changed in place, the `token_denom` counters moved with the Free rows",
    "fullnode": "each accepted transaction looked up on every fullnode: `fullnode_transactions` "
                "(accepted) and `fullnode_invalid_transactions` (rejected, with the reason)",
}


def finish(tid, unit, state, result):
    """Run the checks. Returns (result, evidence). The note it writes is plain
    language; the exact readings go into the evidence file."""
    parts = participants(unit)
    labels = role_labels(unit)
    # The name the case gave a DID it named itself (Q, A (payer), H3 (holder)):
    # the host's label alone gives two DIDs of one node the same name.
    named = {}
    for role, e, snap in JOINED.pop(tid, []):
        named.setdefault(e["did"], role)
        if all(p["did"] != e["did"] for _r, p in parts):
            parts.append((role, e))
            labels.setdefault(e["host"], role)
        # A quorum the case set up itself is also in the unit's quorum list
        # (issue_kit appends it to ctx.quorum_hosts, the same list), which
        # begin() read while it was still empty: its rows from join() are the
        # "before". Until 2026-12-01 every issue/PR check's quorum read as
        # "could not read the database".
        if state["before"].get(e["did"]) is None:
            state["before"][e["did"]] = snap
    dids = set(e["did"] for _r, e in parts)
    host_of = dict((e["did"], e["host"]) for _r, e in parts)
    role_of = dict((d, named.get(d) or labels.get(h, h)) for d, h in host_of.items())
    ops = [o for o in rc.OPS[state["op_index"]:]
           if o["initiator"] in dids or o["owner"] in dids]

    evidence = {
        "case": tid, "unit": unit.name,
        "participants": [{"role": named.get(e["did"]) or labels.get(e["host"], r), "host": e["host"],
                          "did": e["did"]} for r, e in parts],
        "operations": ops, "wallets": {}, "checks": [],
    }
    checks = evidence["checks"]
    passed, actual, note = result
    actual, note = plain(actual, labels), plain(note, labels)

    def done(extra_note=""):
        evidence.update(EXTRA.pop(tid, {}))
        n = note + (" | " if note and extra_note else "") + extra_note
        return (passed, actual, n), evidence

    if not parts:
        checks.append({"check": "db", "ok": None,
                       "detail": "no participants of its own - the case reads the fleet itself"})
        return done()

    found = _wait_for_rows(ops, host_of)
    after = _capture_all(parts)

    unreadable = sorted(set(role_of[d] for d in dids
                            if state["before"].get(d) is None or after.get(d) is None))
    if unreadable:
        checks.append({"check": "db", "ok": None,
                       "detail": "could not read the database of the {} - the database "
                                 "checks are incomplete (a lab problem, not a verdict)".format(
                                     ", ".join(unreadable))})

    tx = [o for o in ops if o["kind"] == "tx"]
    tx_ok = [o for o in tx if o["status"]]
    funding = [o for o in tx_ok if o["initiator"] not in dids]
    host_role = dict((h, labels.get(h, h)) for h in set(host_of.values()))
    known = known_bug_refusals(tx)
    if known:
        evidence["known_bug_refusals"] = known

    # persisted
    no_id = [o for o in tx_ok if not o["txid"]]
    by_tx = dict((o["txid"], o) for o in tx_ok if o["txid"])

    def _gap(txid, h):
        # Name the DID that lacks the record, not only its node: a receiver
        # can share its node with a quorum (chain/FAIL-AFTER-SIGNING's C).
        o = by_tx.get(txid) or {}
        own, ini = o.get("owner"), o.get("initiator")
        if own and own != ini and host_of.get(own) == h:
            return "not credited to {}".format(role_of.get(own, host_role.get(h, h)))
        if ini and host_of.get(ini) == h:
            return "no record on {}'s node".format(role_of.get(ini, host_role.get(h, h)))
        return "missing from the {}'s records".format(host_role.get(h, h))

    missing = [(txid, [_gap(txid, h) for h, ok in hosts.items() if not ok])
               for txid, hosts in found.items() if not all(hosts.values())]
    if tx_ok:
        if not missing and not no_id:
            detail = "every transaction that went through is recorded by both sides"
        else:
            bits = ["{} transaction(s) that went through are not recorded: {}".format(
                        len(missing), ", ".join(sorted(set(r for _t, rs in missing for r in rs))))
                    ] if missing else []
            if no_id:
                bits.append("{} reported success but gave no transaction ID".format(len(no_id)))
            detail = "; ".join(bits)
        checks.append({"check": "persisted", "ok": not missing and not no_id, "detail": detail,
                       "missing": [t for t, _r in missing]})

    readable = [d for d in dids if state["before"].get(d) and after.get(d)]
    for d in readable:
        b, a = state["before"][d], after[d]
        d_ = db.diff(b, a)
        evidence["wallets"][d] = {
            "role": role_of[d], "host": host_of[d],
            "before": dict((k, round(v, 3)) for k, v in b["totals"].items()),
            "after": dict((k, round(v, 3)) for k, v in a["totals"].items()),
            "changes": db.describe_diff(d_),
            # Row by row: which token, its value, whole or part, status before -> after.
            "rows": db.explain_diff(d_, b, a),
        }

    if readable and not unreadable:
        # conserved
        came_in = sum(o["rbt"] for o in tx_ok if o["initiator"] not in dids and o["owner"] in dids)
        went_out = sum(o["rbt"] for o in tx_ok if o["initiator"] in dids
                       and o["owner"] and o["owner"] not in dids)
        moved = sum(_held(after[d]) - _held(state["before"][d]) for d in readable)
        expected = came_in - went_out
        tol = 0.002 + 0.001 * len(tx_ok)
        ok = abs(moved - expected) <= tol
        if ok:
            detail = ("value balanced ({:+.3f} RBT came in from the faucet)".format(came_in)
                      if came_in else "value balanced")
        else:
            detail = ("value does NOT balance: the participants' RBT changed by {:+.3f}, but "
                      "{:+.3f} should have ({:.3f} came in, {:.3f} went out)".format(
                          moved, expected, came_in, went_out))
        checks.append({"check": "conserved", "ok": ok, "detail": detail,
                       "moved": round(moved, 3), "expected": round(expected, 3)})

        # no_locks
        leaked = dict((d, after[d]["totals"].get("locked", 0) - state["before"][d]["totals"].get("locked", 0))
                      for d in readable)
        leaked = dict((d, v) for d, v in leaked.items() if v > 0.0015)
        checks.append({
            "check": "no_locks", "ok": not leaked,
            "detail": "nothing left locked" if not leaked else "; ".join(
                "{:.3f} RBT left LOCKED on the {}".format(v, role_of[d]) for d, v in leaked.items())})

        # rows_valid. A token_denom counter that disagrees with the free rows
        # is the KNOWN PRODUCT BUG (a pledge decrements the counter in a second
        # DB transaction that can fail, and concurrent splits update the rows in
        # Go map order and deadlock - core/pledge_v2.go:287,
        # persist_genesis_tx.go:209). It conserves value, so on its own it does
        # not fail the case; it is still reported. Any OTHER inconsistency does.
        problems = []
        for d in readable:
            for p_ in db.check_invariants(db.diff(state["before"][d], after[d]), after[d]):
                problems.append((role_of[d], p_))
        real = [(r, p_) for r, p_ in problems if "token_denom moved" not in p_]
        drift = [(r, p_) for r, p_ in problems if "token_denom moved" in p_]
        plain_real = sorted(set("{} (on the {})".format(_plain_invariant(p_), r) for r, p_ in real))
        plain_drift = sorted(set("the denomination counter (token_denom) disagrees with the "
                                 "actual tokens (on the {})".format(r) for r, _p in drift))
        if real:
            detail = "; ".join(plain_real[:3])
        elif drift:
            detail = "KNOWN PRODUCT BUG - " + "; ".join(plain_drift[:2])
        else:
            detail = "wallet records consistent"
        checks.append({
            "check": "rows_valid", "ok": not real, "detail": detail,
            "raw": [p_ for _r, p_ in problems][:20]})

    fullnode = _fullnode_check(tx_ok)
    if fullnode:
        checks.append(fullnode)
    for c in checks:
        c.setdefault("how", CHECK_HOW.get(c["check"], ""))

    failed = [c for c in checks if c["ok"] is False and c["check"] in VERDICT_CHECKS]

    # One plain sentence, in the order a reader asks: what happened, did it
    # stick, does the money add up, anything stuck, what the fullnode made of it.
    words = []
    if tx:
        refused = len(tx) - len(tx_ok)
        words.append("{} transaction(s){}: {}".format(
            len(tx),
            " incl. {} faucet top-up(s)".format(len(funding)) if funding else "",
            "all went through" if not refused else
            "{} went through, {} refused".format(len(tx_ok), refused)))
        for why, n in known.items():
            words.append("KNOWN PRODUCT BUG behind {} of the refusals: {}".format(n, why))
    for c in checks:
        if c["check"] in ("persisted", "conserved", "no_locks", "rows_valid", "fullnode", "db"):
            words.append(c["detail"])
    # The full sentence goes to the evidence file; the report shows the short
    # DB / Fullnode columns (short_db, short_fullnode) and keeps Note for the
    # case's own words.
    evidence["db_summary"] = "Database: " + "; ".join(words) + "." if words else ""
    if failed and passed is True:
        passed = False
        actual = (actual or "") + " - but the database check failed: " + \
            "; ".join(c["detail"] for c in failed)
    return done()


def short_name(fullnode):
    """".101" for 192.168.1.101 (or 192.168.1.101:20000) - how notes name a fullnode."""
    return "." + str(fullnode).split(":")[0].split(".")[-1]


def fullnode_outcome(txids, wait=None):
    """What each fullnode did with these transactions:
    {fullnode: (accepted set, {txid: reason} rejected, [txid] not seen, error)}.
    Waits up to `wait` seconds (default FULLNODE_WAIT) for every fullnode to
    accept or reject every one. A fullnode whose database cannot be read has
    the reason as `error` (otherwise None) and no verdicts."""
    ids = [t for t in txids if t]
    state = dict((fn, {"accepted": set(), "rejected": {}, "error": None}) for fn in FULLNODE_HOSTS)
    deadline = time.time() + (FULLNODE_WAIT if wait is None else wait)
    while True:
        for fn, st in state.items():
            todo = [t for t in ids if t not in st["accepted"] and t not in st["rejected"]]
            if st["error"] or not todo:
                continue
            try:
                for (tid,) in db.query(fn, "SELECT id FROM fullnode_transactions WHERE id = ANY(%s)",
                                       (todo,)):
                    st["accepted"].add(tid)
                for tid, reason in db.query(
                        fn,
                        "SELECT transaction->>'ID', reason FROM fullnode_invalid_transactions "
                        "WHERE transaction->>'ID' = ANY(%s)", (todo,)):
                    st["rejected"][tid] = reason
            except Exception as e:
                st["error"] = "{}: {}".format(type(e).__name__, e)
        waiting = any(not st["error"] and len(st["accepted"]) + len(st["rejected"]) < len(ids)
                      for st in state.values())
        if not waiting or time.time() > deadline:
            break
        time.sleep(3)
    return dict((fn, (st["accepted"], st["rejected"],
                      [t for t in ids if t not in st["accepted"] and t not in st["rejected"]],
                      st["error"])) for fn, st in state.items())


def _fullnode_check(tx_ok):
    """Where each successful transaction ended up on every fullnode."""
    ids = [o["txid"] for o in tx_ok if o["txid"]]
    if not ids or not FULLNODE_HOSTS:
        return None
    outcome = fullnode_outcome(ids)
    readable = dict((fn, o) for fn, o in outcome.items() if not o[3])
    unreadable = sorted(fn for fn, o in outcome.items() if o[3])
    if not readable:
        return {"check": "fullnode", "ok": None,
                "detail": "no fullnode database readable: " + "; ".join(
                    "{} ({})".format(short_name(fn), outcome[fn][3]) for fn in unreadable)}

    # Per transaction, over every readable fullnode: accepted only if all
    # accepted, rejected if any rejected, else not seen (yet).
    status, rejected, disagree = {}, {}, []
    for t in ids:
        verdicts = set()
        for fn, (acc, rej, _unseen, _err) in readable.items():
            verdicts.add("accepted" if t in acc else "rejected" if t in rej else "not seen")
            if t in rej:
                rejected.setdefault(t, rej[t])
        status[t] = ("rejected" if "rejected" in verdicts else
                     "not seen" if "not seen" in verdicts else "accepted")
        if "accepted" in verdicts and "rejected" in verdicts:
            disagree.append(t)
    per = dict((fn, {"accepted": len(acc), "rejected": rej, "not_seen": unseen})
               for fn, (acc, rej, unseen, _err) in readable.items())

    if all(not p["rejected"] and not p["not_seen"] for p in per.values()):
        detail = "all {} fullnode(s) accepted {} of {}".format(len(per), len(ids), len(ids))
    else:
        bits = []
        for fn in sorted(per):
            p = per[fn]
            bit = "{} accepted {}/{}".format(short_name(fn), p["accepted"], len(ids))
            if p["rejected"]:
                bit += ", REJECTED {} ({})".format(len(p["rejected"]), "; ".join(sorted(set(
                    explain_fullnode_reason(r) for r in p["rejected"].values()))))
            if p["not_seen"]:
                bit += ", {} not seen after {}s".format(len(p["not_seen"]), FULLNODE_WAIT)
            bits.append(bit)
        detail = "fullnodes: " + "; ".join(bits)
    if disagree:
        detail = "fullnodes DISAGREE on {} transaction(s) - {}".format(len(disagree), detail)
    if unreadable:
        detail += "; not readable: {}".format(", ".join(short_name(fn) for fn in unreadable))

    any_unseen = any(v == "not seen" for v in status.values())
    return {"check": "fullnode",
            "ok": (not rejected) if not any_unseen else (False if rejected else None),
            "detail": detail, "rejected": rejected, "status": status,
            "per_fullnode": per, "disagree": disagree, "unreadable": unreadable}


# ---------------------------------------------------------------------------
# The same case with and without delay
#
# Every case that makes transfers is run twice by the runner: first WITHOUT
# delay (pacing off for its DIDs - the product's raw behaviour), then WITH
# delay (each DID waits for the fullnode to process its previous transaction).
# The fullnode's verdict on each transfer is compared between the two runs.
# Transfers are matched by who sent to whom, the amount, and the order they
# came in (faucet top-ups are left out - the two runs need different amounts).
# ---------------------------------------------------------------------------

BUCKETS = (
    ("both", "accepted both ways"),
    ("only_with_delay", "accepted only with delay - the fullnode falls behind when the token "
                        "moves again too soon"),
    ("only_without_delay", "accepted only without delay - unexpected"),
    ("neither", "rejected both ways - not a timing problem"),
    ("not_seen", "not seen by the fullnode in one or both runs"),
    ("unmatched", "made in only one of the two runs"),
)


def made_transfers(evidence):
    return any(o["kind"] == "tx" and o["status"] and o["txid"]
               for o in evidence.get("operations", []))


def _keyed_transfers(evidence):
    """{(from-role, to-role, amount, n): op} for the case's own transfers."""
    roles = dict((p_["did"], p_["role"]) for p_ in evidence.get("participants", []))
    seen, out = {}, {}
    for o in evidence.get("operations", []):
        if o["kind"] != "tx" or not o["status"] or not o["txid"] or o["initiator"] not in roles:
            continue
        base = (roles[o["initiator"]], roles.get(o["owner"], "outside DID"), round(o["rbt"], 3))
        seen[base] = seen.get(base, 0) + 1
        out[base + (seen[base],)] = o
    return out


def _fullnode_status(evidence):
    status, reasons = {}, {}
    for c in evidence.get("checks", []):
        if c.get("check") == "fullnode":
            status.update(c.get("status") or {})
            reasons.update(c.get("rejected") or {})
    return status, reasons


def compare_runs(without, with_):
    """Match the two runs' transfers and bucket the fullnode's verdicts.
    Returns (rows, counts, text)."""
    a, b = _keyed_transfers(without), _keyed_transfers(with_)
    sa, ra = _fullnode_status(without)
    sb, rb = _fullnode_status(with_)
    rows, counts = [], dict((k, 0) for k, _w in BUCKETS)
    neither_reasons = set()
    for key in list(a) + [k for k in b if k not in a]:
        oa, ob = a.get(key), b.get(key)
        va = sa.get(oa["txid"], "not seen") if oa else None
        vb = sb.get(ob["txid"], "not seen") if ob else None
        if oa is None or ob is None:
            bucket = "unmatched"
        elif va == "accepted" and vb == "accepted":
            bucket = "both"
        elif vb == "accepted" and va == "rejected":
            bucket = "only_with_delay"
        elif va == "accepted" and vb == "rejected":
            bucket = "only_without_delay"
        elif va == "rejected" and vb == "rejected":
            bucket = "neither"
            neither_reasons.add(explain_fullnode_reason(rb.get(ob["txid"], "")))
        else:
            bucket = "not_seen"
        counts[bucket] += 1
        rows.append({
            "transfer": "{} -> {}, {} RBT, #{}".format(*key),
            "without_delay": {"txid": oa["txid"] if oa else None, "fullnode": va,
                              "reason": ra.get(oa["txid"]) if oa else None},
            "with_delay": {"txid": ob["txid"] if ob else None, "fullnode": vb,
                           "reason": rb.get(ob["txid"]) if ob else None},
            "outcome": dict(BUCKETS)[bucket],
        })
    total = len(rows)
    parts = ["{} {}".format(counts[k], w) for k, w in BUCKETS if counts[k]]
    text = "Fullnode, same case without and with delay ({} transfer(s)): {}".format(
        total, "; ".join(parts) if parts else "nothing to compare")
    if neither_reasons:
        text += " (reason: {})".format("; ".join(sorted(neither_reasons)))
    return rows, counts, text


# ---------------------------------------------------------------------------
# Short report columns
# ---------------------------------------------------------------------------

def _runs(evidence):
    """[(mode label, run evidence)] - one run, or the two of a combined case."""
    runs = evidence.get("runs")
    if runs:
        return [("w/o delay" if r.get("mode") == "without delay" else "with delay", r)
                for r in runs]
    return [("", evidence)]


def short_db(evidence):
    """The DB column: "ok", or which checks failed, per mode when they differ."""
    out = []
    for label, run in _runs(evidence):
        checks = [c for c in run.get("checks", []) if c.get("check") != "fullnode"]
        bad = [c for c in checks if c.get("ok") is False]
        unread = [c for c in checks if c.get("ok") is None and c.get("check") == "db"
                  and "no participants" not in c.get("detail", "")]
        if not checks or all(c.get("check") == "db" and "no participants" in c.get("detail", "")
                             for c in checks):
            text = "-"
        elif bad:
            text = "; ".join("{}: {}".format(c["check"], c["detail"]) for c in bad)
        elif unread:
            text = "incomplete: " + unread[0]["detail"]
        else:
            text = "ok"
        out.append((label, text))
    if len(set(t for _l, t in out)) == 1:
        return out[0][1]
    return " | ".join("{}: {}".format(l, t) for l, t in out)


def short_fullnode(evidence):
    """The Fullnode column: accepted / rejected (why) / not seen, per mode."""
    out = []
    for label, run in _runs(evidence):
        fn = [c for c in run.get("checks", []) if c.get("check") == "fullnode"]
        if not fn:
            continue
        c = fn[0]
        st = c.get("status") or {}
        if not st:
            out.append((label, c.get("detail", "")))
            continue
        acc = sum(1 for v in st.values() if v == "accepted")
        rej = c.get("rejected") or {}
        unseen = sum(1 for v in st.values() if v == "not seen")
        per = c.get("per_fullnode") or {}
        bits = ["{}/{} accepted{}".format(acc, len(st),
                                          " by all {}".format(len(per)) if len(per) > 1 else "")]
        if rej:
            by = sorted(short_name(f) for f, p in per.items() if p.get("rejected"))
            bits.append("{} rejected ({}){}".format(
                len(rej), "; ".join(sorted(set(explain_fullnode_reason(r) for r in rej.values()))),
                " by " + ", ".join(by) if by and len(per) > 1 else ""))
        if c.get("disagree"):
            bits.append("fullnodes DISAGREE on {}".format(len(c["disagree"])))
        if unseen:
            bits.append("{} not seen in {}s".format(unseen, FULLNODE_WAIT))
        if c.get("unreadable"):
            bits.append("not readable: {}".format(", ".join(short_name(f) for f in c["unreadable"])))
        out.append((label, ", ".join(bits)))
    if not out:
        return "-"
    if len(out) == 1 or len(set(t for _l, t in out)) == 1:
        text = out[0][1]
    else:
        text = " | ".join("{}: {}".format(l, t) for l, t in out)
    counts = (evidence.get("fullnode_comparison") or {}).get("counts") or {}
    if counts.get("only_with_delay"):
        text += " | {} accepted only WITH delay (fullnode falls behind)".format(
            counts["only_with_delay"])
    if counts.get("only_without_delay"):
        text += " | {} accepted only without delay".format(counts["only_without_delay"])
    # A "with delay" result only means something for transfers that really
    # waited for the fullnode.
    for _label, run in _runs(evidence):
        if run.get("mode") != "with delay":
            continue
        paced_ops = [o for o in run.get("operations", []) if o.get("pacing")]
        unpaced = [o for o in paced_ops if o["pacing"] in ("timed out", "gave up")]
        if unpaced:
            text += " | {} of {} 'with delay' transfers NOT really paced (fullnode >{}s behind)".format(
                len(unpaced), len(paced_ops), rc.PACE_TIMEOUT)
    return text


def short_known_bugs(evidence):
    """One line for refusals with a known product cause, or ""."""
    counts = {}
    for _mode, run in _runs(evidence):
        for label, n in (run.get("known_bug_refusals") or {}).items():
            counts[label] = counts.get(label, 0) + n
    if not counts:
        return ""
    return "KNOWN PRODUCT BUG behind {} refusal(s): {} - not a lab error, not a capacity limit.".format(
        sum(counts.values()),
        "; ".join("{}x {}".format(n, label) for label, n in
                  sorted(counts.items(), key=lambda kv: -kv[1])))


def _status(result):
    passed = result[0]
    if isinstance(passed, str) and passed == "SKIP":
        return "SKIP"
    return "PASS" if passed is True else "FAIL"


def combine(tid, r_without, e_without, r_with, e_with):
    """One report row from the two runs. The case passes only if it passes
    both ways; the fullnode comparison is reported alongside."""
    rows, counts, text = compare_runs(e_without, e_with)
    s1, s2 = _status(r_without), _status(r_with)
    if s1 == "SKIP" and s2 == "SKIP":
        passed = r_without[0]
    else:
        passed = s1 != "FAIL" and s2 != "FAIL"
    actual = "Without delay: {} {}. With delay: {} {}.".format(
        s1, r_without[1] or "", s2, r_with[1] or "")
    # The case's own words only; the fullnode comparison has its own column.
    n1, n2 = (r_without[2] or "").strip(), (r_with[2] or "").strip()
    if n1 == n2:
        note = n1
    else:
        note = " | ".join(p_ for p_ in ("Without delay: " + n1 if n1 else "",
                                         "With delay: " + n2 if n2 else "") if p_)
    for e, mode in ((e_without, "without delay"), (e_with, "with delay")):
        e["mode"] = mode
        for c in e.get("checks", []):
            c["mode"] = mode
    evidence = {
        "case": tid, "unit": e_without.get("unit"),
        "participants": e_without.get("participants", []),
        "fullnode_comparison": {"counts": counts, "transfers": rows, "summary": text},
        "runs": [e_without, e_with],
        "checks": e_without.get("checks", []) + e_with.get("checks", []),
    }
    return (passed, actual, note), evidence

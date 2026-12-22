#!/usr/bin/env python3
"""
chain_cases.py - Rubix keeps no single chain. Every token has its own chain,
and every node that touches a token keeps its OWN copy of it: the owner, each
receiver, each quorum that checked or pledged it, the fullnodes. Nothing makes
those copies agree except the syncing done during a transfer. These checks go
after the code paths where the copies drift apart, read on the fleet's build
(vaishnav/custom-testnet-Nov-30, c7a9bd05):

  core/pledge_v2.go:241-281   while signing, the quorum writes the transfer into
                              ITS copy of every transferred token's chain, in
                              the same database transaction as its pledge -
                              before the sender has finished. Nothing undoes
                              either when the sender then fails (no rollback
                              path exists), and the quorum's `tokens` row is not
                              moved with its chain.
  core/consensus/checks.go:805-960  a quorum checks a token against its own copy
                              and fills a gap from the SENDER only; when the
                              sender's last transaction is anywhere in its copy
                              it skips the fill (core/sync.go:548-558) and then
                              refuses unless its copy ENDS there.
  core/sync.go:588-615        a quorum that never saw a token takes the sender's
                              chain on trust: only each entry's link to the one
                              before it is checked.
  core/sync.go:318-325, :611-625  a copy that does not match the start of the
                              incoming chain is a "FORK DETECTED" - logged, and
                              the sync still reports success.
  core/transaction.go:781-819 a receiver fills its copy from the sender (all
                              tokens in one request, 30 s, core/sync.go:283),
                              goes on when that fails, then persists against its
                              token row (core/wallet/post_consensus_persistence.go
                              :429-489). A refused receipt is only logged by the
                              sender (core/transaction.go:671-676): its tokens
                              are already Transferred.
  core/callback.go:42-50, core/wallet/pledge.go:490-528  a quorum releases a
                              pledge when a later transaction names the pledged
                              transaction as a token's PREVIOUS one.
  core/sync.go:36-83          what a sender serves: every entry of every
                              requested token's chain with its WHOLE transaction
                              row, info included (every token and pledge of that
                              transaction), in one response - for N tokens that
                              travelled together, N copies of each N-token
                              transaction.

    cd ../full-test
    python3 test_runner.py --cases chain --collect-versions
    python3 test_runner.py --cases chain --only FAIL-AFTER-SIGNING
    python3 validate_cases.py --cases chain           # offline

FAIL = the issue is real on this build (REPRODUCED), PASS = Rubix behaved
correctly, NOT RUN = the lab could not make the set-up. Each case runs alone and
once; no AUDIT-START/END.

What the lab changes: FAIL-AFTER-SIGNING restarts Q's node at set-up (so Q is
the only quorum set up there) and, for ONE payment, holds a lock on the payer's
node's `transaction_units` table (LOCK TABLE ... IN SHARE ROW EXCLUSIVE MODE in
an open database transaction - nothing is written; released when the payment
returns, or after 90 s). If S5 reproduces, its 1 RBT reaches nobody - that is
the finding (custom/lost_rbt.py lists it). HISTORY-SIZE moves 100 to 750 RBT
between pool wallets and tops its quorums up from the faucet.
"""

import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "issues"))

import issue_kit as kit_mod
from issue_kit import ch, db, rc, steps
import case_evidence

# FAIL-AFTER-SIGNING
LOCK_TABLE = "transaction_units"    # written by the payer only after consensus (post_consensus_persistence.go:516)
LOCK_MOST = 90          # seconds the lab holds the lock at most
LOOK_AFTER = 30         # seconds Rubix gets to clean up after the failed payment
RELEASE_WAIT = 120      # seconds Q gets to release its pledge for the failed payment

# HISTORY-SIZE: (step, tokens paid in one transfer, whose history: heaviest / lightest)
RUNGS = [("S2", 100, "heaviest"), ("S3", 250, "heaviest"), ("S4", 250, "lightest"),
         ("S5", 500, "heaviest"), ("S6", 750, "heaviest")]
CANDIDATES = 12         # payers whose tokens' history is measured for a rung
SAMPLE_EVERY = 2        # seconds between memory readings during a transfer
RUNG_BUDGET = 240       # seconds a big transfer's refusal may take and still be gentle
MEMORY_FOLLOWS = 1.5    # heavier history this many times -> memory this many times = it follows


def _short(host):
    return kit_mod.short(host)


# ---------------------------------------------------------------------------
# A lock held on a node's database while Rubix works
# ---------------------------------------------------------------------------

class TableLock(object):
    """LOCK TABLE <table> IN SHARE ROW EXCLUSIVE MODE on one node's database,
    held in an open transaction by a thread of its own - nothing is written.
    Every INSERT into the table waits behind it, and Rubix's own statements give
    up after statement_timeout (20 s, core/config/config.go:43,
    core/storage/storage.go:52). Released by release(), or by itself after
    `most` seconds."""

    def __init__(self, host, table, most=LOCK_MOST):
        self.host, self.table, self.most = host, table, most
        self.ready, self.done = threading.Event(), threading.Event()
        self.error, self.held_s = "", 0.0
        self.thread = None

    def _hold(self):
        conn = None
        try:
            sys.stderr.write("[chain_cases] LOCK on {}: LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE "
                             "(nothing written; released within {}s)\n".format(self.host, self.table, self.most))
            conn = db._connect(self.host, read_only=False)
            with conn.cursor() as cur:
                cur.execute("SET lock_timeout = '10s'")
                cur.execute("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE".format(self.table))
            t0 = time.time()
            self.ready.set()
            self.done.wait(self.most)
            self.held_s = round(time.time() - t0, 1)
        except Exception as e:
            self.error = "{}: {}".format(type(e).__name__, e)
            self.ready.set()
        finally:
            if conn is not None:
                try:
                    conn.rollback()
                    conn.close()
                except Exception:
                    pass

    def take(self):
        """(ok, why): the lock is held when this returns True."""
        self.thread = threading.Thread(target=self._hold, daemon=True)
        self.thread.start()
        self.ready.wait(30)
        if self.error or not self.ready.is_set():
            self.done.set()
            return False, self.error or "the lock was not granted within 30s"
        return True, ""

    def release(self):
        self.done.set()
        if self.thread:
            self.thread.join(15)
        return self.held_s


# ---------------------------------------------------------------------------
# Every node's copy of one token's chain
# ---------------------------------------------------------------------------

def _tip(host, token, fullnode=False):
    """(position, transaction) where the node's copy of the token's chain ends,
    None without a copy, False when the node cannot be read."""
    table = "fullnode_tokenchain" if fullnode else "tokenchain"
    try:
        rows = db.query(host, "SELECT position, transaction_id FROM {} WHERE token_id = %s "
                              "ORDER BY position DESC LIMIT 1".format(table), (token,))
    except Exception:
        return False
    return (int(rows[0][0]), rows[0][1]) if rows else None


def chain_view(named, token):
    """[(name, host, tip)] for the named nodes and the fullnodes."""
    jobs = [(n, h, False) for n, h in named] + [
        ("fullnode " + _short(h), h, True) for h in (case_evidence.FULLNODE_HOSTS or [])]
    tips = kit_mod._parallel(lambda j: (j[0], j[1], _tip(j[1], token, j[2])), jobs, 16)
    return tips


def describe_view(view, ref_name):
    """Where each node's copy of the token's chain ends, in words, against the
    copy of `ref_name` (the token's holder): "A's copy ends at entry 6 (tx
    1a2b3c4d5e); Q's node at entry 7 (tx ef56...) - AHEAD of A's: it has an entry
    A's chain does not; fullnode .101 at entry 5 - behind A's"."""
    ref = next((t for n, _h, t in view if n == ref_name and t), None)
    bits = []
    for n, _h, t in view:
        if t is False:
            bits.append("{}: could not be read".format(n))
        elif t is None:
            bits.append("{}: no copy".format(n))
        else:
            tag = ""
            if ref and n != ref_name and t != ref:
                tag = (" - AHEAD of {}'s: it has an entry {}'s chain does not".format(ref_name, ref_name)
                       if t[0] > ref[0] else
                       " - behind {}'s".format(ref_name) if t[0] < ref[0] else
                       " - ANOTHER transaction than {}'s at that entry: two histories".format(ref_name))
            elif ref and n != ref_name:
                tag = " - same as {}'s".format(ref_name)
            bits.append("{}: entry {} (tx {}){}".format(n, t[0], t[1][:10], tag))
    return "; ".join(bits)


# ---------------------------------------------------------------------------
# A quorum's pledges
# ---------------------------------------------------------------------------

def pledges(e):
    """{(token, transaction): value} the DID holds Pledged - PledgeV2 sets a
    pledged token's transaction_id to the transfer it backs (pledge_v2.go:180-188)."""
    try:
        rows = db.query(e["host"], "SELECT token_id, COALESCE(transaction_id, ''), token_value FROM tokens "
                                   "WHERE did = %s AND token_status = ANY(%s)",
                        (e["did"], [db.PLEDGED, db.QUORUM_PLEDGED]))
    except Exception:
        return None
    return dict(((t, x), float(v)) for t, x, v in rows)


def pledged_for(e, txid):
    got = pledges(e)
    if got is None:
        return None
    return dict((t, v) for (t, x), v in got.items() if x == txid)


def _first_line(lines):
    return lines[-1][:300] if lines else ""


def verdict(run, kit, reproduced, not_reproduced):
    """issue_kit.verdict, with the result written as one plain sentence per step
    that went wrong (the step's "finding"), not the steps' cut summaries."""
    passed, actual, note = kit_mod.verdict(run, kit, reproduced, not_reproduced)
    if passed is False:
        bad = [s for s in run.steps if s.outcome in (steps.WRONG, steps.DAMAGE)]
        actual = "REPRODUCED - " + "; ".join(
            "{} {}: {}".format(s.sid, s.outcome, s.data.get("finding") or steps.clip(s.summary, 160))
            for s in bad)
    return passed, actual, note


# ---------------------------------------------------------------------------
# FAIL-AFTER-SIGNING
# ---------------------------------------------------------------------------

def fail_after_signing(ctx, ci):
    case = "FAIL-AFTER-SIGNING"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        Qs, why = kit.quorum(need=10, role="Qs (set-up quorum)")
        if not Qs:
            return False, why
        # C (a payee) shares Q's node: slots 0-2 hold one DID, so Q needs a node with 2+
        Q, why = kit.quorum(need=10, fresh=True, role="Q (quorum)", min_dids=2)
        if not Q:
            return False, why
        Q2, why = kit.quorum(need=10, role="Q2 (second quorum)")
        if not Q2:
            return False, why
        # B pays T on in S5 - a whole-RBT payment takes the lowest token_id
        # first, so B must hold nothing else
        B, why = kit.empty(None, Qs, role="B (payee)")
        if not B:
            return False, why
        C, why = kit.wallet_on(Q["host"], role="C (payee on Q's node)")
        if not C:
            return False, why
        A0, why = kit.empty(None, Qs, role="A (payer)")
        if not A0:
            return False, why
        # T must have no row yet on B's, Q's (= C's) and Q2's nodes: an older
        # copy there would be another issue (RECEIVE-OLD-COPY), not this one.
        A, why = kit.fill(A0, 1, Qs, why="give A one whole token",
                          clear_of=[B["host"], Q["host"], Q2["host"]])
        if not A:
            return False, why
        ok, why = kit.wire([A, B], Q)
        if not ok:
            return False, why
        T = kit.tokens_of(A)[0]
        p.update(Q=Q, Q2=Q2, A=A, B=B, C=C, T=T,
                 notes=[kit_mod.who(Q, "Q"), kit_mod.who(Q2, "Q2"), kit_mod.who(A, "A"), kit_mod.who(B, "B"),
                        kit_mod.who(C, "C (on Q's node)"), kit_mod.who(Qs, "Qs (set-up only)"),
                        "A holds one whole token, {} - its chain has {} entries, numbered 0 (the mint) to {}; "
                        "Q's node restarted so Q is the only quorum set up there".format(
                            T, A["tokens"][0][1], int(A["tokens"][0][1]) - 1)])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    Q, Q2, A, B, C, T = p["Q"], p["Q2"], p["A"], p["B"], p["C"], p["T"]
    QN = "Q's node (C's too)"

    def view(st, label):
        holder = "B" if p.get("holder") == "B" else "A"
        v = chain_view([("A", A["host"]), ("B", B["host"]), (QN, Q["host"]), ("Q2", Q2["host"])], T)
        st.note("{} - where each node's copy of T's chain ends, against {} (T's holder): {}".format(
            label, holder, describe_view(v, holder)))
        st.data.setdefault("chain_view", []).append(
            {"when": label, "holder": holder, "tips": dict((n, list(t) if t else t) for n, _h, t in v)})
        return v

    def fail_once(st):
        before = pledges(Q) or {}
        kit_mod.afford(Q, 1)
        lock = TableLock(A["host"], LOCK_TABLE)
        ok_lock, why = lock.take()
        if not ok_lock:
            st.skip("the lab could not lock {} on A's node: {}".format(LOCK_TABLE, why))
            return
        t0 = time.time()
        try:
            ok, msg, res = rc.initiate_transaction(A["host"], A["did"], B["did"], rbt=1.0,
                                                   memo="{} S2 fails after signing".format(case),
                                                   timeout=ch.TRANSFER_TIMEOUT)
        finally:
            held = lock.release()
        secs = round(time.time() - t0, 1)
        reason = ch.node_reason(msg, 300)
        st.data.update({"lock_held_s": held, "payment_s": secs, "payment_ok": bool(ok), "reason": reason})
        if ok:
            p["holder"] = "B"
            st.skip("the payment went through with the lock held ({}s) - A's node did not write {} after "
                    "signing, so the lab could not make the failure this case is about".format(secs, LOCK_TABLE))
            return
        if "persist" not in reason.lower():
            st.skip("the payment was refused before the write after signing ({}) - the lab's set-up did not "
                    "make the failure this case is about".format(reason[:200]))
            return
        p["failed"] = True
        st.note("A's payment was refused after {}s - the lab's doing, not a finding (the lock was held {}s): "
                "Rubix said \"{}\"".format(secs, held, steps.clip(reason, 200)))
        line = _first_line(kit_mod.log_lines(A["host"], "Failed to persist post-consensus state", last=1))
        if line:
            st.note("A's log: " + line)
        time.sleep(LOOK_AFTER)
        mine = [r for r in kit_mod.rows_on(A["host"], T) if r[0] == A["did"]]
        a_status = mine[0][1] if mine else "no row"
        if not st.check(a_status == "Free", "A does not hold T Free {}s after the failed payment (A's row for T: "
                                            "{})".format(LOOK_AFTER, a_status)):
            st.data["finding"] = "A did not get T back Free after the failed payment (its row: {})".format(a_status)
        v = view(st, "After the failed payment")
        a_tip = next((t for n, _h, t in v if n == "A"), None)
        q_tip = next((t for n, _h, t in v if n == QN), None)
        after = pledges(Q) or {}
        new = dict((k, val) for k, val in after.items() if k not in before)
        xs = sorted(set(x for (_t, x) in new))
        if q_tip and a_tip and q_tip != a_tip:
            p["X"] = q_tip[1]
        elif len(xs) == 1:
            p["X"] = xs[0]
        if p.get("X"):
            st.data["failed_tx"] = p["X"]
            mine_x = dict((t, val) for (t, x), val in new.items() if x == p["X"])
            st.note("the failed payment is transaction {}; Q holds {} of its own token(s), {:.3f} RBT, Pledged "
                    "for it".format(p["X"], len(mine_x), sum(mine_x.values())))
        ahead = bool(q_tip and a_tip and q_tip != a_tip)
        if not st.check(not ahead,
                        "Q's copy of T goes past the end of A's chain (Q's node at entry {}, tx {}; A at entry {}) - "
                        "Q wrote the payment into its copy while signing (core/pledge_v2.go:241-281) and kept it "
                        "after the payment failed".format(q_tip[0] if q_tip else "-",
                                                          (q_tip[1] if q_tip else "")[:10],
                                                          a_tip[0] if a_tip else "-")):
            st.data["finding"] = ("Q kept the failed payment in its copy of T's chain: one entry ahead of the "
                                  "token's real chain")
    run.step("S2", fail_once, nodes=[A, B, Q], deliver=False)

    def again_q(st):
        kit_mod.afford(Q, 1)
        ok, msg, _res = ch.send(st, A, B, rbt=1.0, memo="{} S3 through Q again".format(case), set_aside=())
        p["s3_ok"] = bool(ok)
        if ok:
            p["holder"] = "B"
        else:
            reason = ch.node_reason(msg, 300)
            st.note("refused: " + reason)
            st.data["finding"] = "Q refused T for good: \"{}\"".format(steps.clip(reason, 120))
        view(st, "After S3")
    run.step("S3", again_q, nodes=[A, B, Q], must_accept=True,
             require=[lambda: (bool(p.get("failed")), "S2 did not make the failure")])

    def via_q2(st):
        ok, why = kit.wire([A, B], Q2)
        if not ok:
            st.skip(why)
            return
        kit_mod.afford(Q2, 1)
        ok, msg, _res = ch.send(st, A, B, rbt=1.0, memo="{} S4 through Q2".format(case), set_aside=())
        p["s4_ok"] = bool(ok)
        if not ok:
            reason = ch.node_reason(msg, 300)
            st.note("refused: " + reason)
            st.data["finding"] = "Q2 refused T too: \"{}\"".format(steps.clip(reason, 120))
            return
        p["holder"] = "B"
        if kit_mod.delivered(B, kit_mod.txid_of(_res), 60):
            v = view(st, "After S4")
            q = next((t for n, _h, t in v if n == QN), None)
            b = next((t for n, _h, t in v if n == "B"), None)
            if q and b and q[0] <= b[0] and q != b:
                st.note("T now has two histories in the fleet: at entry {} Q's node holds the failed payment (tx {}), "
                        "while T's own chain (A, B, Q2) holds this payment".format(q[0], q[1][:10]))
    run.step("S4", via_q2, nodes=[A, B, Q2], must_accept=True, required=False,
             require=[lambda: (p.get("s3_ok") is False,
                               "S3 went through - Q's copy did not block T, so a second quorum is not needed")])

    def to_q_node(st):
        kit_mod.afford(Q2, 1)
        ok, msg, res = ch.send(st, B, C, rbt=1.0, memo="{} S5 to Q's node".format(case), set_aside=())
        if not ok:
            reason = ch.node_reason(msg, 300)
            st.note("refused: " + reason)
            st.data["finding"] = "the payment of T to C was refused: \"{}\"".format(steps.clip(reason, 120))
            return
        txid = kit_mod.txid_of(res)
        if not kit_mod.delivered(C, txid, 60):
            st.data["finding"] = ("B's payment of T to C (on Q's node) was reported done and never credited to C - "
                                  "1 RBT held by nobody")
            for pat in ("FORK DETECTED", "Failed to persist receiver token state", "previous_transaction_id"):
                line = _first_line(kit_mod.log_lines(C["host"], T, pat, last=1))
                if line:
                    st.note("C's node log: " + line)
            st.note("C's node keeps this row for T: {}".format("; ".join(
                "owner {}, {}, entry {}, tx {}".format(d[:16], s, pos, (x or "")[:10])
                for d, s, pos, x in kit_mod.rows_on(C["host"], T)) or "none"))
        view(st, "After S5")
    run.step("S5", to_q_node, nodes=[B, C, Q2], must_accept=True, required=False,
             require=[lambda: (bool(p.get("s4_ok")), "S4 did not run or was refused")])

    def pledge_back(st):
        X = p["X"]
        left = pledged_for(Q, X)
        t0 = time.time()
        while left and time.time() - t0 < RELEASE_WAIT:
            time.sleep(10)
            left = pledged_for(Q, X)
        if left is None:
            st.skip("Q's database could not be read")
            return
        try:
            queued = db.unpledge_rows(Q["host"], X)
        except Exception:
            queued = []
        st.data.update({"still_pledged": len(left), "still_pledged_rbt": round(sum(left.values()), 3),
                        "unpledge_rows": len(queued)})
        if not st.check(not left,
                        "Q still holds tokens Pledged for the failed payment, tx {} ({} token(s), {:.3f} RBT, {:.0f}s "
                        "after T moved on{}) - that payment never happened, and Rubix releases a pledge only when a "
                        "later transaction names the pledged one as a token's previous transaction "
                        "(core/callback.go:42-50, core/wallet/pledge.go:490-528), which none ever does for "
                        "it".format(X[:10], len(left), sum(left.values()), time.time() - t0,
                                    "; its unpledge record still queued" if queued else "")):
            st.data["finding"] = "Q's pledge for the failed payment ({:.3f} RBT) was never released".format(
                sum(left.values()))
    run.step("S6", pledge_back, nodes=[Q], deliver=False, required=False,
             require=[lambda: (bool(p.get("X")), "S2 left no trace of the failed payment on Q to look for")])
    return verdict(run, kit,
                   "a payment that failed after its quorum signed left the quorum's copy of the token ahead, "
                   "blocked the token there, lost a later payment to the quorum's node or kept the quorum's pledge",
                   "a payment that failed after its quorum signed left nothing behind: the quorum's copy of the "
                   "token, its pledge and later payments of the token all as if it never happened")


# ---------------------------------------------------------------------------
# HISTORY-SIZE
# ---------------------------------------------------------------------------

_HISTORY = ("WITH nxt AS (SELECT token_id FROM tokens WHERE did = %s AND token_type = %s AND "
            "token_status = %s AND token_value = 1 ORDER BY token_id LIMIT %s) "
            "SELECT (SELECT array_agg(token_id ORDER BY token_id) FROM nxt), COUNT(*), "
            "COUNT(DISTINCT c.transaction_id), COALESCE(SUM(octet_length(x.info::text)), 0), "
            "COALESCE(MAX(octet_length(x.info::text)), 0) FROM tokenchain c "
            "JOIN transactions x ON x.id = c.transaction_id WHERE c.token_id IN (SELECT token_id FROM nxt)")


def _history(w, n):
    """The n whole tokens Rubix pays next from the wallet (Free, value 1, lowest
    token_id first - core/wallet/token_lock.go) and what a node that never saw
    them is sent for them (core/sync.go:36-83): chain entries, transactions,
    bytes of transaction info. None when unreadable."""
    try:
        rows = db.query(w["host"], _HISTORY, (w["did"], db.TYPE_RBT, db.FREE, n))
    except Exception:
        return None
    if not rows or not rows[0][0]:
        return None
    toks, entries, txs, size, biggest = rows[0]
    return {"tokens": list(toks), "entries": int(entries), "transactions": int(txs),
            "bytes": int(size), "largest_tx_bytes": int(biggest)}


def _payers(ctx, kit, n, avoid=()):
    """[(wallet, history)] - the CANDIDATES clean wallets with the most whole
    tokens, holding at least n, each with the history of its next n tokens."""
    wallets = kit_mod.scan(ctx, 1)
    taken = set(q["did"] for q in kit.quorums) | set(avoid)
    cands = sorted((w for w in wallets.values() if w["whole"] >= n and kit_mod.clean(w)
                    and w["did"] not in taken), key=lambda w: -w["whole"])[:CANDIDATES]
    out = []
    for w, h in kit_mod._parallel(lambda w: (w, _history(w, n)), cands, 12):
        if h and len(h["tokens"]) >= n:
            out.append((w, h))
    return out


def _fresh_quorum(kit, n, tokens, avoid_machines, role):
    """(a quorum on a node that keeps no row for any of `tokens` - it must take
    their whole chains from the payer - holding n RBT to pledge, why not)."""
    hosts = kit.other_hosts(avoid_machines=avoid_machines, min_dids=1)
    last = "no node left"
    for i in range(0, len(hosts), 8):
        batch = hosts[i:i + 8]
        held = set(h for _t, h in kit_mod.copies([(t, h) for t in tokens for h in batch]))
        for h in batch:
            if h in held:
                continue
            q, why = kit.quorum(need=n + 2, on=h, role=role)
            if q:
                return q, ""
            last = why
    return None, "no node keeping no row of the {} tokens could sign: {}".format(len(tokens), last)


class Peak(object):
    """The Rubix process's resident memory on each node, read over SSH every
    SAMPLE_EVERY seconds from start() to stop(): {host: (before, peak, after)} MB."""

    def __init__(self, hosts):
        self.hosts = list(dict.fromkeys(hosts))
        self.base, self.peak = {}, {}
        self.stopped = threading.Event()
        self.thread = None

    def _loop(self):
        while not self.stopped.is_set():
            for h in self.hosts:
                v = kit_mod.rss_mb(h)
                if v is not None:
                    self.peak[h] = max(self.peak.get(h, 0), v)
            self.stopped.wait(SAMPLE_EVERY)

    def start(self):
        for h in self.hosts:
            self.base[h] = kit_mod.rss_mb(h)
            self.peak[h] = self.base[h] or 0
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        """The reading after the transfer counts toward the peak too."""
        self.stopped.set()
        if self.thread:
            self.thread.join(30)
        out = {}
        for h in self.hosts:
            after = kit_mod.rss_mb(h)
            peak = max([v for v in (self.peak.get(h), after) if v is not None] or [None])
            out[h] = (self.base.get(h), peak, after)
        return out


def history_size(ctx, ci):
    case = "HISTORY-SIZE"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {"rungs": []}

    def survey():
        got = _payers(ctx, kit, 250)
        if not got:
            return False, "no wallet holds 250 whole Free tokens with no pledge, nothing Locked and matching " \
                          "token_denom counters"
        per = sorted(((h["bytes"] / float(len(h["tokens"])), w, h) for w, h in got), key=lambda x: x[0])
        p["notes"] = ["{} wallet(s) hold 250+ whole tokens; the history a node is sent for their next 250 "
                      "tokens: {:.1f} to {:.1f} KB per token".format(len(got), per[0][0] / 1024.0,
                                                                     per[-1][0] / 1024.0)]
        p["survey"] = [{"did": w["did"], "host": w["host"], "whole": w["whole"], "kb_per_token":
                        round(b / 1024.0, 1)} for b, w, h in per]
        return True, ""
    if kit_mod.set_up(run, p, survey).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    case_evidence.attach(case, "payers_surveyed", p["survey"])

    def prepare(sid, n, which, who):
        def go():
            stop = p.get("stop")
            if stop:
                return False, "the ladder stopped at {}: {}".format(*stop)
            got = _payers(ctx, kit, n)
            if not got:
                return False, "no wallet holds {} whole Free tokens with no pledge, nothing Locked and matching " \
                              "token_denom counters".format(n)
            got.sort(key=lambda wh: wh[1]["bytes"] / float(len(wh[1]["tokens"])))
            w, h = got[-1] if which == "heaviest" else got[0]
            # The report names a DID by the role it was first given: a payer is
            # named by its history ("heavy-history payer"), since one wallet
            # usually pays several rungs; payee and quorum by their step.
            kind = "heavy" if which == "heaviest" else "light"
            names = p.setdefault("payers", {})
            if w["did"] not in names:
                same = [d for d, nm in names.items() if nm.startswith(kind)]
                names[w["did"]] = "{}-history payer{}".format(kind, " {}".format(len(same) + 1) if same else "")
            S = kit.join("{} (pays from tokens with the {} history)".format(names[w["did"]], which), kit.entry(w))
            S["name"] = names[w["did"]]
            R, why = kit.wallet_on(None, role="{} payee (receives the {} tokens)".format(sid, n),
                                   avoid_machines={S["machine"]}, tokens=h["tokens"])
            if not R:
                return False, why
            Q, why = _fresh_quorum(kit, n, h["tokens"], {S["machine"], R["machine"]},
                                   "{} quorum (its node never saw the tokens)".format(sid))
            if not Q:
                return False, why
            ok, why = kit.wire([S], Q)
            if not ok:
                return False, why
            if not kit_mod.afford(Q, n):
                return False, "the faucet could not top Q up to {} RBT".format(n + 1)
            who[:] = [S, R, Q]
            p[sid] = {"S": S, "R": R, "Q": Q, "history": h, "n": n, "which": which}
            return True, ""
        return go

    def body_for(sid):
        def body(st):
            r = p[sid]
            S, R, Q, h, n = r["S"], r["R"], r["Q"], r["history"], r["n"]
            st.note("the {} ({}) pays the {} payee ({}) {} RBT = {} whole tokens, through the {} quorum ({}), whose "
                    "node has never seen these tokens".format(S["name"], _short(S["host"]), sid, _short(R["host"]),
                                                              n, n, sid, _short(Q["host"])))
            st.note("the history of those {} tokens, which the quorum and the payee are each sent: {} chain entries "
                    "in {} past transactions, {:.1f} MB of transaction info - {:.1f} KB per token; the largest "
                    "past transaction alone is {:.0f} KB".format(
                        n, h["entries"], h["transactions"], h["bytes"] / 1048576.0, h["bytes"] / 1024.0 / n,
                        h["largest_tx_bytes"] / 1024.0))
            mem = Peak([Q["host"], S["host"], R["host"]]).start()
            t0 = time.time()
            ok, msg, res = ch.send(st, S, R, rbt=float(n), memo="{} {} {} tokens".format(case, sid, n), set_aside=())
            secs = round(time.time() - t0, 1)
            if ok:
                kit_mod.delivered(R, kit_mod.txid_of(res), int(steps.DELIVERY_WAIT + steps.DELIVERY_PER_RBT * n))
            readings = mem.stop()
            grew = {}
            for role, name, e in (("Q", "the quorum", Q), ("S", "the payer", S), ("R", "the payee", R)):
                b, pk, a = readings.get(e["host"], (None, None, None))
                grew[role] = (pk - b) if (pk is not None and b is not None) else None
                st.note("{}'s Rubix process ({}): {} MB before the transfer, {} MB at its peak{}, {} MB after".format(
                    name, _short(e["host"]), b, pk,
                    " (+{} MB)".format(grew[role]) if grew[role] is not None else "", a))
            if not ok:
                reason = ch.node_reason(msg, 300)
                st.note("refused after {}s: {}".format(secs, reason))
                st.data["finding"] = "the {}-token transfer was refused after {}s: \"{}\"".format(
                    n, secs, steps.clip(reason, 120))
            rung = {"step": sid, "tokens": n, "which": which, "history_bytes": h["bytes"],
                    "entries": h["entries"], "transactions": h["transactions"], "accepted": bool(ok),
                    "seconds": secs, "growth_mb": grew}
            st.data.update(rung)
            p["rungs"].append(rung)
        return body

    for sid, n, which in RUNGS:
        who = []
        st = run.step(sid, body_for(sid), nodes=who, required=False, budget=RUNG_BUDGET,
                      require=[prepare(sid, n, which, who)])
        if st.outcome in (steps.WRONG, steps.DAMAGE) and "stop" not in p:
            p["stop"] = (sid, steps.clip(st.summary, 160))

    def follows(st):
        rungs = [r for r in p["rungs"] if r["accepted"] and r["growth_mb"].get("Q") is not None]
        for r in rungs:
            st.note("{}: {} tokens carrying {:.1f} MB of past transactions ({} history) - the quorum's Rubix grew "
                    "{:+} MB, the payer's {:+} MB, the payee's {:+} MB; the transfer took {}s".format(
                        r["step"], r["tokens"], r["history_bytes"] / 1048576.0,
                        "heavy" if r["which"] == "heaviest" else "light", r["growth_mb"]["Q"],
                        r["growth_mb"]["S"] or 0, r["growth_mb"]["R"] or 0, r["seconds"]))
        st.data["rungs"] = p["rungs"]
        heavy = next((r for r in rungs if r["tokens"] == 250 and r["which"] == "heaviest"), None)
        light = next((r for r in rungs if r["tokens"] == 250 and r["which"] == "lightest"), None)
        if not heavy or not light:
            st.skip("the two 250-token transfers did not both go through - nothing to compare")
            return
        hist = heavy["history_bytes"] / float(max(light["history_bytes"], 1))
        memq = (heavy["growth_mb"]["Q"] or 0) / float(max(light["growth_mb"]["Q"] or 0, 1))
        st.data.update({"history_ratio": round(hist, 2), "quorum_memory_ratio": round(memq, 2)})
        if hist < MEMORY_FOLLOWS:
            st.note("inconclusive: the two payers' histories differ only x{:.2f}".format(hist))
            return
        if not st.check(not (memq >= MEMORY_FOLLOWS and (heavy["growth_mb"]["Q"] or 0) >= 200),
                        "for the same 250 tokens, the quorum's memory followed how much history they carry (history "
                        "x{:.1f}, quorum memory x{:.1f}: {:+} MB against {:+} MB) - a node is sent each token's whole "
                        "chain with every past transaction's full info (core/sync.go:36-83), so tokens that travelled "
                        "together cost N x N".format(hist, memq, heavy["growth_mb"]["Q"], light["growth_mb"]["Q"])):
            st.data["finding"] = ("the same 250 tokens took the quorum x{:.1f} the memory when their history was "
                                  "x{:.1f} larger ({:+} MB against {:+} MB)".format(
                                      memq, hist, heavy["growth_mb"]["Q"], light["growth_mb"]["Q"]))
    run.step("S7", follows, nodes=[], watch=False, deliver=False, required=False)
    return verdict(
        run, kit, "a transfer's cost follows the size of its tokens' history, or a big transfer of well-travelled "
                  "tokens crashed a node, was refused ungently or reached nobody",
        "transfers of 100 to 750 tokens through quorums that never saw them went through and were delivered, "
        "with memory that does not follow the tokens' history")


# ---------------------------------------------------------------------------
# The suite
# ---------------------------------------------------------------------------

PURPOSE = {
    "FAIL-AFTER-SIGNING":
        "A payment that fails AFTER its quorum has signed it must leave nothing behind. While signing, the quorum "
        "writes the payment into its own copy of the token's chain and pledges its own tokens for it "
        "(core/pledge_v2.go:241-281), before the payer has finished; no code undoes either. The lab makes the "
        "payer's last write fail (a lock on one table of its database, nothing written), then follows the token: "
        "through the same quorum, through another, to the quorum's node, and the quorum's pledge.",
    "HISTORY-SIZE":
        "A quorum or receiver that never saw a token is sent its whole chain, each entry with its whole "
        "transaction - every token and pledge of it (core/sync.go:36-83). Tokens that travelled together in big "
        "transfers make that N x N. Transfers of 100 to 750 tokens, each through a quorum and to a receiver that "
        "never saw them, and two of 250 tokens with heavy and light histories: memory and time measured on the "
        "quorum, payer and receiver, and every transfer must go through and be delivered, or be refused gently.",
}

STEPS = {
    "FAIL-AFTER-SIGNING": [
        ("S1", "Set-up",
         "Q = a quorum whose node is restarted (the only quorum set up there); Q2 = a second quorum; A = an empty "
         "wallet given one whole token T with a long, proper history (through a set-up quorum Qs); B = an empty "
         "wallet; C = a payee on Q's node; T has no row on B's, Q's or Q2's node; A's and B's nodes sign with Q",
         "the participants exist"),
        ("S2", "A payment fails after Q has signed it",
         "the lab locks transaction_units on A's node (nothing written - A's only write to it comes after "
         "consensus), A pays B 1 RBT through Q, the lock is released when the call returns; after {}s read A's "
         "row for T, every node's copy of T's chain and Q's pledges".format(LOOK_AFTER),
         "refused (the lab's doing); A holds T Free again; Q's copy of T ends where A's does"),
        ("S3", "A pays B again through Q",
         "no lock; A pays B 1 RBT through Q",
         "accepted and credited - the failed payment must not block T"),
        ("S4", "A pays B through Q2 (when S3 was refused)",
         "A's and B's nodes sign with Q2; A pays B 1 RBT; read every node's copy of T's chain",
         "accepted and credited"),
        ("S5", "T comes to Q's node (after S4)",
         "B pays C (a DID on Q's node) 1 RBT through Q2; read C's node's log and its row for T",
         "accepted and credited to C"),
        ("S6", "Q's pledge for the failed payment",
         "read Q's tokens Pledged for the failed payment, for up to {}s".format(RELEASE_WAIT),
         "none - a payment that never happened holds no pledge"),
    ],
    "HISTORY-SIZE": [
        ("S1", "Set-up",
         "find the wallets holding 250+ whole Free tokens with no pledge, nothing Locked and matching counters; "
         "measure the history a node is sent for their next 250 tokens", "at least one such wallet"),
    ] + [
        (sid, "{} tokens, {} history".format(n, which),
         "the payer = the wallet whose next {n} whole tokens carry the {w} history (KB of past transactions per "
         "token); a payee and a quorum on nodes that have never seen those tokens; the payer pays the payee {n} "
         "RBT through the quorum, while the lab reads the Rubix memory of all three every {e}s".format(
             n=n, w=which, e=SAMPLE_EVERY),
         "accepted and credited to the payee, or refused with a stated reason within {}s; no node restarted, "
         "nothing Locked".format(RUNG_BUDGET))
        for sid, n, which in RUNGS
    ] + [
        ("S7", "What the memory follows",
         "set the two 250-token transfers side by side: the size of the tokens' history against the quorum's "
         "memory growth",
         "the same number of tokens costs the quorum about the same memory whatever their history: a history "
         "x{} larger or more must not take x{} the memory".format(MEMORY_FOLLOWS, MEMORY_FOLLOWS)),
    ],
}

CASE_INFO = {
    "FAIL-AFTER-SIGNING": ("A payment fails after its quorum signed it; the token is then followed through the "
                           "same quorum, another one, and to the quorum's node.",
                           "Nothing left behind: the quorum's copy, its pledge and later payments as if the "
                           "payment never happened."),
    "HISTORY-SIZE": ("Transfers of 100-750 tokens through quorums that never saw them; heavy vs light history "
                     "at 250 tokens.",
                     "Every transfer delivered or refused gently; memory does not follow the history's size."),
}

CASES = {"FAIL-AFTER-SIGNING": fail_after_signing, "HISTORY-SIZE": history_size}
ORDER = ["FAIL-AFTER-SIGNING", "HISTORY-SIZE"]
NEEDS = dict((t, {"senders": 0, "receivers": 0, "quorums": 0, "exclusive": True}) for t in ORDER)
NO_DELAY_RERUN = set(ORDER)

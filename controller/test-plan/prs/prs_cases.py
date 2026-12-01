#!/usr/bin/env python3
"""
prs_cases.py - what the last 10 pull requests merged into Rubix's `development`
changed (rubixchain/rubixgoplatform, up to a0549cac), checked on the fleet's
build of that branch, vaishnav/custom-testnet-Nov-30 (user, 2026-12-01).

    cd ../full-test
    python3 test_runner.py --cases prs --collect-versions
    python3 test_runner.py --cases prs --only PART-HOPS
    python3 validate_cases.py --cases prs           # offline

PR    merge     what it changed                                   case
#769  a0549cac  a former quorum can pay with its released whole   UNPLEDGED-WHOLE-TOKEN
                tokens (core/consensus/checks.go:308); a node     (test-plan/unpledged/)
                that syncs such a token records the right owner
                (core/sync.go applyTokenChainFromSync)
#762  314ee14e  the API listens on [server] host in config.toml;  SERVER-HOST
                a node without the section adds host = localhost
#761  dc0f0cce  CI test only (kubo download URL)                  -
#755  5cb34a3e  creating an NFT or contract no longer writes      UPLOAD-LEAK
                did<file> copies into the node's folder
#756  bf80f6cb  a block's persist appends to tokenchain_index     LONG-CHAIN
                instead of re-reading the whole chain
#753  744edd5b  an owner node no longer crashes on its own        LONG-CHAIN
                contract or NFT event (types/pubsub.go recovers)
#752  baf8d086  a part token can be spent by its 2nd, 3rd ...     PART-HOPS
                holder (the whole token's genesis check)
#751  b0e7f147  legacy tests removed                              -
#741  8d5f119a  sync skips a chain it already holds; NFT locks    NFT-LOCK, LONG-CHAIN
                released
#744  21e570f0  NFT/contract locks released by reference, and     NFT-LOCK
                locks left by a crash released when the node
                starts (STARTUP_LOCK_SWEEP)

Not reachable from the lab: #744's answer from storage to a duplicate consensus
request (the node retries only when a quorum's reply is lost) and its canonical
token-ID check (minting only - the lab does not mint RBT).

Each case runs alone and once; no AUDIT-START/END (user, 2026-12-01). PASS = the
change holds on the fleet, FAIL = it does not, NOT RUN = the lab could not make
the set-up. Writes: NFT-LOCK sets one NFT row Locked in one node's database and
restarts that node; SERVER-HOST edits one node's config.toml and restarts it
twice, always ending on host = "0.0.0.0" (by hand, if a run is stopped in the
middle: restore config.toml.lab-bak in that node's folder, then
restart-nodes.sh --host <ip> --force).
"""

import os
import posixpath
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "issues"))
sys.path.insert(0, os.path.join(HERE, "..", "unpledged"))

import issue_kit as kit_mod
from issue_kit import ch, db, rc, steps
import asset_cases
import issue_assets
import unpledged_cases

SC_EXECUTES = 500       # LONG-CHAIN: executes of one contract by its owner
NFT_EXECUTES = 200      # LONG-CHAIN: executes of one NFT by its owner
EDGE = 50               # LONG-CHAIN: the first and the last this many executes are compared
SLOWER = 0.20           # ... the last ones' median may be this much above the first ones'
SLACK = 0.25            # ... plus this many seconds, so a quick median is not judged on noise
PART_HOLDERS = 10       # PART-HOPS: holders the half token passes through, one machine each
UPLOADS = 20            # UPLOAD-LEAK: NFTs and contracts created
RACES = 3               # NFT-LOCK: rounds of two subscribers executing at the same instant
UNLOCK_WAIT = steps.SETTLE_MAX
DEPLOYED, EXECUTED = 10, 11     # token_status, constants/constants.go

NFT, SC = issue_assets.NFT, issue_assets.SC


# ---------------------------------------------------------------------------
# Reading a node
# ---------------------------------------------------------------------------

def _poll(fn, seconds, every=2):
    """fn()'s first truthy result within `seconds`, else its last result."""
    t0, got = time.time(), None
    while True:
        got = fn()
        if got or time.time() - t0 >= seconds:
            return got
        time.sleep(every)


def _node_dir(host):
    return posixpath.dirname(kit_mod.NODE_LOG.format(slot=kit_mod.slot(host)))


def _now(host):
    return unpledged_cases._now_on(host)


def _log_lines(host, start, end, pattern, limit=20):
    """The node's log lines from `start` to `end` (its own clock) matching
    `pattern` (grep -E, any case), the last `limit` of them; None when the log
    cannot be read."""
    if not start or not end:
        return None
    cmd = ("awk -v s='{s}' -v e='{e}' 'substr($0,1,19) >= s && substr($0,1,19) <= e' {log} "
           "| grep -a -i -E -- '{p}' | tail -n {n}").format(
               s=start, e=end, log=kit_mod.NODE_LOG.format(slot=kit_mod.slot(host)), p=pattern, n=int(limit))
    code, out = kit_mod.ssh(host, cmd, timeout=120)
    if code != 0:
        return None
    return [l.rstrip()[:400] for l in out.splitlines() if l.strip()]


def index_check(hosts, tokens):
    """({host: {token: (chain entries, index whole)}}, hosts not readable):
    tokenchain_index must hold every tokenchain row id of the token in position
    order - the check PR #756 added to the product's integration test
    (test/integration/clients/db_validator.py). Nodes without the token's
    chain are left out."""
    sql = ("SELECT tc.token_id, tc.n, COALESCE(ti.index::bigint[] = tc.rebuilt::bigint[], FALSE) FROM "
           "(SELECT token_id, COUNT(*) AS n, array_agg(id ORDER BY position) AS rebuilt FROM tokenchain "
           "WHERE token_id = ANY(%s) GROUP BY token_id) tc LEFT JOIN tokenchain_index ti USING (token_id)")

    def one(h):
        try:
            return h, db.query(h, sql, (sorted(tokens),))
        except Exception:
            return h, None
    out, unreadable = {}, []
    for h, rows in kit_mod._parallel(one, sorted(set(hosts))):
        if rows is None:
            unreadable.append(h)
            continue
        for t, n, ok in rows:
            out.setdefault(h, {})[t] = (int(n), bool(ok))
    return out, unreadable


def index_verdict(st, hosts, tokens, names):
    """Record the index check on the step and fail it on any mismatch."""
    checked, unreadable = index_check(hosts, tokens)
    st.data["tokenchain_index"] = dict((kit_mod.short(h), dict((names.get(t, t), v) for t, v in by.items()))
                                       for h, by in checked.items())
    for t in tokens:
        seen = ["{} {} entries {}".format(kit_mod.short(h), by[t][0], "whole" if by[t][1] else "DIFFERS")
                for h, by in sorted(checked.items()) if t in by]
        st.note("tokenchain_index for {}: {}".format(names.get(t, t), "; ".join(seen) or "no node holds its chain"))
    if unreadable:
        st.note("not readable: " + ", ".join(kit_mod.short(h) for h in unreadable))
    bad = ["{} on {}".format(names.get(t, t), kit_mod.short(h)) for h, by in sorted(checked.items())
           for t, (_n, ok) in sorted(by.items()) if not ok]
    st.check(not bad, "tokenchain_index differs from the token's chain (ids in position order) for {}".format(
        ", ".join(bad)))
    st.check(all(any(t in by for by in checked.values()) for t in tokens),
             "no node that should hold the chain has it: {}".format(
                 ", ".join(names.get(t, t) for t in tokens if not any(t in by for by in checked.values()))))


def locked_rows(hosts, tokens):
    """[(host, token, did)] for every row of `tokens` Locked on `hosts` - by
    token, not by DID: a subscriber's node keeps the NFT under its OWNER's DID
    (core/transaction_builder.go: the execute lock has no ownership filter)."""
    def one(h):
        try:
            return h, db.query(h, "SELECT token_id, did FROM tokens WHERE token_id = ANY(%s) AND "
                                  "token_status = %s", (sorted(tokens), db.LOCKED))
        except Exception:
            return h, []
    return [(h, t, d) for h, rows in kit_mod._parallel(one, sorted(set(hosts))) for t, d in rows]


def wait_unlocked(hosts, tokens, wait=UNLOCK_WAIT):
    """The rows still Locked after waiting up to `wait` seconds for them to clear."""
    t0 = time.time()
    while True:
        left = locked_rows(hosts, tokens)
        if not left or time.time() - t0 >= wait:
            return left
        time.sleep(3)


def _align(getter, entries, token, timeout=60):
    """Wait until every entry's copy of the chain is as long as the longest."""
    want = max([asset_cases._chain_len(getter, e, token) or 0 for e in entries] or [0])
    return _poll(lambda: all((asset_cases._chain_len(getter, e, token) or 0) >= want for e in entries),
                 timeout)


def _make(st, ctx, kind, owner, case):
    """Create and deploy an NFT or a contract on `owner`; its ID or None."""
    if kind is NFT:
        ok, _m, token = ch.timed(st, rc.create_nft, owner["host"], owner["did"],
                                 asset_cases._random_bytes(), asset_cases._random_bytes())
        if not ok or not isinstance(token, str):
            return None
        ok, _m, _r = ch.timed(st, rc.nft_transaction, owner["host"], owner["did"], owner["did"], token,
                              data="{} deploy".format(case))
    else:
        token, err = ch._sc_new_contract(ctx, owner)
        if not token:
            st.op(False, "generating the contract failed: {}".format(err))
            return None
        ok, _m, _r = ch.timed(st, rc.sc_transaction, owner["host"], owner["did"], token,
                              data="{} deploy".format(case))
    return token if ok else None


def _subscribe(kind, who, token):
    return (rc.subscribe_nft if kind is NFT else rc.subscribe_smart_contract)(who["host"], token)


# ---------------------------------------------------------------------------
# PART-HOPS - PR #752
# ---------------------------------------------------------------------------

def _halves(host, dids):
    """{did: Free RBT tokens worth 0.5}."""
    return dict((d, int(n)) for d, n in db.query(
        host, "SELECT did, COUNT(*) FROM tokens WHERE did = ANY(%s) AND token_type = %s AND "
              "token_status = %s AND token_value = 0.5 GROUP BY did", (dids, db.TYPE_RBT, db.FREE)))


def _part_holders(kit, n, parent, quorum):
    """(up to n wallets on n machines the check does not use yet, why fewer,
    a note). Each holds no Free 0.5 token - a 0.5 payment takes an exact match
    first (core/wallet/token_lock.go selectTokensForAmount), so the part it
    receives is what it pays on - has token_denom counters that match and
    nothing Locked, and its node keeps no row for the parent token.

    Most wallets hold a Free 0.5 token since the basic run (a 0.37 payment
    leaves 0.5 of the split token with the payer), and on 2026-12-01 only 7
    machines had such a wallet. The rest are spare wallets emptied into another
    DID of their node (Kit._empty_on; user, 2026-11-18: "move the token from
    that to another DID") - they then hold no token at all."""
    picked, machines, turned = [], set(kit.machines), {}

    def no(reason):
        turned[reason] = turned.get(reason, 0) + 1
    hosts = [h for h in kit.other_hosts(min_dids=1) if ch.machine(h) not in machines]
    for i in range(0, len(hosts), 16):
        batch = [h for h in hosts[i:i + 16] if ch.machine(h) not in machines]
        if not batch:
            continue
        held = set(h for _t, h in kit_mod.copies([(parent, h) for h in batch]))
        wallets = kit_mod.scan(kit.ctx, 1, batch)
        for h in batch:
            if ch.machine(h) in machines:
                continue
            if h in held:
                no("node keeps a row for " + parent)
                continue
            mine = [w for w in wallets.values() if w["host"] == h]
            try:
                halves = _halves(h, [w["did"] for w in mine])
            except Exception:
                no("node's database not readable")
                continue
            cands = []
            for w in mine:
                if w["did"] in kit.used or w["did"] == quorum["did"]:
                    continue
                r = ("token_denom counters differ from its tokens" if w["drift"] else
                     "holds Locked RBT" if w["status"].get(db.LOCKED, 0.0) > 0 else
                     "holds a Free 0.5 token" if halves.get(w["did"]) else "")
                if r:
                    no(r)
                else:
                    cands.append(w)
            if cands:
                picked.append(min(cands, key=lambda w: w["did"]))
                machines.add(ch.machine(h))
            if len(picked) >= n:
                break
        if len(picked) >= n:
            break
    holders = [kit.join("H{} (holder)".format(i + 1), kit.entry(w)) for i, w in enumerate(picked)]
    emptied, last = 0, ""
    for h in kit.other_hosts(min_dids=2):
        if len(holders) >= n:
            break
        if ch.machine(h) in kit.machines or kit_mod.copies([(parent, h)]):
            continue
        e, why = kit._empty_on(h, quorum, "H{} (holder)".format(len(holders) + 1), no_drift=True)
        if e:
            holders.append(e)
            emptied += 1
        else:
            last = why
    counts = ", ".join("{} {}".format(c, r) for r, c in sorted(turned.items(), key=lambda x: -x[1]))
    note = "{} holder(s) as found, {} emptied into another DID of their node{}".format(
        len(picked), emptied, "; DIDs passed over: " + counts if counts else "")
    why = "" if len(holders) >= n else (
        "only {} of the {} holders found, on machines of their own whose nodes keep no row for {}: {}{}".format(
            len(holders), n, parent, note, "; last try to empty one: " + last if last else ""))
    return holders, why, note


def part_hops(ctx, ci):
    case = "PART-HOPS"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        Q, why = kit.quorum(need=20, role="Q (quorum)")
        if not Q:
            return False, why
        H0, why = kit.one_token_wallet(None, Q, k=1, role="H0 (first holder)", why="give H0 one whole token")
        if not H0:
            return False, why
        T = kit.tokens_of(H0)[0]
        Hs, why, found = _part_holders(kit, PART_HOLDERS, T, Q)
        if len(Hs) < PART_HOLDERS:
            return False, why
        ok, why = kit.wire([H0] + Hs, Q)
        if not ok:
            return False, why
        p.update(Q=Q, H0=H0, Hs=Hs, T=T,
                 notes=[kit_mod.who(Q, "Q"), kit_mod.who(H0, "H0")] +
                 [kit_mod.who(h, "H{}".format(i + 1)) for i, h in enumerate(Hs)] +
                 ["H0 holds one whole token, {} ({} chain entries)".format(T, H0["tokens"][0][1]), found])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    Q, H0, Hs, T = p["Q"], p["H0"], p["Hs"], p["T"]

    def has(e, token):
        return token in [t for t, _v in kit_mod.free_parts(e)]

    def split(st):
        kit_mod.afford(Q, 1)
        ok, _m, res = ch.send(st, H0, Hs[0], rbt=0.5, memo="{} split".format(case), set_aside=())
        if not ok:
            return
        got = _poll(lambda: [t for t, v in kit_mod.free_parts(Hs[0]) if abs(v - 0.5) < 1e-9], 60) or []
        if not st.check(len(got) == 1, "H1 holds {} Free 0.5 token(s) 60s after the payment, 1 expected".format(
                len(got))):
            return
        p["P"] = st.data["part"] = got[0]
        st.note("transaction {}: the part {} (split from {}) went to H1".format(kit_mod.txid_of(res), got[0], T))
        st.note("{} on H0's node now: {}".format(T, "; ".join("{} {}".format(d[:16], s) for d, s, _p, _x
                                                             in kit_mod.rows_on(H0["host"], T)) or "no row"))
    run.step("S2", split, nodes=[H0, Hs[0], Q], must_accept=True)

    def hops(st):
        P, done = p["P"], 1
        for k in range(1, len(Hs)):
            frm, to = Hs[k - 1], Hs[k]
            if not _poll(lambda: has(frm, P), 60):
                st.skip("the part {} is not Free with H{} - hop {} cannot be made".format(P, k, k + 1))
                return
            kit_mod.afford(Q, 1)
            ok, msg, res = ch.send(st, frm, to, rbt=0.5, memo="{} hop {}".format(case, k + 1), set_aside=())
            if not ok:
                st.note("hop {} (H{} -> H{}) refused: {}".format(k + 1, k, k + 1, ch.node_reason(msg, 300)))
                break
            if not _poll(lambda: has(to, P), 60):
                if has(frm, P):
                    st.skip("hop {}: Rubix paid H{} with another 0.5 token and the part stayed with H{} - the "
                            "lab's choice of wallet, not Rubix".format(k + 1, k + 1, k))
                    return
                st.check(False, "hop {}: the part left H{} but H{} does not hold it 60s later".format(
                    k + 1, k, k + 1))
                break
            done = k + 1
            st.note("hop {}: H{} -> H{} on {}, transaction {}".format(k + 1, k, k + 1, kit_mod.short(to["host"]),
                                                                    kit_mod.txid_of(res)))
        p["holders"] = done
        st.data["holders_reached"] = done
    run.step("S3", hops, nodes=Hs + [Q], must_accept=True,
             require=[lambda: (bool(p.get("P")), "S2 did not give H1 the part")])

    def records(st):
        P = p["P"]
        last = Hs[p.get("holders", 1) - 1]
        try:
            n = len(db.chain_rows(last["host"], P))
        except Exception:
            n = None
        st.note("the part's chain on its last holder's node (H{}) has {} entries".format(p.get("holders", 1), n))
        st.data["chain_at_last_holder"] = n
        index_verdict(st, [H0["host"], Q["host"]] + [h["host"] for h in Hs], [P], {P: "the part " + P})
        twice = kit_mod.held_twice(ctx, [P])
        st.check(not twice, "the part is held by more than one DID: {}".format(
            "; ".join("{} {} {}".format(kit_mod.short(h), d[:16], s) for h, d, s in twice.get(P, []))))
    run.step("S4", records, nodes=[], watch=False, deliver=False,
             require=[lambda: (bool(p.get("P")), "S2 did not give H1 the part")])
    kit.evidence()
    return run.verdict(passed="half a token passed through {} holders on {} machines, every hop accepted and "
                              "delivered; one holder at the end, its chain index whole".format(
                                  p.get("holders", 0), p.get("holders", 0)))


# ---------------------------------------------------------------------------
# NFT-LOCK - PRs #744 and #741
# ---------------------------------------------------------------------------

def _row(host, token):
    """(did, status, latest_role, lock_reference_id) of the token's row, or None."""
    try:
        rows = db.query(host, "SELECT did, token_status, latest_role, COALESCE(lock_reference_id, '') "
                              "FROM tokens WHERE token_id = %s", (token,))
    except Exception:
        return None
    return (rows[0][0], int(rows[0][1]), rows[0][2], rows[0][3]) if rows else None


def nft_lock(ctx, ci):
    case = "NFT-LOCK"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        Q, why = kit.quorum(need=30, role="Q (quorum)")
        if not Q:
            return False, why
        O, why = kit.wallet_on(role="O (owner)")
        if not O:
            return False, why
        Sa, why = kit.wallet_on(role="Sa (subscriber)")
        if not Sa:
            return False, why
        Sb, why = kit.wallet_on(role="Sb (subscriber)")
        if not Sb:
            return False, why
        ok, why = kit.wire([O, Sa, Sb], Q)
        if not ok:
            return False, why
        p.update(Q=Q, O=O, Sa=Sa, Sb=Sb,
                 notes=[kit_mod.who(e, n) for e, n in ((O, "O"), (Sa, "Sa"), (Sb, "Sb"), (Q, "Q"))])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    Q, O, Sa, Sb = p["Q"], p["O"], p["Sa"], p["Sb"]
    hosts = [O["host"], Sa["host"], Sb["host"]]

    def ready(st):
        nft = issue_assets._with_history(st, ctx, NFT, O, case)
        if not nft:
            return
        for S in (Sa, Sb):
            ok, msg = rc.subscribe_nft(S["host"], nft)
            st.op(ok, msg)
            if not ok:
                return
            synced, lag = asset_cases._caught_up(rc.get_nft_chain, S, O, nft)
            if not st.check(synced, "{}'s copy of the NFT was still behind after {:.0f}s".format(
                    kit_mod.short(S["host"]), lag)):
                return
        p["nft"] = nft
        st.note("NFT {}".format(nft))
    run.step("S2", ready, nodes=[O, Sa, Sb, Q], must_accept=True, deliver=False)
    have = lambda: (bool(p.get("nft")), "S2 did not make the NFT")

    # The races come last (S5): two executes at once can both be signed and fork
    # the NFT, and from then on its quorum refuses the owner's executes too
    # (2026-12-01: S4 and S5 were run on the forked NFT and S5's execute after
    # the restart was refused for the fork, not for the lock).

    def stale(st):
        nft = p["nft"]
        _align(rc.get_nft_chain, [O, Sa, Sb], nft)
        ok, _m, _r = issue_assets._execute(st, NFT, O, nft, "{} owner".format(case))
        if not ok:
            return
        ok, msg, _r = issue_assets._execute(st, NFT, Sb, nft, "{} subscriber on its old copy".format(case))
        st.note("Sb's execute right after the owner's: {}".format(
            "accepted - its copy had caught up already, so no refusal was tested" if ok
            else "refused: " + ch.node_reason(msg, 240)))
        left = wait_unlocked(hosts, [nft])
        st.check(not left, "the NFT is still Locked {}s after the execute on {}".format(
            UNLOCK_WAIT, ", ".join(kit_mod.short(h) for h, _t, _d in left)))
    run.step("S3", stale, nodes=[O, Sa, Sb, Q], deliver=False, require=[have])

    def sweep(st):
        nft, h = p["nft"], O["host"]
        _align(rc.get_nft_chain, [O, Sa, Sb], nft)
        before = _row(h, nft)
        if not before or before[1] not in (DEPLOYED, EXECUTED):
            st.skip("the NFT's row on O's node is {}, not Deployed or Executed - nothing to seed".format(
                db.STATUS_NAME.get(before[1], before[1]) if before else "missing"))
            return
        ref = "lab-seed-{}".format(int(time.time()))
        db.writable_query(h, "UPDATE tokens SET token_status = %s, lock_reference_id = %s WHERE token_id = %s",
                          (db.LOCKED, ref, nft), i_understand_this_writes=True)
        st.data["seeded"] = {"node": h, "token": nft, "was": db.STATUS_NAME.get(before[1]), "lock_reference_id": ref}
        st.note("the lab set the NFT's row on O's node Locked (lock_reference_id {}), as a crash in the middle "
                "of an execute leaves it; it was {}".format(ref, db.STATUS_NAME.get(before[1])))

        def restore(why):
            db.writable_query(h, "UPDATE tokens SET token_status = %s, lock_reference_id = NULL WHERE "
                                 "token_id = %s AND lock_reference_id = %s",
                              (before[1], nft, ref), i_understand_this_writes=True)
            st.note("{} - the lab set the row back to {}".format(why, db.STATUS_NAME.get(before[1])))
        start = _now(h)
        ok, why = kit.restart(h)
        if not ok:
            restore("O's node could not be restarted")
            st.skip(why)
            return
        if why:
            st.note(why)
        after = _row(h, nft)
        st.data["after_restart"] = after and {"status": db.STATUS_NAME.get(after[1]), "lock_reference_id": after[3]}
        lines = _log_lines(h, start, _now(h), "STARTUP_LOCK_SWEEP") or []
        st.note("O's log at the start: " + (" | ".join(lines) if lines else "no STARTUP_LOCK_SWEEP line"))
        released = bool(after) and after[1] == before[1] and not after[3]
        if not st.check(released, "the NFT's row on O's node is {} (lock_reference_id {!r}) after the restart, "
                                  "{} expected - the start did not release the lock".format(
                                      db.STATUS_NAME.get(after[1], after[1]) if after else "missing",
                                      after[3] if after else "", db.STATUS_NAME.get(before[1]))):
            restore("not released by Rubix")
            return
        issue_assets._execute(st, NFT, O, nft, "{} after the restart".format(case))
    # watch=False: the step restarts O's node on purpose (and its machine, when
    # the restart leaves a neighbour deaf); the execute afterwards is the check.
    run.step("S4", sweep, nodes=[], watch=False, deliver=False, must_accept=True, require=[have])

    def race(st):
        nft, stuck = p["nft"], []
        for r in range(RACES):
            _align(rc.get_nft_chain, [O, Sa, Sb], nft)
            jobs = [issue_assets._job(NFT, S, nft, "{} race {}".format(case, r + 1)) for S in (Sa, Sb)]
            res = ch.burst(jobs)
            st.add(res, jobs)
            st.note("round {}: {}".format(r + 1, ", ".join(
                "{} {}".format(n, "accepted" if x["ok"] else "refused: " + ch.node_reason(x["msg"], 160))
                for n, x in zip(("Sa", "Sb"), res))))
            left = wait_unlocked(hosts, [nft])
            if left:
                stuck.append((r + 1, left))
            forked, why = asset_cases._fork(rc.get_nft_chain, Sa, Sb, nft)
            if forked:
                st.note("round {}: the two subscribers' chains differ ({}) - two executes at once, the issue "
                        "ASSET-FORK checks".format(r + 1, why))
        st.data["left_locked"] = [{"round": r, "rows": [[h, t, d] for h, t, d in left]} for r, left in stuck]
        st.check(not stuck, "the NFT stayed Locked {}s after round(s) {}, e.g. on {}".format(
            UNLOCK_WAIT, ", ".join(str(r) for r, _l in stuck),
            kit_mod.short(stuck[0][1][0][0]) if stuck else ""))
    run.step("S5", race, nodes=[O, Sa, Sb, Q], deliver=False, require=[have])
    kit.evidence()
    return run.verdict(passed="no NFT row was left Locked: not after {} races of two subscribers, not after a "
                              "stale execute, and a lock left as by a crash was released when the node "
                              "started".format(RACES))


# ---------------------------------------------------------------------------
# LONG-CHAIN - PRs #756, #753, #741
# ---------------------------------------------------------------------------

def long_chain(ctx, ci):
    case = "LONG-CHAIN"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        # fresh: the only quorum set up on its node, so each execute's pledge is
        # released by the next one (core/fullnode.go:66-72 checks one quorum)
        Q, why = kit.quorum(need=40, fresh=True, role="Q (quorum, the only one set up on its node)")
        if not Q:
            return False, why
        O, why = kit.holders(1, k=3)
        if not O:
            return False, why
        O = kit.join("O (owner)", O[0])
        S, why = kit.wallet_on(role="S (subscriber)")
        if not S:
            return False, why
        ok, why = kit.wire([O], Q)
        if not ok:
            return False, why
        p.update(Q=Q, O=O, S=S, notes=[kit_mod.who(e, n) for e, n in ((O, "O"), (S, "S"), (Q, "Q"))])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    Q, O, S = p["Q"], p["O"], p["S"]

    def grow(kind, n):
        def body(st):
            token = _make(st, ctx, kind, O, case)
            if not token:
                return
            p[kind[0]] = token
            ok, msg = _subscribe(kind, S, token)
            st.note("{} {}; S subscribed: {}".format(kind[0], token, "yes" if ok else msg))
            starts = dict((e["host"], _now(e["host"])) for e in (O, S))
            secs, refused = [], None
            for i in range(n):
                if i % 25 == 0:
                    kit_mod.afford(Q, 10)
                t0 = time.time()
                ok, msg, _r = issue_assets._execute(st, kind, O, token, "{} {}".format(case, i + 1))
                if not ok:
                    refused = (i + 1, ch.node_reason(msg, 300))
                    break
                secs.append(round(time.time() - t0, 3))
            st.data.update(executes=len(secs), seconds=secs)
            if refused:
                st.note("execute {} refused: {} - the rest not sent".format(*refused))
            if len(secs) >= 2 * EDGE:
                first, last = statistics.median(secs[:EDGE]), statistics.median(secs[-EDGE:])
                st.data.update(first_median=first, last_median=last)
                st.note("median of the first {} executes {:.2f}s, of the last {} {:.2f}s".format(
                    EDGE, first, EDGE, last))
                st.check(last <= first * (1 + SLOWER) + SLACK,
                         "the last {} executes took {:.2f}s each (median), the first {} {:.2f}s - more than "
                         "{:.0f}% slower as the chain grew".format(EDGE, last, EDGE, first, SLOWER * 100))
            mine = asset_cases._chain_len(kind[1], O, token)
            st.check(mine == 1 + len(secs), "the {}'s chain on its owner has {} entries after a deploy and {} "
                                            "executes".format(kind[0], mine, len(secs)))
            forked, why = asset_cases._fork(kind[1], O, S, token, timeout=120)
            st.check(not forked and not why, "the subscriber's chain is not the owner's: {}".format(
                why or "forked"))
            for name, e in (("O", O), ("S", S)):
                lines = _log_lines(e["host"], starts.get(e["host"]), _now(e["host"]), "panic")
                if lines is None:
                    st.note("{}'s log could not be read for panics".format(name))
                    continue
                st.check(not lines, "{}'s node logged a panic during the executes: {}".format(
                    name, lines[0] if lines else ""))
        return body
    run.step("S2", grow(SC, SC_EXECUTES), nodes=[O, S, Q], must_accept=True, deliver=False)
    run.step("S3", grow(NFT, NFT_EXECUTES), nodes=[O, S, Q], must_accept=True, deliver=False)

    def records(st):
        tokens = [p[k[0]] for k in (SC, NFT) if p.get(k[0])]
        names = dict((p[k[0]], k[0]) for k in (SC, NFT) if p.get(k[0]))
        index_verdict(st, [O["host"], S["host"], Q["host"]], tokens, names)
        left = locked_rows([O["host"], S["host"], Q["host"]], tokens)
        st.check(not left, "still Locked: {}".format(", ".join("{} on {}".format(names[t], kit_mod.short(h))
                                                            for h, t, _d in left)))
    run.step("S4", records, nodes=[], watch=False, deliver=False,
             require=[lambda: (bool(p.get(SC[0]) or p.get(NFT[0])), "S2 and S3 made neither token")])
    kit.evidence()
    return run.verdict(passed="a contract executed {} times and an NFT {} times by their owner: no slowdown, "
                              "the subscriber's chains equal the owner's, the chain index whole, no "
                              "panic".format(SC_EXECUTES, NFT_EXECUTES))


# ---------------------------------------------------------------------------
# UPLOAD-LEAK - PR #755
# ---------------------------------------------------------------------------

def _did_files(host, since=None):
    """Files named did* at the top of the node's folder (its working directory)
    - written since `since` (the machine's epoch seconds) if given; None when
    the folder cannot be read. The old upload parse saved every uploaded file
    there as "did" + its name (wrapper/ensweb/handler.go ParseMultiPartForm)."""
    cmd = "find {} -maxdepth 1 -type f -name 'did*' {}-printf '%f\\n'".format(
        _node_dir(host), "-newermt @{} ".format(int(since)) if since else "")
    code, out = kit_mod.ssh(host, cmd, timeout=30)
    return sorted(l.strip() for l in out.splitlines() if l.strip()) if code == 0 else None


def upload_leak(ctx, ci):
    case = "UPLOAD-LEAK"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        D, why = kit.wallet_on(role="D (creates the NFTs and contracts)")
        if not D:
            return False, why
        old = _did_files(D["host"])
        if old is None:
            return False, "the node's folder {} on {} could not be read over SSH".format(
                _node_dir(D["host"]), ch.machine(D["host"]))
        p.update(D=D, notes=[kit_mod.who(D, "D"),
                             "{} file(s) named did* in {} before the step (older builds'): {}".format(
                                 len(old), _node_dir(D["host"]), ", ".join(old[:8]) or "none")])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    D = p["D"]

    def create(st):
        code, out = kit_mod.ssh(D["host"], "date +%s", timeout=20)
        try:
            since = int(out.strip()) - 1
        except ValueError:
            st.skip("the machine's clock could not be read: {}".format(out.strip()[:120]))
            return
        for _ in range(UPLOADS):
            ch.timed(st, rc.create_nft, D["host"], D["did"], asset_cases._random_bytes(),
                     asset_cases._random_bytes())
        for _ in range(UPLOADS):
            t0 = time.time()
            token, err = ch._sc_new_contract(ctx, D)
            st.op(bool(token), err or "", round(time.time() - t0, 2))
        new = _did_files(D["host"], since)
        if new is None:
            st.skip("the node's folder could not be read after the uploads")
            return
        st.data["did_files_written"] = new
        st.check(not new, "{} file(s) named did* written in the node's folder during the uploads: {}".format(
            len(new), ", ".join(new[:8])))
    run.step("S2", create, nodes=[D], must_accept=True, deliver=False)
    kit.evidence()
    return run.verdict(passed="{} NFTs and {} contracts created, no did* file written in the node's "
                              "folder".format(UPLOADS, UPLOADS))


# ---------------------------------------------------------------------------
# SERVER-HOST - PR #762
# ---------------------------------------------------------------------------

def _cfg(host):
    return posixpath.join(_node_dir(host), "config.toml")


# The [server] host line of config.toml; config.toml without its [server]
# section (header, comments and keys, up to the next section).
_HOST_LINE = ("awk '/^[ \\t]*\\[/ {sec=$0} sec ~ /^[ \\t]*\\[server\\]/ && /^[ \\t]*host[ \\t]*=/ "
              "{print; exit}' CFG")
_DROP = ("awk '/^[ \\t]*\\[/ {skip = ($0 ~ /^[ \\t]*\\[server\\][ \\t]*$/)} !skip {print}' CFG > CFG.new "
         "&& mv CFG.new CFG")


def _server_host(host):
    """The [server] host line ('' when there is none), or None."""
    code, out = kit_mod.ssh(host, _HOST_LINE.replace("CFG", _cfg(host)), timeout=30)
    return out.strip() if code == 0 else None


def _set_server(host, value):
    """(ok, why): config.toml without a [server] section (value None), or with
    [server] host = "<value>"."""
    cfg = _cfg(host)
    cmd = _DROP.replace("CFG", cfg)
    if value is not None:
        cmd += " && printf '\\n[server]\\nhost = \"%s\"\\n' '{}' >> {}".format(value, cfg)
    code, out = kit_mod.ssh(host, cmd, timeout=30)
    return code == 0, out.strip()[:200]


def _answers_locally(host):
    """The node's API answers on the machine itself, at localhost."""
    url = "http://localhost:{}{}".format(host.rsplit(":", 1)[1], rc.EP_PEER_ID)
    code, out = kit_mod.ssh(host, "curl -s -m 5 {u} || wget -q -T 5 -O - {u}".format(u=url), timeout=30)
    return code == 0 and '"status":true' in out.replace(" ", "")


def server_host(ctx, ci):
    case = "SERVER-HOST"
    run, kit, p = steps.CaseRun(ctx, case, STEPS[case]), kit_mod.Kit(ctx, case), {}

    def setup():
        N, why = kit.wallet_on(role="N (the node whose API address is changed)")
        if not N:
            return False, why
        h = N["host"]
        line = _server_host(h)
        if line is None:
            return False, "{} could not be read over SSH".format(_cfg(h))
        if '"0.0.0.0"' not in line:
            return False, "{} has no [server] host = \"0.0.0.0\" ({}) - deploy the build with " \
                          "update-exec.sh from 2026-12-01, which sets it".format(_cfg(h), line or "no host line")
        if not kit_mod.answers(h):
            return False, "the controller does not reach {}'s API".format(kit_mod.short(h))
        code, out = kit_mod.ssh(h, "cp {c} {c}.lab-bak && grep -a 'Listening on' {log} | tail -n 1".format(
            c=_cfg(h), log=kit_mod.NODE_LOG.format(slot=kit_mod.slot(h))), timeout=30)
        if code not in (0, 1):
            return False, "could not copy {}: {}".format(_cfg(h), out.strip()[:120])
        p.update(N=N, notes=[kit_mod.who(N, "N"), "config.toml: " + line, "copied to {}.lab-bak".format(_cfg(h)),
                             "its last start logged: " + (out.strip()[:300] or "no 'Listening on' line")])
        return True, ""
    if kit_mod.set_up(run, p, setup).outcome != steps.PASS:
        kit.evidence()
        return run.verdict()
    N = p["N"]
    h, slot = N["host"], kit_mod.slot(N["host"])

    def no_section(st):
        start = _now(h)
        ok, why = _set_server(h, None)
        if not ok:
            st.skip("the [server] section could not be removed: " + why)
            return
        st.note("the lab removed the [server] section from {}".format(_cfg(h)))
        code, out = kit_mod.ssh(h, "sudo -n systemctl restart rubixgoplatform@{}".format(slot), timeout=60)
        if code != 0:
            st.skip("restarting {} failed: {}".format(kit_mod.short(h), out.strip()[:120]))
            return
        local = _poll(lambda: _answers_locally(h), kit_mod.UP_WAIT, 3)
        line = _server_host(h)
        lines = _log_lines(h, start, _now(h), "added \\[server\\]|Listening on|failed to start server") or []
        st.data.update(config_after=line, log=lines)
        for l in lines:
            st.note(l)
        st.check(local, "the node did not answer at localhost on its own machine within {}s of the "
                        "restart".format(kit_mod.UP_WAIT))
        st.check(bool(line) and '"localhost"' in line,
                 "config.toml has no [server] host = \"localhost\" after the start ({}) - Rubix did not add the "
                 "section".format(line or "no host line"))
        st.check(not kit_mod.answers(h), "the controller still reaches the API at {} - it should listen on "
                                         "localhost only".format(h))
        listening = [l for l in lines if "Listening on" in l]
        st.check(listening and "all network interfaces" not in listening[-1],
                 "the start logged {} - not a localhost address".format(
                     listening[-1] if listening else "no 'Listening on' line"))
    run.step("S2", no_section, nodes=[], watch=False, deliver=False)

    def back(st):
        start = _now(h)
        ok, why = _set_server(h, "0.0.0.0")
        if not ok:
            st.skip("config.toml could not be set back to host = \"0.0.0.0\" ({}) - by hand: cp {c}.lab-bak {c}, "
                    "then restart-nodes.sh --host {m} --force".format(why, c=_cfg(h), m=ch.machine(h)))
            return
        ok, why = kit.restart(h)
        if why:
            st.note(why)
        line = _server_host(h)
        lines = _log_lines(h, start, _now(h), "Listening on|failed to start server") or []
        st.data.update(config_after=line, log=lines)
        for l in lines:
            st.note(l)
        st.check(ok, why or "the node did not come back")
        st.check(bool(line) and '"0.0.0.0"' in line, "config.toml reads {} after the start".format(
            line or "no host line"))
        listening = [l for l in lines if "Listening on" in l]
        st.check(listening and "all network interfaces" in listening[-1],
                 "the start logged {} - not all interfaces".format(
                     listening[-1] if listening else "no 'Listening on' line"))
    # Always runs: it puts the node back where the controller reaches it.
    run.step("S3", back, nodes=[], watch=False, deliver=False)
    kit.evidence()
    return run.verdict(passed="the API listened where config.toml said: at localhost when the [server] section "
                              "was missing (Rubix added it), on all interfaces with host = \"0.0.0.0\"")


# ---------------------------------------------------------------------------
# The suite
# ---------------------------------------------------------------------------

OWN_PURPOSE = {
    "PART-HOPS":
        "PR #752: a part token spent by its second, third and later holders passes the quorum's check of "
        "the whole token's genesis (before, a holder that was not the splitter could not send it on).",
    "NFT-LOCK":
        "PRs #744 and #741: an NFT execute that fails releases its lock on every node that took one - by "
        "the lock's reference, also on a subscriber's node where the row is under the owner's DID - and a "
        "lock left by a crash is released when the node starts.",
    "LONG-CHAIN":
        "PRs #756, #753 and #741: a block's persist appends to tokenchain_index instead of re-reading the "
        "whole chain, so executes do not slow down as a chain grows and the index stays whole; the owner's "
        "node no longer panics on its own contract or NFT event; a subscriber follows a long chain.",
    "UPLOAD-LEAK":
        "PR #755: creating an NFT or a contract no longer writes the uploaded files into the node's folder "
        "as did<file>.",
    "SERVER-HOST":
        "PR #762: the API listens on [server] host from config.toml, and a node whose config.toml has no "
        "[server] section adds host = \"localhost\" itself and listens there only.",
}

OWN_STEPS = {
    "PART-HOPS": [
        ("S1", "Set-up",
         "Q = a quorum; H0 = an empty wallet given one whole token T with a long, proper history; H1..H{n} = "
         "wallets on {n} other machines that hold no Free 0.5 token (else a spare wallet emptied into another "
         "DID of its node), whose nodes keep no row for T; every node signs with Q".format(n=PART_HOLDERS),
         "the participants exist"),
        ("S2", "H0 pays H1 half a token",
         "H0 pays H1 0.5 RBT: Rubix splits T and one half, the part P, goes to H1",
         "accepted and credited; H1 holds P Free"),
        ("S3", "P passes from holder to holder",
         "H1 pays H2 0.5 RBT, H2 pays H3, ... H{} - each pays with P, its only 0.5 token".format(PART_HOLDERS),
         "every hop accepted and credited; P with the receiver after each"),
        ("S4", "P at the end",
         "read P's chain on its last holder's node, tokenchain_index for P on every node that holds its chain, "
         "and who holds P across the fleet",
         "one holder; the index equal to the chain on every node"),
    ],
    "NFT-LOCK": [
        ("S1", "Set-up", "O (owner), Sa and Sb (subscribers) on three machines, all signing with Q",
         "the participants exist"),
        ("S2", "An NFT with a history",
         "O creates and deploys an NFT and executes it {} times; Sa and Sb subscribe and catch up".format(
             issue_assets.HISTORY),
         "all accepted; the subscribers' copies are O's"),
        ("S3", "A subscriber executes on an old copy",
         "O executes, and Sb executes at once on its copy from before",
         "Sb refused with a stated reason; no row of the NFT Locked {}s later".format(UNLOCK_WAIT)),
        ("S4", "A lock left by a crash, then a start",
         "the lab sets the NFT's row on O's node Locked with a lock reference (a database write), restarts O's "
         "node, reads the row and its log, and O executes once more",
         "the row is back to its status before, with no lock reference (STARTUP_LOCK_SWEEP); the execute "
         "accepted"),
        ("S5", "Sa and Sb execute the NFT at the same instant",
         "{} rounds: the three copies equal, then Sa and Sb execute together; after each, every node's row "
         "for the NFT (last: two executes at once can fork the NFT, after which its quorum refuses the owner "
         "too)".format(RACES),
         "one is refused with a stated reason, or both go through; no row of the NFT Locked {}s later on O's, "
         "Sa's or Sb's node".format(UNLOCK_WAIT)),
    ],
    "LONG-CHAIN": [
        ("S1", "Set-up",
         "O (owner, holding fit tokens), S (subscriber) on another machine; Q = a quorum restarted so it is "
         "the only one set up on its node", "the participants exist"),
        ("S2", "A contract executed {} times by its owner".format(SC_EXECUTES),
         "O deploys a contract, S subscribes, O executes it {} times one after the other; read O's and S's "
         "logs for those minutes".format(SC_EXECUTES),
         "all accepted; the last {e} executes no more than {s:.0f}% slower than the first {e} (median, plus "
         "{k}s); O's chain 1 + {n} entries and S's the same; no restart; no panic in O's or S's log".format(
             e=EDGE, s=SLOWER * 100, k=SLACK, n=SC_EXECUTES)),
        ("S3", "An NFT executed {} times by its owner".format(NFT_EXECUTES),
         "as S2, with an NFT executed {} times".format(NFT_EXECUTES), "as S2"),
        ("S4", "The chains at the end",
         "tokenchain_index for the contract and the NFT on O's, S's and Q's node; every row of both",
         "the index equal to the chain (ids in position order) on every node; nothing Locked"),
    ],
    "UPLOAD-LEAK": [
        ("S1", "Set-up", "D = a DID on a pool node; list the did* files in its node's folder",
         "the folder can be read"),
        ("S2", "Create NFTs and contracts",
         "D creates {n} NFTs and {n} contracts (uploads only, nothing deployed); list the did* files written "
         "in the node's folder since the step began".format(n=UPLOADS),
         "all accepted; no did* file written"),
    ],
    "SERVER-HOST": [
        ("S1", "Set-up",
         "N = a pool node; its config.toml has [server] host = \"0.0.0.0\" (set by the deploy) and the "
         "controller reaches its API; config.toml copied to config.toml.lab-bak",
         "the node answers"),
        ("S2", "No [server] section",
         "the lab removes the [server] section from N's config.toml and restarts N; reads config.toml, N's "
         "log, its API from the controller and at localhost on its own machine",
         "Rubix adds [server] host = \"localhost\" to config.toml and listens on localhost only: answers on "
         "its machine, not from the controller"),
        ("S3", "Back to all interfaces",
         "the lab sets host = \"0.0.0.0\" and restarts N (always run - it puts N back)",
         "listens on all interfaces: the controller reaches the API, the node receives"),
    ],
}

OWN_INFO = {
    "PART-HOPS": ("PR #752 - half a token passes through {} holders on {} machines.".format(
        PART_HOLDERS, PART_HOLDERS), "Every hop accepted and delivered."),
    "NFT-LOCK": ("PRs #744, #741 - NFT executes that fail, race or are interrupted by a crash leave no lock.",
                 "No NFT row Locked afterwards; a crash's lock released at the start."),
    "LONG-CHAIN": ("PRs #756, #753, #741 - a contract executed {} times and an NFT {} times by their "
                   "owner.".format(SC_EXECUTES, NFT_EXECUTES),
                   "No slowdown, the chain index whole, the subscriber's chain equal, no panic."),
    "UPLOAD-LEAK": ("PR #755 - {} NFTs and {} contracts created on one node.".format(UPLOADS, UPLOADS),
                    "No did* file written in the node's folder."),
    "SERVER-HOST": ("PR #762 - the API address from config.toml's [server] host.",
                    "localhost only without the section (added by Rubix); all interfaces with 0.0.0.0."),
}

OWN_CASES = {"PART-HOPS": part_hops, "NFT-LOCK": nft_lock, "LONG-CHAIN": long_chain,
             "UPLOAD-LEAK": upload_leak, "SERVER-HOST": server_host}

# Run order: PR #769 first, the restarts of SERVER-HOST last.
CASES = dict(unpledged_cases.CASES)
CASES.update(OWN_CASES)
ORDER = list(unpledged_cases.ORDER) + ["PART-HOPS", "NFT-LOCK", "LONG-CHAIN", "UPLOAD-LEAK", "SERVER-HOST"]
NEEDS = dict(unpledged_cases.NEEDS)
NEEDS.update((t, {"senders": 0, "receivers": 0, "quorums": 0, "exclusive": True}) for t in OWN_CASES)
NO_DELAY_RERUN = set(ORDER)
PURPOSE = dict(unpledged_cases.PURPOSE)
PURPOSE.update(OWN_PURPOSE)
STEPS = dict(unpledged_cases.STEPS)
STEPS.update(OWN_STEPS)
CASE_INFO = dict((t, ("PR #769 - " + a, b)) for t, (a, b) in unpledged_cases.CASE_INFO.items())
CASE_INFO.update(OWN_INFO)

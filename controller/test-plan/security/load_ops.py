#!/usr/bin/env python3
"""Continuous and bulk part-token load, for port_necessity.py's ladder.

The ladder's first runs moved 1 RBT - one whole token, once, or once from each
of N machines at the same instant. That measured what a node needs while it is
already connected, and the answer was "no inbound port at all". Two things in
real load can change that answer, and neither can be seen with a single whole
token:

1. A connection evicted from the conntrack table is no longer ESTABLISHED, so
   the drop rules start to bite. Only sustained traffic can reach that point.
2. A part token drags in nodes that were never peers. The quorum fetches the
   parent's whole-token genesis and chain from whoever holds it
   (core/consensus/checks.go, ValidateMinterAllowlist /
   ValidateSplitParentsAgainstFullnode), so a node that has never spoken to
   this one may dial IN - and then the swarm port is needed inbound.

So each rung of the ladder can now run a WINDOW instead of a transfer:

  * continuous: every counterparty machine sends a small part transfer, one
    after another, for the whole window - duration and connection churn.
  * bulk: one transfer carrying `--bulk-tokens` part tokens (100 RBT as 1000
    tokens of 0.1, which is the shape the user asked for) into or through the
    node under test.

Nothing here decides anything. It records what happened, at what scale, after
how many transfers and how long, with every refusal classified by Rubix's own
words (rubix_reasons.classify), so a core bug or a token problem is never
counted as a port problem.
"""

import math
import os
import re
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _path in (os.path.abspath(os.path.join(_HERE, "..", "..")),
              os.path.abspath(os.path.join(_HERE, "..", "full-test"))):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import rubix_client as rc          # noqa: E402
import db_client as db             # noqa: E402
import rubix_reasons               # noqa: E402

# Each continuous transfer: one 0.1 part token. Small on purpose - the quorum
# pledges at least the value of every transfer it signs and holds the pledge
# until the receiver spends onward (core/callback.go:14-19), so the window's
# whole value has to be sitting in the signer's wallet before it starts.
PART_RBT = 0.1

# The grain every parcel is built from. 0.1 is the coarsest denomination that
# still gives 1,000 tokens for 100 RBT, which is what was asked for.
GRAIN = 0.1

# Each shaping send delivers four 0.1 tokens: a 0.4 payment from a wallet with
# no 0.1s splits a whole token down the denom tree to level 2 and takes four
# leaves (core/parts/denom.go, getLevelStart: 1 -> 2 x 0.5 -> 5 x 0.1).
SHAPE_CHUNK = 0.4

# Spare tokens a parcel carries beyond the ones it will send. A wallet holding
# exactly 1,000 x 0.1 CANNOT pay 100 RBT: core/parts/parts.go sums token values
# as float64 and compares `totalBalance < transferAmount` with no rounding to
# 3dp, so 1,000 x 0.1 reads as 99.9999999999986 and the payment is refused
# (R-05, seen as "current balance 125.92999999999999, transfer amount 125.93").
PARCEL_SPARE = 20

DROP_PAYER_AFTER = 5             # refusals in a row for want of a token
SAMPLE_EVERY = 5                 # seconds between machine readings
SETTLE = 3


def parcel_amount(tokens):
    """The RBT to send so that exactly `tokens` tokens of GRAIN move."""
    return round(tokens * GRAIN, 3)


# ---------------------------------------------------------------------------
# The machine, sampled while the window runs
# ---------------------------------------------------------------------------

class Sampler(object):
    """Reads the machines under load every few seconds, in the background.

    conntrack, because an evicted connection is the one way a closed port can
    start to matter. Rubix's own RSS, because a quorum's memory grows with the
    SQUARE of the tokens in one transfer (R-03: 500 RBT +2.2 GB, 1,000 +8.8 GB,
    then the kernel killed it) - and a 1,000-token parcel is exactly that shape.
    Without this reading, a node killed for memory looks like a node that
    needed a port."""

    def __init__(self, machines):
        # machines: [(Machine, slot, label)] - the node under test and, when it
        # is elsewhere, the signing quorum.
        self.machines = machines
        self.samples = []
        self._stop = threading.Event()
        self._thread = None

    def _read_one(self, machine, slot, label):
        ok, out = machine.run(
            "p=$(systemctl show -p MainPID --value rubixgoplatform@{s} 2>/dev/null); "
            "echo \"pid=$p\"; "
            "ps -o rss= -p \"$p\" 2>/dev/null | tr -d ' ' | sed 's/^/rss=/'; "
            "cat /proc/sys/net/netfilter/nf_conntrack_count "
            "/proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null | sed 's/^/ct=/'; "
            "ss -tanH 2>/dev/null | wc -l | sed 's/^/sock=/'".format(s=slot),
            timeout=30)
        if not ok:
            return None
        got = {"label": label, "at": time.time()}
        cts = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("pid="):
                got["pid"] = line[4:].strip()
            elif line.startswith("rss="):
                try:
                    got["rss_mb"] = round(int(line[4:]) / 1024.0)
                except ValueError:
                    pass
            elif line.startswith("ct="):
                try:
                    cts.append(int(line[3:]))
                except ValueError:
                    pass
            elif line.startswith("sock="):
                try:
                    got["tcp_sockets"] = int(line[5:])
                except ValueError:
                    pass
        if len(cts) >= 2:
            got["conntrack"], got["conntrack_max"] = cts[0], cts[1]
        return got

    def _loop(self):
        while not self._stop.is_set():
            for machine, slot, label in self.machines:
                try:
                    got = self._read_one(machine, slot, label)
                except Exception:
                    got = None
                if got:
                    self.samples.append(got)
            self._stop.wait(SAMPLE_EVERY)

    def start(self):
        if not self.machines:
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=SAMPLE_EVERY + 35)
        return self.summary()

    def summary(self):
        """Peaks per machine, and whether Rubix was replaced while we watched -
        a MainPID that changes mid-window is a restart or a kernel kill."""
        out = {"readings": len(self.samples), "by_node": {}}
        for got in self.samples:
            node = out["by_node"].setdefault(
                got["label"], {"rss_peak_mb": 0, "conntrack_peak": 0,
                               "conntrack_max": 0, "tcp_peak": 0, "pids": []})
            node["rss_peak_mb"] = max(node["rss_peak_mb"], got.get("rss_mb", 0))
            node["conntrack_peak"] = max(node["conntrack_peak"], got.get("conntrack", 0))
            node["conntrack_max"] = max(node["conntrack_max"], got.get("conntrack_max", 0))
            node["tcp_peak"] = max(node["tcp_peak"], got.get("tcp_sockets", 0))
            pid = got.get("pid", "")
            if pid and pid != "0" and pid not in node["pids"]:
                node["pids"].append(pid)
        for node in out["by_node"].values():
            node["rubix_replaced"] = len(node["pids"]) > 1
        return out


def oom_since(machine, since):
    """Kernel kills of Rubix on this machine since `since` (epoch seconds).

    R-03 again: the node under test can be killed for memory in the middle of a
    rung. That has nothing to do with ports, and the rung must say so."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since - 5))
    ok, out = machine.run(
        "journalctl -k --since '{}' --no-pager 2>/dev/null | "
        "grep -i -E 'Out of memory|oom-kill' | tail -20".format(stamp), timeout=45)
    if not ok:
        return []
    return [line.strip()[:200] for line in out.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Refusals: Rubix's own words, grouped and attributed
# ---------------------------------------------------------------------------

# A refusal that means the lab could not reach the node at all - the only kind
# a closed port can produce. Everything else came back from Rubix, which means
# Rubix answered, which means the port was open enough to ask.
_UNREACHED = re.compile(
    r"timed out|timeout|refused|unreachable|no route|connection reset|"
    r"connection aborted|remote end closed|broken pipe|cannot assign|"
    r"temporary failure|name or service", re.I)

# Refusals already known to be Rubix's, so a window never reports them as a
# port finding. Each is in controller/test-plan/RUBIX-ISSUES.md.
KNOWN = [
    (re.compile(r"deadlock detected|40P01", re.I),
     "R-01 token_denom deadlock on concurrent fractional pledges"),
    (re.compile(r"failed to update token_denom", re.I),
     "R-01/R-30 the token_denom counter write failed"),
    (re.compile(r"not found in quorum tokens|marked unpledged", re.I),
     "R-08 a former quorum cannot spend what it pledged (checks.go:309)"),
    (re.compile(r"insufficient balance: current balance", re.I),
     "R-05 balance summed as float64 and compared without rounding"),
    (re.compile(r"Quorum is not setup", re.I),
     "R-15 quorum setup lost - it lives in memory and dies with the process"),
    (re.compile(r"invalid epoch", re.I),
     "R-20 zero clock tolerance on epoch (checks.go:61)"),
    (re.compile(r"chain mismatch after sync|previous transaction id mismatch", re.I),
     "R-04/R-07 the quorum's copy of the chain disagrees"),
    (re.compile(r"did not exist with the peer", re.I),
     "R-14 a swallowed connection failure, reported as a missing DID"),
    # Narrowed on 2026-12-29: this was `genesis|minter|allowlist`, which matched
    # any message mentioning a genesis transaction - including "failed to
    # persist genesis transaction, err: ... failed to update token_denom",
    # which is the counter write above, not the allowlist. The whole 12-29 load
    # run read as R-31 because of it.
    (re.compile(r"ValidateMinterAllowlist|whole-token genesis|"
                r"genesis transaction is not allowed|"
                r"transaction not found at height 0", re.I),
     "R-31 the whole-token genesis could not be fetched for a part"),
]

# A shortage, not a port and not a bug: the wallet held no token the planner
# could take at that moment. Checked BEFORE the list above, because the message
# arrives wrapped in a pledge or build failure that would otherwise be read as
# the quorum refusing. The 2026-12-29 run's tight rungs were decided by this -
# 1,844 of 1,868 refusals at swarm-peers and 2,489 of 2,629 at all-shut - the
# quorum having pledged every token it had, each pledge held until the receiver
# spends onward (core/callback.go:14-19).
SHORTAGE = (re.compile(r"no tokens provided|failed to lock tokens for split", re.I),
            "the payer or the quorum had no token the planner could take - a "
            "shortage, not a port")


def classify_refusal(message, called="", under_test=""):
    """One refusal, placed. Returns a dict: Rubix's words, whether the lab ever
    got an answer, whether that call even went to the node whose ports are
    closed, the product issue it is already known to be, and whatever
    rubix_reasons can read out of it (side, stage, code).

    `called` is the node the lab called - the payer, whose API starts the
    transfer. Only when that is the node under test can an unanswered call mean
    anything about ports. On 2026-12-29 every "never reached Rubix" in the
    receiver rungs was the lab's own 60 s client timeout waiting on a
    COUNTERPARTY's API, whose ports the rung never touched."""
    text = (message or "").strip()
    out = {"reason": text[:300], "reached_rubix": not bool(_UNREACHED.search(text)),
           "known_issue": "", "called": called,
           "at_node_under_test": bool(called) and called == under_test}
    for pattern, name in KNOWN:
        if pattern.search(text):
            out["known_issue"] = name
            break
    if not out["known_issue"] and SHORTAGE[0].search(text):
        out["known_issue"] = SHORTAGE[1]
    try:
        placed = rubix_reasons.classify(text)
        out["side"] = placed.get("side", "")
        out["stage"] = placed.get("stage", "")
        out["explain"] = placed.get("explain", "")
        out["code"] = placed.get("code", "")
        facts = placed.get("facts") or {}
    except Exception:
        facts = {}
    # "insufficient balance: current balance X, transfer amount Y" is the same
    # sentence whether the wallet was genuinely short or whether it held the
    # value and the float sum fell a hair below it (R-05). Only the second is
    # the product bug, and only the numbers tell them apart - a window whose
    # payer simply ran dry must not be filed as a Rubix finding.
    if out["known_issue"].startswith("R-05"):
        try:
            short = abs(float(facts["balance_summed"]) - float(facts["amount"]))
            if short > 0.0005:
                out["known_issue"] = ""
                out["explain"] = ("the payer's wallet was genuinely short by {:.3f} "
                                  "RBT - the lab's funding, not Rubix".format(short))
        except (KeyError, TypeError, ValueError):
            out["known_issue"] = ""
            out["explain"] = ("a balance refusal whose numbers could not be read - "
                              "it may be R-05 or an empty wallet")
    return out


def group_refusals(items, under_test=""):
    """Refusals grouped by what they say, commonest first. The count matters:
    "16 of 120" is the finding, not the sixteen separate lines.

    `items` is [(message, the node the lab called)]."""
    groups = {}
    for item in items:
        message, called = item if isinstance(item, (tuple, list)) else (item, "")
        placed = classify_refusal(message, called, under_test)
        key = (placed["known_issue"], placed["reached_rubix"],
               placed["at_node_under_test"], placed["reason"][:120])
        if key not in groups:
            placed["count"] = 0
            groups[key] = placed
        groups[key]["count"] += 1
    return sorted(groups.values(), key=lambda g: -g["count"])


def unreached_at_node(groups):
    """Refusals where the lab called the NODE UNDER TEST and got no answer -
    the only kind a closed port can produce. Anything else came back from
    Rubix, or was a call to a machine this rung did not touch."""
    return sum(g["count"] for g in groups
               if not g["reached_rubix"] and g["at_node_under_test"])


# ---------------------------------------------------------------------------
# The parts bank and the parcel
# ---------------------------------------------------------------------------

def count_grain(host, did):
    """How many Free tokens of exactly GRAIN this DID holds, and whether it
    holds anything whole. A whole token would be taken first
    (core/wallet/token_lock.go:411-560, largest denomination first), so the
    transfer would carry a hundred tokens instead of a thousand."""
    try:
        values = db.free_token_values(host, did)
    except db.DBUnavailable:
        return None, None
    grain = sum(1 for v in values if abs(v - GRAIN) < 1e-9)
    whole = sum(1 for v in values if v >= 1.0)
    return grain, whole


def find_parts_bank(candidates, need):
    """A DID already holding `need` tokens of GRAIN and nothing whole.

    Shaping one costs hundreds of small transfers, so it is worth looking
    first: once a bank exists on the fleet it stays, and every later run can
    hand a parcel over in a single transfer."""
    best = None
    for node, did in candidates:
        grain, whole = count_grain(node["host"], did)
        if grain is None:
            continue
        if grain >= need and not whole:
            return node, did, grain, "already held {} tokens of {}".format(grain, GRAIN)
        if best is None or grain > best[2]:
            best = (node, did, grain)
    if best:
        return None, None, best[2], ("the fullest wallet held {} tokens of {} - "
                                     "{} are needed".format(best[2], GRAIN, need))
    return None, None, 0, "no candidate wallet could be read"


def _pay_chunks(sink, sink_did, target, target_did, sends, say=print):
    """`sends` payments of SHAPE_CHUNK from the sink to the target, each one
    delivering four 0.1 tokens. The sink is funded first - a payer short of RBT
    is a shortage, and no test may fail for one (rc.fund_did now mints at the
    faucet if the faucet itself is short). Returns (made, refusals)."""
    need_rbt = round(sends * SHAPE_CHUNK + 5, 3)
    try:
        held = db.wallet_totals(sink["host"], sink_did).get(db.FREE, (0.0, 0))[0]
    except Exception:
        held = 0.0
    if held < need_rbt:
        ok, note = rc.fund_did(sink["host"], sink_did, int(need_rbt - held) + 2)
        say("      the payer of the parts was topped up to {} RBT: {}".format(
            need_rbt, note))
    done, refused = 0, []
    for i in range(sends):
        ok, message, _ = rc.initiate_transaction(
            sink["host"], sink_did, target_did, rbt=SHAPE_CHUNK,
            memo="port-necessity: build part tokens")
        if ok:
            done += 1
        else:
            refused.append(str(message)[:160])
            if len(refused) > 20:
                break
        if (i + 1) % 50 == 0:
            grain, _ = count_grain(target["host"], target_did)
            say("      ... {} payments made, the wallet holds {} part tokens"
                .format(i + 1, grain))
    time.sleep(SETTLE)
    return done, refused


def shape_parts_bank(bank, bank_did, sink, sink_did, need, quorum_did, say=print):
    """Turn `bank` into a wallet of `need` tokens of GRAIN and nothing else.

    Whole tokens go to the sink first, because selection takes the largest
    denomination first and would never touch the parts. Then the sink pays the
    bank back in SHAPE_CHUNK payments, each of which delivers four 0.1 tokens.
    Slow - and done once: the bank is named in the report so the next run finds
    it with find_parts_bank and skips all of this."""
    sends = int(math.ceil(need / (SHAPE_CHUNK / GRAIN)))
    say("      shaping a parts bank on {}: {} payments of {} RBT, "
        "about {} minutes".format(bank["host"], sends, SHAPE_CHUNK,
                                  max(1, int(sends * 2 / 60.0))))

    try:
        values = db.free_token_values(bank["host"], bank_did)
    except db.DBUnavailable as exc:
        return False, str(exc)
    whole = int(sum(v for v in values if v >= 1.0))
    if whole:
        ok, message, _ = rc.initiate_transaction(
            bank["host"], bank_did, sink_did, rbt=whole,
            memo="port-necessity: clear whole tokens off the parts bank")
        if not ok:
            return False, "could not move {} whole RBT off the bank: {}".format(
                whole, str(message)[:160])
        time.sleep(SETTLE)

    made, refused = _pay_chunks(sink, sink_did, bank, bank_did, sends, say)

    grain, whole = count_grain(bank["host"], bank_did)
    if grain is None:
        return False, "the bank's wallet could not be read"
    if grain < need:
        return False, ("the bank holds {} tokens of {}, {} were needed; {} of {} "
                       "payments went through, {} were refused: {}".format(
                           grain, GRAIN, need, made, sends, len(refused),
                           "; ".join(refused[:2]) or "none"))
    return True, "the bank holds {} tokens of {} after {} payment(s){}".format(
        grain, GRAIN, made, " and {} whole".format(whole) if whole else "")


def place_parcel(bank, bank_did, holder, holder_did, tokens, quorum_did, say=print):
    """Move a parcel of `tokens` part tokens from the bank to `holder`, in ONE
    transfer. The holder then holds a shaped wallet of its own, so the parcel
    can be passed on the same way for the rest of the run."""
    if holder["host"] == bank["host"] and holder_did == bank_did:
        return True, "the bank is the holder", bank_did
    amount = parcel_amount(tokens)
    ok, message, result = rc.initiate_transaction(
        bank["host"], bank_did, holder_did, rbt=amount,
        memo="port-necessity: hand the parcel over",
        timeout=rc.transfer_timeout(amount) + int(tokens * 0.5))
    if not ok:
        return False, "the parcel could not be handed over: {}".format(str(message)[:200]), ""
    tx = _tx_of(result)
    _wait_credited(holder["host"], holder_did, tx, tokens)
    grain, whole = count_grain(holder["host"], holder_did)
    if grain is not None and grain < tokens:
        return False, ("the holder received {} tokens of {}, {} were expected"
                       .format(grain, GRAIN, tokens)), tx
    return True, "{} holds {} tokens of {}{}".format(
        holder["host"], grain, GRAIN,
        " and {} whole - selection would take those first".format(whole) if whole else ""), tx


def ensure_parcel(role, who, parcel, extra_parts=0, say=print):
    """With the ports OPEN, put the parcel where this rung's payer needs it.

    Two things have to be true of the payer's wallet, and both are easy to lose
    between rungs. It must hold more part tokens than it is about to send, or
    the float-summed balance check refuses the payment (R-05, PARCEL_SPARE
    above). And it must hold NO whole token, because selection takes the largest
    denomination first (core/wallet/token_lock.go:411-560) - a single whole RBT
    from a faucet top-up would turn a thousand-token transfer into a
    hundred-token one without saying so."""
    if not parcel:
        return True, "no parcel was built"
    under_test, holder = who["under_test"], parcel["holder"]
    if role == "sender":
        payer, payer_did = under_test, who["dids"][under_test["host"]]
    else:
        payer, payer_did = holder, parcel["did"]
    # `extra_parts` is for the rung where the payer also carries the window's
    # continuous load out of the same wallet: without it the bulk transfer
    # takes the parcel and the continuous transfers are refused for an empty
    # wallet, which has nothing to do with ports.
    need = parcel["tokens"] + PARCEL_SPARE + extra_parts
    notes = []

    # Whole tokens off the payer first - they would be spent before the parts.
    try:
        values = db.free_token_values(payer["host"], payer_did)
    except db.DBUnavailable as exc:
        return False, str(exc)
    whole = int(sum(v for v in values if v >= 1.0))
    if whole:
        sink = who["receiver"] if payer["host"] != who["receiver"]["host"] else who["sender"]
        ok, message, _ = rc.initiate_transaction(
            payer["host"], payer_did, who["dids"][sink["host"]], rbt=whole,
            memo="port-necessity: keep whole tokens out of the parcel")
        if not ok:
            return False, "could not clear {} whole RBT off the payer: {}".format(
                whole, str(message)[:160])
        notes.append("moved {} whole RBT off {}".format(whole, payer["host"]))
        time.sleep(SETTLE)

    grain, _ = count_grain(payer["host"], payer_did)
    if grain is None:
        return False, "the payer's wallet could not be read"
    if grain >= need:
        return True, "; ".join(notes + ["{} holds {} part tokens".format(
            payer["host"], grain)])

    # Short: take the shortfall from whoever holds the most parts. The bank is
    # the fallback, so a parcel can always be rebuilt without shaping again.
    short = need - grain
    candidates = [(who[k], who["dids"][who[k]["host"]])
                  for k in ("under_test", "sender", "receiver")]
    candidates.append((parcel["bank"], parcel["bank_did"]))
    best, best_count = None, 0
    for node, did in candidates:
        if node["host"] == payer["host"] and did == payer_did:
            continue
        have, _w = count_grain(node["host"], did)
        if have and have > best_count:
            best, best_count = (node, did), have
    if not best or best_count < short:
        # No wallet in the run holds enough parts. Make them: whole RBT comes
        # from the faucet (which mints if it is short), and SHAPE_CHUNK
        # payments turn it into 0.1 tokens. Slow, and the alternative is a
        # window with no bulk transfer, which is a shortage deciding the test.
        say("      no wallet holds {} part tokens (the fullest had {}) - making "
            "them".format(short, best_count))
        sink = who["receiver"] if payer["host"] != who["receiver"]["host"] \
            else who["sender"]
        made, refused = _pay_chunks(
            sink, who["dids"][sink["host"]], payer, payer_did,
            int(math.ceil(short / (SHAPE_CHUNK / GRAIN))), say)
        grain, _ = count_grain(payer["host"], payer_did)
        notes.append("made {} payment(s) of {} into {}".format(
            made, SHAPE_CHUNK, payer["host"]))
        if grain is None or grain < parcel["tokens"]:
            return False, "; ".join(notes + [
                "{} still holds {} part tokens of the {} needed{}".format(
                    payer["host"], grain, need,
                    "; refused: " + refused[0] if refused else "")])
        return True, "; ".join(notes + ["{} holds {} part tokens".format(
            payer["host"], grain)])
    source, source_did = best
    amount = parcel_amount(short)
    ok, message, result = rc.initiate_transaction(
        source["host"], source_did, payer_did, rbt=amount,
        memo="port-necessity: top the parcel up",
        timeout=rc.transfer_timeout(amount) + int(short * 0.5))
    if not ok:
        return False, "could not move {} part tokens to the payer: {}".format(
            short, str(message)[:160])
    _wait_credited(payer["host"], payer_did, _tx_of(result), short)
    grain, _ = count_grain(payer["host"], payer_did)
    notes.append("moved {} part tokens from {} to {}".format(
        short, source["host"], payer["host"]))
    if grain is not None and grain < parcel["tokens"]:
        return False, "; ".join(notes + ["the payer still holds only {} part tokens"
                                         .format(grain)])
    return True, "; ".join(notes + ["{} holds {} part tokens".format(payer["host"], grain)])


def _tx_of(result):
    if isinstance(result, dict):
        return str(result.get("transactionID") or result.get("TransactionID") or "")
    return ""


def _wait_credited(host, did, tx, tokens, extra=0):
    """Wait for a transfer to be credited to the receiver's DID on its own node
    - a transaction_units row (db_client.received). A transactions row is not
    enough: a node that pledged for an earlier hop records the transaction too
    (post_consensus_persistence.go:136)."""
    if not tx:
        return False
    deadline = time.time() + 60 + 0.5 * tokens + extra
    while time.time() < deadline:
        try:
            if db.received(host, [(tx, did)]):
                return True
        except Exception:
            return False          # its database is shut - read again later
        time.sleep(3)
    return False


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------

def run_under_load(role, who, others, parcel, window, gap, roles_for, say=print,
                   collect_tx=False):
    """One rung of the ladder, under load, for one role.

    `parcel` is {"holder": node, "did": did, "tokens": n} or None. Returns
    (record, pending) - pending is the transfers whose delivery could not be
    read because the profile had closed the reader's own database.

    `collect_tx` keeps every accepted transaction id in the record. The
    fullnode watch needs them - a fullnode's job is to record what the fleet
    publishes, so the only way to judge it is to ask its database for the very
    transactions this window made. They are thousands of strings, so they are
    kept only when asked for and are taken out again before the report is
    written."""
    under_test = who["under_test"]
    sender, receiver, quorum = roles_for(role, who)
    started = time.time()
    deadline = started + window

    # Who pays whom, continuously, for the whole window. The node under test is
    # always one end of it, except as quorum - where it is in the middle and
    # the traffic it must answer is the pledge and signature requests.
    if role == "sender":
        pairs = [(under_test, who["dids"][under_test["host"]], node, did)
                 for node, did in others]
    elif role == "receiver":
        pairs = [(node, did, under_test, who["dids"][under_test["host"]])
                 for node, did in others]
    else:
        pairs = [(node, did, receiver, who["dids"][receiver["host"]])
                 for node, did in others]

    sent, lock = [], threading.Lock()
    stop = threading.Event()
    # A payer whose own wallet has nothing the planner can take will refuse
    # instantly, for ever: on 2026-12-29 one machine burned 139 of a window's
    # attempts that way in all eight windows, and an instant refusal makes the
    # loop spin, so it crowded out the payers that were working. Such a payer is
    # taken out of the window and named. The node under test is never dropped -
    # it is the subject, and its own shortage is a reading, not noise.
    dropped = []

    def keep_paying(pair):
        s_node, s_did, r_node, r_did = pair
        n, short_in_a_row = 0, 0
        while not stop.is_set() and time.time() < deadline:
            n += 1
            at = time.time()
            ok, message, result = rc.initiate_transaction(
                s_node["host"], s_did, r_did, rbt=PART_RBT,
                memo="port-necessity {} continuous".format(role))
            why = "" if ok else str(message or "")[:200]
            with lock:
                sent.append({"from": s_node["host"], "to": r_node["host"],
                             "r_did": r_did, "accepted": bool(ok),
                             "tx": _tx_of(result) if ok else "",
                             "why": why,
                             "secs": round(time.time() - at, 1),
                             "at_s": round(at - started, 1), "n": n})
            if ok or not SHORTAGE[0].search(why):
                short_in_a_row = 0
            else:
                short_in_a_row += 1
                if (short_in_a_row >= DROP_PAYER_AFTER
                        and s_node["host"] != under_test["host"]):
                    with lock:
                        dropped.append({
                            "host": s_node["host"], "did": s_did,
                            "after_attempts": n,
                            "at_s": round(time.time() - started, 1),
                            "why": why})
                    say("         {} dropped from this window: {} refusals in a "
                        "row for want of a token it could take"
                        .format(s_node["host"], short_in_a_row))
                    return
            if not stop.is_set():
                stop.wait(gap)

    # The bulk parcel: one transfer carrying every part token it holds.
    bulk = {"tokens_wanted": parcel["tokens"] if parcel else 0}

    def send_parcel():
        if not parcel:
            bulk["skipped"] = "no parcel was built"
            return
        holder, holder_did = parcel["holder"], parcel["did"]
        if role == "sender":
            payer, payer_did = under_test, who["dids"][under_test["host"]]
            payee, payee_did = holder, holder_did
        elif role == "receiver":
            payer, payer_did = holder, holder_did
            payee, payee_did = under_test, who["dids"][under_test["host"]]
        else:
            payer, payer_did = holder, holder_did
            payee, payee_did = receiver, who["dids"][receiver["host"]]
        amount = parcel_amount(parcel["tokens"])
        bulk.update({"amount_rbt": amount, "from": payer["host"], "to": payee["host"]})
        at = time.time()
        ok, message, result = rc.initiate_transaction(
            payer["host"], payer_did, payee_did, rbt=amount,
            memo="port-necessity {} bulk".format(role),
            timeout=rc.transfer_timeout(amount) + int(parcel["tokens"] * 0.5))
        bulk["secs"] = round(time.time() - at, 1)
        bulk["at_s"] = round(at - started, 1)
        bulk["accepted"] = bool(ok)
        bulk["tx"] = _tx_of(result) if ok else ""
        if not ok:
            bulk["why"] = str(message or "")[:300]
        bulk["payee_did"] = payee_did
        bulk["payee_host"] = payee["host"]

    say("      window of {}s: {} machine(s) paying {} RBT every {}s, and one "
        "transfer of {} part tokens".format(
            window, len(pairs), PART_RBT, gap,
            parcel["tokens"] if parcel else 0))

    workers = [threading.Thread(target=keep_paying, args=(p,), daemon=True)
               for p in pairs]
    bulk_thread = threading.Thread(target=send_parcel, daemon=True)
    for worker in workers:
        worker.start()
    bulk_thread.start()
    bulk_thread.join(timeout=max(0, deadline - time.time()) + 600)
    for worker in workers:
        worker.join(timeout=120)
    stop.set()

    # What the window did. Delivery is read now; anything whose reader's own
    # database the profile had closed is handed back as pending.
    accepted = [s for s in sent if s["accepted"] and s["tx"]]
    refused = [s for s in sent if not s["accepted"]]
    credited, pending = 0, []
    by_receiver = {}
    for s in accepted:
        by_receiver.setdefault((s["to"], s["r_did"]), []).append(s["tx"])
    # A receiver credits an incoming transfer a second or two after the
    # sender's call returns, so the last transfers of the window need time
    # before they are counted - polled, never read once.
    waiting = dict(((host, did), set(txs)) for (host, did), txs in by_receiver.items())
    settle_until = time.time() + 60 + 0.2 * len(accepted)
    while waiting and time.time() < settle_until:
        for key in list(waiting):
            host, did = key
            try:
                got = db.received(host, [(tx, did) for tx in waiting[key]])
            except Exception:
                # Its own database is shut by this profile - read once reopened.
                pending += [(tx, host, did) for tx in waiting.pop(key)]
                continue
            found = set(tx for tx, _d in got)
            credited += len(found)
            waiting[key] -= found
            if not waiting[key]:
                waiting.pop(key)
        if waiting:
            time.sleep(3)
    for (host, did), txs in waiting.items():
        pending += [(tx, host, did) for tx in txs]

    if bulk.get("accepted") and bulk.get("tx"):
        if not _wait_credited(bulk["payee_host"], bulk["payee_did"], bulk["tx"],
                              bulk["tokens_wanted"]):
            pending.append((bulk["tx"], bulk["payee_host"], bulk["payee_did"]))
            bulk["credited"] = "to read once the ports reopen"
        else:
            bulk["credited"] = "yes"

    # How many tokens the bulk transfer really carried, from the payer's own
    # record of it (transactions.info -> tokens.rbt). Worth reading rather than
    # assuming: a single whole token left in the payer's wallet would be spent
    # first and a "thousand token" transfer would carry a hundred.
    if bulk.get("accepted") and bulk.get("tx") and bulk.get("from"):
        try:
            got = db.tx_details(bulk["from"], [bulk["tx"]]).get(bulk["tx"]) or {}
            if got:
                bulk["tokens_carried"] = len(got.get("rbt") or [])
                bulk["parts_carried"] = sum(
                    1 for t in (got.get("rbt") or []) if t.get("parent"))
                bulk["quorum_pledged"] = sum(
                    len(q.get("pledged") or []) for q in (got.get("quorums") or []))
        except Exception:
            pass

    reasons = group_refusals([(s["why"], s["from"]) for s in refused],
                             under_test["host"])

    record = {
        "window_s": window, "elapsed_s": round(time.time() - started),
        "at_once": len(pairs), "gap_s": gap,
        "continuous": {
            "attempted": len(sent), "accepted": len(accepted),
            "credited": credited, "refused": len(refused),
            "never_reached_rubix": unreached_at_node(reasons),
            "no_answer_elsewhere": sum(
                g["count"] for g in reasons
                if not g["reached_rubix"] and not g["at_node_under_test"]),
            "shortages": sum(g["count"] for g in reasons
                             if g["known_issue"].startswith("the payer")),
            "first_refusal_at_s": min((s["at_s"] for s in refused), default=None),
            "first_refusal_after_n": min((s["n"] for s in refused), default=None),
            "reasons": reasons,
            "slowest_s": max((s["secs"] for s in sent), default=0),
            "payers_dropped": dropped,
            "paid_to_the_end": len(pairs) - len(dropped),
            "tx_ids": ([s["tx"] for s in accepted] if collect_tx else None),
        },
        "bulk": bulk,
        "sender": sender["host"], "receiver": receiver["host"],
        "quorum": quorum["host"],
    }
    return record, pending


def fullnode_saw(host, tx_ids):
    """How many of `tx_ids` this fullnode has recorded, accepted or rejected.

    A fullnode holds no DID and takes no part in a transfer: it subscribes to
    every published transaction (`core/core.go:259` SubscribeTxnSetup) and
    validates it on its own. So "did it still do its job with its ports shut"
    is answered by its own two tables, asked for the transactions this window
    made - rejected counts as done with it, exactly as the runner's pacing
    treats it (`rubix_client._fullnodes_have`).

    Raises db.DBUnavailable when its Postgres port is still shut - the caller
    reads it after the ports reopen."""
    if not tx_ids:
        return set()
    ids = list(tx_ids)
    rows = db.query(
        host,
        "SELECT id FROM fullnode_transactions WHERE id = ANY(%s) "
        "UNION "
        "SELECT transaction->>'ID' FROM fullnode_invalid_transactions "
        "WHERE transaction->>'ID' = ANY(%s)", (ids, ids))
    return set(r[0] for r in (rows or []) if r and r[0])


def fullnode_catch_up(host, tx_ids, wait=120, say=print):
    """Poll a fullnode until it has recorded every transaction of the window,
    or `wait` seconds pass. Returns (first_read, final_read, seconds_waited).

    Polled, never read once: a fullnode validates with about NumCPU/2 workers
    and retries three times ~6 s apart, so it is normally some way behind the
    fleet even with every port open. Being behind is a reading, not a failure -
    what matters is whether a rung made it worse."""
    started = time.time()
    first = None
    seen = set()
    while True:
        try:
            seen = fullnode_saw(host, tx_ids)
        except Exception:
            # Its database is not readable yet; the caller reopens and retries.
            if first is None:
                first = -1
            break
        if first is None:
            first = len(seen)
        if len(seen) >= len(tx_ids) or time.time() - started > wait:
            break
        time.sleep(5)
    return first, len(seen), round(time.time() - started, 1)


def settle_pending(pending, say=print):
    """Read, now the ports are open, the deliveries that could not be read
    while they were shut. Never guessed: a transfer accepted and not read is
    not a transfer that failed."""
    credited, missing = 0, []
    for tx, host, did in pending:
        if _wait_credited(host, did, tx, 0, extra=30):
            credited += 1
        else:
            missing.append(tx[:8])
    return {"read_after_reopen": len(pending), "credited": credited,
            "not_credited": missing[:20]}


def window_lines(record):
    """The window in plain lines, for the terminal."""
    out = []
    cont = record["continuous"]
    out.append("{} transfer(s) from {} machine(s): {} accepted, {} credited, {} refused"
               .format(cont["attempted"], record["at_once"], cont["accepted"],
                       cont["credited"], cont["refused"]))
    if cont["refused"]:
        out.append("the first refusal came after {}s and {} transfer(s) from that machine"
                   .format(cont["first_refusal_at_s"], cont["first_refusal_after_n"]))
        if cont["never_reached_rubix"]:
            out.append("{} of them were calls to the NODE UNDER TEST that went "
                       "unanswered - the only kind a closed port can cause"
                       .format(cont["never_reached_rubix"]))
        if cont.get("no_answer_elsewhere"):
            out.append("{} were calls to another machine that went unanswered - the "
                       "lab's own path or a slow transfer, not these ports"
                       .format(cont["no_answer_elsewhere"]))
        if cont.get("shortages"):
            out.append("{} were a token shortage at the payer or the quorum, not a "
                       "refusal of the operation".format(cont["shortages"]))
    if cont.get("payers_dropped"):
        out.append("{} of {} machine(s) were dropped mid-window for want of a token "
                   "they could spend; {} paid to the end".format(
                       len(cont["payers_dropped"]), record["at_once"],
                       cont.get("paid_to_the_end")))
        for gone in cont["payers_dropped"][:6]:
            out.append("  {} after {} attempt(s), at {}s: {}".format(
                gone["host"], gone["after_attempts"], gone["at_s"],
                gone["why"][:120]))
        for group in cont["reasons"][:4]:
            out.append("  x{} {}{}".format(
                group["count"],
                ("[{}] ".format(group["known_issue"]) if group["known_issue"] else ""),
                group["reason"][:150]))
    bulk = record.get("bulk") or {}
    if bulk.get("tokens_wanted"):
        if bulk.get("skipped"):
            out.append("the bulk transfer was not made: {}".format(bulk["skipped"]))
        elif bulk.get("accepted"):
            out.append("the bulk transfer of {} part tokens ({} RBT) was accepted in {}s, "
                       "credited: {}".format(bulk["tokens_wanted"], bulk.get("amount_rbt"),
                                             bulk.get("secs"), bulk.get("credited", "no")))
            if bulk.get("tokens_carried") is not None:
                out.append("  it really carried {} token(s), {} of them parts; the "
                           "quorum pledged {}".format(
                               bulk["tokens_carried"], bulk.get("parts_carried"),
                               bulk.get("quorum_pledged")))
        else:
            placed = classify_refusal(bulk.get("why", ""))
            out.append("the bulk transfer of {} part tokens was refused{}: {}".format(
                bulk["tokens_wanted"],
                " [{}]".format(placed["known_issue"]) if placed["known_issue"] else "",
                bulk.get("why", "")[:180]))
            out.append("  it {} Rubix".format(
                "reached" if placed["reached_rubix"] else "never reached"))
    return out

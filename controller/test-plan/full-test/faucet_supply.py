#!/usr/bin/env python3
"""Keep the faucet pair in funds, so no test fails for want of RBT.

User, 2026-12-29: "If the faucet, faucet quorum or any other DID balance is
less than the required for the test, will there be a auto minting in faucet and
faucet quorum and funding to the DIDs. If not, add that too, the test should not
fail because of shortage in tokens."

Three layers, and only the middle one was missing:

  * a TEST DID short of RBT is funded from the faucet by transfer. That has
    always been automatic (rubix_client.fund_did), and every runner uses it.
  * the FAUCET DID short of RBT had no top-up: the draw was simply refused.
  * the FAUCET QUORUM had no path at all. fund_did refuses to fund it from the
    faucet, and a quorum's pledge is held until the receiver spends onward
    (core/callback.go:14-19), so its free balance only ever falls across runs.
    Minting into its own range is the only way to raise it.

So this module mints - the one place in the lab that may, and only for the two
faucet DIDs, inside the token ranges the build itself allows them
(core/minterallowlist/mint_access_control.go, CustomNetAllowedMinters):

    faucet         level 60001, token numbers 1 - 2,150,000
    faucet quorum  level 60001, token numbers 2,150,001 - 4,300,000

Each minted 200,000 at the 2026-10 rebuild, so each has about 1.95 million
numbers left. Every other DID in the lab is still funded only by transfer from
the faucet - that rule does not change.

WHERE THE NEXT TOKEN NUMBER COMES FROM. `faucet-setup.py` starts a mint at
RANGE_START + what the DID currently HOLDS, which is right only before anything
has been spent: once the faucet has paid 150,000 RBT away, that arithmetic
points back inside numbers it already minted and the mint is refused as a
duplicate genesis. The high-water mark here is read from the node's own
database instead - the largest token number in its `tokenchain`, which keeps an
entry for every token it ever minted whether or not it still holds it - and
from this module's own ledger, whichever is higher.

THE LEDGER. Every mint is recorded in faucet-mint-ledger.json beside this file
(gitignored, like the rest of the lab's state). It is what the audits read for
the fleet's minted total, so AUDIT-START and AUDIT-END keep accounting for
every RBT in existence rather than for a hardcoded 400,000 (rbt_ledger.MINTED).

    python3 faucet_supply.py --check          # what both DIDs hold, read-only
    python3 faucet_supply.py --top-up         # mint up to the targets
    python3 faucet_supply.py --top-up --need 5000   # and cover this draw too
"""

import argparse
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rubix_client as rc            # noqa: E402
import db_client as db               # noqa: E402

EP_MINT = "/rubix/v1/tokens/generate_faucet_test"

# The custom-testnet level, and each faucet DID's own range of token numbers.
# Read off the build the fleet runs; a node rejects a token minted outside them.
LEVEL = 60001
RANGES = {"faucet": (1, 2150000), "faucet quorum": (2150001, 4300000)}

LEDGER = os.path.join(HERE, "faucet-mint-ledger.json")

# What each faucet DID minted at the 2026-10 rebuild, before this ledger
# existed. 200,000 each, which is where the fleet's 400,000 total comes from.
BASELINE = int(os.environ.get("RUBIX_FAUCET_BASELINE", "200000"))

# What each faucet DID should hold, and the point at which it is topped up.
# Free RBT, not held: a pledged token cannot be spent.
FAUCET_MIN = int(os.environ.get("RUBIX_FAUCET_MIN", "10000"))
FAUCET_TARGET = int(os.environ.get("RUBIX_FAUCET_TARGET", "50000"))
QUORUM_MIN = int(os.environ.get("RUBIX_FAUCET_QUORUM_MIN", "5000"))
QUORUM_TARGET = int(os.environ.get("RUBIX_FAUCET_QUORUM_TARGET", "25000"))

# Tokens per mint call. The call is synchronous and mints one genesis record per
# token, so a large batch is a long call; 2,000 keeps each under a few minutes.
BATCH = int(os.environ.get("RUBIX_FAUCET_MINT_BATCH", "2000"))

# Set RUBIX_FAUCET_NO_MINT=1 to leave the faucet exactly as it is - a run then
# fails for shortage as it did before, which is sometimes what you want.
ENABLED = os.environ.get("RUBIX_FAUCET_NO_MINT", "") not in ("1", "true", "yes")

_LOCK = threading.RLock()
MINTS = []          # what this process minted: for the run's report


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _free(host, did, port=None):
    """Free RBT for one DID. The database is the truth (it separates Free from
    Pledged); the API's balance is the fallback when psycopg2 is missing."""
    try:
        held = db.wallet_totals(host, did)
        return float(held.get(db.FREE, (0.0, 0))[0])
    except Exception:
        ok, detail, _ = rc.get_rbt_balance_detail(host, did,
                                                  port or rc.DEFAULT_PORT)
        return float(detail["balance"]) if ok and detail else 0.0


def ledger():
    try:
        with open(LEDGER, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def _write_ledger(data):
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, LEDGER)


def minted_total():
    """Every RBT ever minted on this fleet: the 200,000 each faucet DID minted
    at the rebuild, plus every top-up recorded here. The audits read this, so
    the fleet's accounting follows the supply instead of a fixed number.

    A DID with no entry still counts its baseline - otherwise topping up only
    the quorum would make the total read 225,000 instead of 425,000, and the
    audit would report the faucet's own 200,000 as missing."""
    data = ledger()
    total = 0.0
    for which in RANGES:
        entry = data.get(which) or {}
        total += float(entry.get("minted_total") or BASELINE)
    return total


def high_water(host, did, which):
    """The largest token number this DID has ever minted, and where that came
    from. Returns (number, source) - number 0 means nothing is known.

    `tokenchain` is the authority: it holds the genesis entry of every token the
    node minted, and the entry stays after the token is transferred away. The
    token numbers in a DID's own range belong to that DID by definition, which
    is why no `did` column is needed (tokenchain has none)."""
    start, end = RANGES[which]
    recorded = int((ledger().get(which) or {}).get("high_water") or 0)
    found = 0
    try:
        # regexp_match returns NULL for a token id that is not this level's
        # "<level>_<number>", so the cast is safe whatever order the planner
        # applies the filter in - an NFT or FT id is a hash and yields NULL
        # rather than an error.
        pattern = "^{}_([0-9]+)".format(LEVEL)
        rows = db.query(
            host,
            "SELECT MAX(n) FROM ("
            "  SELECT ((regexp_match(token_id, %s))[1])::bigint AS n FROM tokenchain"
            "  UNION ALL"
            "  SELECT ((regexp_match(token_id, %s))[1])::bigint AS n FROM tokens"
            ") AS all_numbers WHERE n BETWEEN %s AND %s",
            (pattern, pattern, start, end))
        if rows and rows[0] and rows[0][0]:
            found = int(rows[0][0])
    except Exception as exc:
        if not recorded:
            return 0, "the node's database could not be read ({})".format(
                str(exc)[:120])
    if found and recorded:
        return max(found, recorded), ("the node's own records" if found >= recorded
                                      else "this module's ledger")
    if found:
        return found, "the node's own records"
    if recorded:
        return recorded, "this module's ledger"
    return 0, "neither the database nor the ledger knows"


def status(say=None):
    """What both faucet DIDs hold, what they have minted, and what is left of
    their ranges. Read-only."""
    ok, note = rc.faucet_ready()
    out = {"faucet_ready": ok, "note": note, "by_did": {}}
    for which, host, did, floor, target in _pair():
        if not did:
            out["by_did"][which] = {"error": "the DID could not be read from " + host}
            continue
        hw, source = high_water(host, did, which)
        start, end = RANGES[which]
        row = {"host": host, "did": did, "free_rbt": _free(host, did),
               "high_water": hw, "high_water_from": source,
               "range": [start, end],
               "numbers_left": max(0, end - max(hw, start - 1)),
               "floor": floor, "target": target}
        out["by_did"][which] = row
        if say:
            say("   {:<14} {} free {:.0f} RBT (floor {}, target {}); minted up to "
                "number {} of {} - {} left, by {}".format(
                    which, host, row["free_rbt"], floor, target, hw or "none",
                    end, row["numbers_left"], source))
    return out


def _pair():
    """(name, host, did, floor, target) for the faucet and its quorum."""
    return [("faucet", rc.FAUCET_HOST, rc.FAUCET_DID, FAUCET_MIN, FAUCET_TARGET),
            ("faucet quorum", rc.FAUCET_QUORUM_HOST, rc.FAUCET_QUORUM_DID,
             QUORUM_MIN, QUORUM_TARGET)]


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------

def mint(which, host, did, count, batch=BATCH, say=print):
    """Mint `count` whole RBT for one faucet DID, continuing from its high-water
    mark. Returns (minted, note).

    Each token is one genesis record, 1 RBT (core/token.go
    generateCustomNetRBT), so count tokens = count RBT. A refusal that names a
    duplicate genesis means the high-water mark was behind the truth: the mark
    is read again and the batch retried once from beyond it, rather than the
    whole top-up being abandoned."""
    start_number, end = RANGES[which]
    minted = 0
    with _LOCK:
        hw, source = high_water(host, did, which)
        nxt = max(hw + 1, start_number)
        room = end - nxt + 1
        if room <= 0:
            return 0, ("{} has minted its whole range (up to number {}) - no more "
                       "can be minted by this DID".format(which, end))
        if count > room:
            say("      NOTE: {} asked for {} but only {} numbers are left in its "
                "range".format(which, count, room))
            count = room

        say("      minting {} RBT for the {} on {}, from token number {} "
            "({})".format(count, which, host, nxt, source))
        while minted < count:
            n = min(batch, count - minted)
            began = time.time()
            ok, message, _ = rc.signed_action(
                host, EP_MINT, {"did": did, "token_count": n,
                                "start_index": nxt}, timeout=7200)
            if not ok and _duplicate(message):
                # Something had already minted past the mark - re-read it and
                # try this batch once more from beyond whatever is there now.
                hw2, source2 = high_water(host, did, which)
                if hw2 >= nxt:
                    say("      the mark was behind: numbers up to {} already exist "
                        "({}), continuing from {}".format(hw2, source2, hw2 + 1))
                    nxt = hw2 + 1
                    ok, message, _ = rc.signed_action(
                        host, EP_MINT, {"did": did, "token_count": n,
                                        "start_index": nxt}, timeout=7200)
            if not ok:
                _record(which, nxt - 1, minted)
                return minted, ("mint of {} from number {} was refused: {}"
                                .format(n, nxt, str(message)[:200]))
            secs = time.time() - began
            minted += n
            nxt += n
            _record(which, nxt - 1, n)
            say("      +{} RBT in {:.0f}s, {} of {}".format(n, secs, minted, count))
            MINTS.append({"which": which, "host": host, "rbt": n,
                          "up_to_number": nxt - 1, "secs": round(secs),
                          "at": time.strftime("%H:%M:%S")})
    return minted, "minted {} RBT".format(minted)


def _duplicate(message):
    text = str(message or "").lower()
    return ("duplicate" in text or "already exists" in text
            or "tokens_pkey" in text or "genesis" in text and "reject" in text)


def _record(which, up_to, added):
    """Write the high-water mark and the running total to the ledger, after
    every batch - so an interrupted top-up never loses its place and the next
    run continues from the right number."""
    data = ledger()
    entry = data.setdefault(which, {})
    # The 200,000 each DID minted at the rebuild, before this ledger existed.
    if "baseline" not in entry:
        entry["baseline"] = 200000
    entry["high_water"] = max(int(entry.get("high_water") or 0), int(up_to))
    entry["minted_total"] = float(entry.get("minted_total")
                                  or entry["baseline"]) + float(added or 0)
    entry["last_mint"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data[which] = entry
    try:
        _write_ledger(data)
    except (IOError, OSError) as exc:
        print("      WARNING: the mint ledger could not be written: {}".format(exc))


def ensure(need_rbt=0, say=print, for_what=""):
    """Top both faucet DIDs up if they are short. Returns a list of what was
    done, empty when nothing was needed.

    `need_rbt` is the draw about to be made, so a single large request is
    covered even when the floor is not yet crossed. Called from
    rubix_client.fund_did, so every runner inherits it."""
    if not ENABLED:
        return []
    done = []
    for which, host, did, floor, target in _pair():
        if not did:
            continue
        free = _free(host, did)
        want = max(floor, need_rbt if which == "faucet" else 0)
        if free >= want:
            continue
        short = target - free
        if need_rbt and which == "faucet":
            # Cover the draw itself with room to spare, so a run of draws does
            # not mint once per draw.
            short = max(short, need_rbt * 2 - free)
        short = int(max(0, round(short)))
        if short <= 0:
            continue
        # "NOTE:" so the runner's own log scan puts this in the report's
        # "During the run" row - a mint changes the fleet's total RBT, and a
        # report must never show that happening silently.
        say("NOTE: the {} holds {:.0f} free RBT, below {}{} - minting {} more"
            .format(which, free, want,
                    " needed for {}".format(for_what) if for_what else "", short))
        minted, note = mint(which, host, did, short, say=say)
        done.append({"which": which, "was": round(free, 3), "minted": minted,
                     "note": note})
        if minted < short:
            say("   WARNING: the {} could not be topped up in full: {}".format(
                which, note))
        # A mint is local to the node; nothing needs re-arming. The quorum's
        # setup is untouched, so a draw can follow immediately.
    return done


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--check", action="store_true",
                   help="read what both faucet DIDs hold and have minted; change nothing")
    p.add_argument("--top-up", action="store_true",
                   help="mint each faucet DID up to its target if it is below its floor")
    p.add_argument("--need", type=float, default=0, metavar="RBT",
                   help="also make sure the faucet can pay this much in one run")
    p.add_argument("--hosts", default="", metavar="FILE")
    args = p.parse_args()

    import fleet as fleet_inventory
    # load_hosts takes its default from its own signature, so the path is left
    # out rather than passed as None.
    rc.use_fleet_roles(fleet_inventory.load_hosts(args.hosts) if args.hosts
                       else fleet_inventory.load_hosts())
    ok, note = rc.faucet_ready(arm=True)
    print("faucet: {}".format(note))

    print("\nWhat the faucet pair holds:")
    status(say=print)
    print("\nMinted on this fleet so far: {:.0f} RBT (the audits' fleet total)"
          .format(minted_total() or 400000.0))

    if args.top_up:
        print("\nTopping up:")
        done = ensure(args.need, say=print)
        if not done:
            print("   nothing was needed - both are above their floors")
        print("\nAfter:")
        status(say=print)
    elif not args.check:
        print("\nNothing was changed. Add --top-up to mint, --check to read only.")


if __name__ == "__main__":
    main()

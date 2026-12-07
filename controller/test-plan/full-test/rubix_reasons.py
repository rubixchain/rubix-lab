#!/usr/bin/env python3
"""
rubix_reasons.py - where in Rubix a refusal came from, in plain words.

A transfer on the sender's node runs in this order (core/transaction.go
initiateTransaction, read on vaishnav/custom-testnet-Nov-30 @ c7a9bd05):

  1. the sender sets up its DID and reads its quorum list           (sender)
  2. it picks and locks the tokens to send, splitting one if needed  (sender)
     (core/transaction_builder.go BuildTransactionInfoFromRequest,
      core/wallet/token_lock.go selectTokensForAmount, core/parts/parts.go)
  3. it opens a connection to its first quorum                       (sender -> quorum)
  4. it asks the quorum to pledge the value                          (quorum)
     (core/quorum_initiator.go requestPledgeTokenHandler)
  5. it sends the transaction for consensus; the quorum validates it (quorum)
     (initiateConsensusHandler -> core/consensus/checks.go ValidateTransaction)
  6. it checks the quorum's signature and saves the transaction      (sender)
  7. it reports success, THEN pushes the tokens to the receiver      (sender -> receiver)

A quorum's refusal reaches the lab inside the sender's answer, wrapped as
'peer request failed: status=400 body={... "message": "<the quorum's reason>"}'
(case_helpers.node_reason unwraps it). The handler names in the message say
which side wrote it: requestPledgeTokenHandler and initiateConsensusHandler run
on the QUORUM's node, InitiateTransaction / BuildTransactionInfoFromRequest /
selectTokensForAmount / CollectRBTTokens on the SENDER's.

classify(reason) -> {"side", "stage", "explain", "code", "token", "facts"}.
"""

import re

SENDER, QUORUM, LINK, LAB, UNKNOWN = "sender", "quorum", "sender -> quorum", "lab -> sender", "not stated"

# (pattern, side, stage, plain explanation, code reference). First match wins,
# so the specific checks come before the handler that wraps them.
RULES = [
    # --- 5. the quorum validates the transaction --------------------------------
    (r"TokenChainIntigrityCheck.*chain mismatch after sync", QUORUM, "5 - quorum validates the transaction",
     "the quorum's own copy of the token's history ends at a different transaction than the one the "
     "sender built on; it synced from the sender and still disagreed, so it refused",
     "core/consensus/checks.go TokenChainIntigrityCheck"),
    (r"TokenChainIntigrityCheck", QUORUM, "5 - quorum validates the transaction",
     "the quorum could not match the token's history with the sender's",
     "core/consensus/checks.go TokenChainIntigrityCheck"),
    (r"failed to get quorum DID for token", QUORUM, "5 - quorum validates the transaction",
     "the token's last entry is an unpledge (the payer was once a quorum for it); the quorum looked the "
     "pledge up in the current transaction's quorums instead of the pledge transaction's",
     "core/consensus/checks.go:312"),
    (r"marked unpledged but not found", QUORUM, "5 - quorum validates the transaction",
     "the token's unpledge entry points at a pledge transaction that did not pledge it",
     "core/consensus/checks.go:298"),
    (r"invalid epoch", QUORUM, "5 - quorum validates the transaction",
     "the transaction's time (the sender's clock) is after the quorum's clock - zero tolerance",
     "core/consensus/checks.go:63"),
    (r"ValidateMinterAllowlist|minter allowlist|not an allowed minter", QUORUM,
     "5 - quorum validates the transaction",
     "the token's genesis was not minted by an allowed minter (or its genesis could not be fetched)",
     "core/minterallowlist, core/consensus/checks.go"),
    (r"previous transaction id mismatch|prev(ious)? ?tx.*mismatch", QUORUM, "5 - quorum validates the transaction",
     "the NFT/contract execute was built on an older block than the quorum's copy",
     "core/consensus/checks.go"),
    (r"double spend|already consumed", QUORUM, "5 - quorum validates the transaction",
     "the quorum judged a token (or its split parent) already spent",
     "core/consensus/checks.go ValidateSplitParentsAgainstFullnode"),
    (r"genesis transaction is not allowed|once again genesis", QUORUM, "5 - quorum validates the transaction",
     "the operation would create a second genesis for a token that exists",
     "core/consensus/checks.go"),
    (r"initiateConsensusHandler: transaction info validation failed", QUORUM,
     "5 - quorum validates the transaction",
     "the quorum's validation of the transaction failed", "core/quorum_initiator.go:332"),
    (r"initiateConsensusHandler: Quorum is not setup", QUORUM, "5 - quorum validates the transaction",
     "the quorum's DID is not set up to sign (its setup lives in memory and is lost when its node restarts)",
     "core/quorum_initiator.go:184"),
    (r"PledgeV2 failed", QUORUM, "5 - quorum saves its pledge",
     "the quorum could not save its pledge in its database", "core/quorum_initiator.go:488, core/pledge_v2.go"),
    (r"pledge token collides|lock_reference_id|pledge token (count|ID set) mismatch|no quorum tokens found",
     QUORUM, "5 - quorum checks its pledge", "the quorum's pledged tokens did not match what it had locked",
     "core/quorum_initiator.go:250-470"),
    (r"Consensus failed", QUORUM, "5 - quorum consensus", "the quorum's consensus step failed",
     "core/quorum_initiator.go:345"),
    (r"initiateConsensusHandler", QUORUM, "5 - quorum consensus", "the quorum refused the consensus request",
     "core/quorum_initiator.go initiateConsensusHandler"),
    # --- 4. the quorum pledges --------------------------------------------------
    (r"requestPledgeTokenHandler ?: ?Quorum is not setup", QUORUM, "4 - quorum pledges",
     "the quorum's DID is not set up to sign (its setup lives in memory and is lost when its node restarts)",
     "core/quorum_initiator.go:92"),
    (r"insufficient quorum liquidity", QUORUM, "4 - quorum pledges",
     "the quorum does not hold enough Free RBT to pledge the transaction's value",
     "core/quorum_initiator.go:136, core/transaction.go:254"),
    (r"initiator DID cannot (pledge|act as its own quorum)", SENDER, "1 - request rules",
     "the sender named itself as its quorum", "core/transaction.go:73, core/quorum_initiator.go:100"),
    (r"ReqPledgeToken|requestPledgeTokenHandler", QUORUM, "4 - quorum pledges",
     "the quorum could not lock tokens for the pledge", "core/consensus/consensus.go:31, "
                                                         "core/quorum_initiator.go:146"),
    # --- 2. the sender picks and locks its tokens ----------------------------------
    (r"selectTokensForAmount: insufficient balance|CollectRBTTokens: insufficient balance", SENDER,
     "2 - sender picks its tokens",
     "the sender's Free tokens do not add up to the amount (compared as floating-point sums)",
     "core/wallet/token_lock.go:53, core/parts/parts.go:76"),
    (r"high contention", SENDER, "2 - sender picks its tokens",
     "another transaction locked the same tokens three times in a row", "core/transaction.go:185"),
    (r"BuildTransactionInfoFromRequest|LockTokensForSplit|failed to lock", SENDER, "2 - sender picks its tokens",
     "the sender could not pick or lock the tokens for this transaction", "core/transaction_builder.go"),
    (r"quorum DID cannot be the receiver", SENDER, "1 - request rules",
     "the receiver is the sender's signing quorum", "core/transaction.go:81"),
    (r"Failed to get quorum address|No quorums available", SENDER, "1 - sender reads its quorum list",
     "the sender's node has no quorum in its list", "core/transaction.go:60-65"),
    (r"Failed to setup DID", SENDER, "1 - sender sets up its DID", "the sender's DID could not be loaded",
     "core/transaction.go:50"),
    # --- 3. the connection to the quorum -------------------------------------------
    (r"getPeer failed|did not exist with the peer|failed to open peer|failed to connect", LINK,
     "3 - sender reaches the quorum",
     "a peer could not be reached over IPFS (a failed connection reads as 'did not exist with the peer')",
     "core/peer.go:200, core/ipfsport/peer.go:205-257"),
    # --- 6. after consensus ---------------------------------------------------------
    (r"Failed to verify quorum signature|Failed to setup quorum DID", SENDER, "6 - sender checks the signature",
     "the sender could not verify the quorum's signature", "core/transaction.go:416-428"),
    (r"Failed to persist transaction", SENDER, "6 - sender saves the transaction",
     "the sender could not save the transaction AFTER the quorum had signed it and saved its pledge; the "
     "sender's tokens go back to Free and nothing tells the quorum",
     "core/transaction.go:439-451, core/pledge_v2.go:241-281"),
    # --- the lab's call to the sender's API ---------------------------------------
    (r"^request failed:|signature step failed|timed out|Remote end closed|RemoteDisconnected|"
     r"Connection refused|connection reset", LAB, "0 - the lab calls the sender's API",
     "the sender's node did not answer the lab's API call (no reason from Rubix)", "-"),
]

_DB = (r"deadlock detected|SQLSTATE|duplicate key|violates ")


def classify(reason):
    """Where a refusal came from: side, stage, plain words, code, and the facts
    named in it (token, the quorum's latest, the expected previous)."""
    text = reason or ""
    out = {"side": UNKNOWN, "stage": "not stated in the message", "explain": "", "code": "",
           "token": "", "facts": {}}
    for pat, side, stage, explain, code in RULES:
        if re.search(pat, text, re.I):
            out.update(side=side, stage=stage, explain=explain, code=code)
            break
    if re.search(_DB, text, re.I):
        out["explain"] = (out["explain"] + "; " if out["explain"] else "") + \
            "a raw database error came back (" + re.search(_DB, text, re.I).group(0) + ")"
    m = re.search(r"token[s]? \"?([0-9]+_[0-9]+(?:_[0-9]+)*|Qm[1-9A-HJ-NP-Za-km-z]{20,})\"?", text)
    if m:
        out["token"] = m.group(1)
    m = re.search(r"local latest ([0-9a-f]{8,}) != expected ([0-9a-f]{8,})", text)
    if m:
        out["facts"] = {"quorum_latest": m.group(1), "sender_previous": m.group(2)}
    m = re.search(r"sync from (bafy[a-z0-9]+)", text)
    if m:
        out["facts"]["synced_from"] = m.group(1)
    m = re.search(r"current balance ([0-9.]+), transfer amount ([0-9.]+)", text)
    if m:
        out["facts"] = {"balance_summed": m.group(1), "amount": m.group(2)}
    return out


def sentence(reason, names=None):
    """One plain sentence: who refused, at which stage, why, with the facts.
    `names` maps a DID to the case's name for it (O, Q, ...)."""
    c = classify(reason)
    names = names or {}

    def nm(did):
        return names.get(did) or (did[:12] + "..." if did else "")
    who = {SENDER: "the sender's node", QUORUM: "the quorum", LINK: "the connection to a peer",
           LAB: "the lab's call to the sender", UNKNOWN: "Rubix"}[c["side"]]
    bits = ["refused by {} (step {} of a transfer)".format(who, c["stage"])
            if c["side"] != UNKNOWN else "refused (the message does not say where)"]
    if c["explain"]:
        bits.append(c["explain"])
    f = c["facts"]
    if "quorum_latest" in f:
        bits.append("token {}: the quorum's copy ends at {}, the sender built on {}{}".format(
            c["token"] or "?", f["quorum_latest"][:8], f["sender_previous"][:8],
            " (it synced from {})".format(nm(f["synced_from"])) if f.get("synced_from") else ""))
    elif c["token"]:
        bits.append("token named: " + c["token"])
    if "balance_summed" in f:
        bits.append("summed balance {} vs amount {}".format(f["balance_summed"], f["amount"]))
    if c["code"] and c["code"] != "-":
        bits.append("code: " + c["code"])
    return " - ".join(bits)

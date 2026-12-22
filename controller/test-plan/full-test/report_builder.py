#!/usr/bin/env python3
"""
report_builder.py - the run report (PDF + JSON).

The PDF explains every case in full, so a reader can walk through a test from
it alone (user, 2026-12-02: "from the pdf itself I should be able to explain
everything in a test"). In order:

  1. SUMMARY      - build, fleet, counts, one line per case.
  2. HOW TO READ  - what each outcome, token status, "whole"/"part", "sender"/
                    "quorum" and the stages of a transfer mean.
  3. ONE SECTION PER CASE - what it checks and when it passes; who took part
     (name, node, DID); then EVERY step: what the lab does, what Rubix must do,
     the outcome and why, where it stopped and why, every Rubix call (from ->
     to, what, accepted or refused, the tokens it used - whole or part, each
     one's previous transaction - what the quorum pledged, whether the receiver
     was credited; for a refusal: which side refused - sender or quorum - at
     which stage, why, and the code), the step's own checks and notes; then
     the case's database check (each wallet before -> after, row by row) and
     what the fullnodes made of it.
  4. RUN DETAILS  - the run's conditions.

It reads the step records (master/steps.py: does, notes, calls with their DB
detail) and the case's DB evidence (case_evidence.py). The PDF shortens DIDs,
transaction and NFT IDs; the full values are in the evidence JSON.

Rebuild a report's PDF from its JSON files (an older report shows less: its
steps did not record their calls yet):

    python3 report_builder.py --rebuild ../../../reports/json/catalogue_prs_<time>.json \\
        --evidence ../../../reports/json/prs_db-evidence_<time>.json --cases prs
"""

import argparse
import datetime
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import rubix_reasons

# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

OUTCOME_WORDS = {
    "PASS": "Rubix did everything this step requires, and every check after it held.",
    "LIMIT": "Rubix refused part of it - each refusal with a stated reason, in time - and nothing was left "
             "broken afterwards. This passes: it records where Rubix's limit is.",
    "WRONG": "Rubix gave a wrong result.",
    "DAMAGE": "Rubix failed or refused ungently (no usable reason, too late, or something left broken).",
    "HARDWARE": "A machine it ran on was at a ceiling (CPU, memory, swap or disk), so the result may be the "
                "machine's limit, not Rubix's - inconclusive.",
    "NOT RUN": "The lab could not set this step up. Rubix was not tested here.",
}
STATUS_WORDS = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "NOT RUN"}
COLOUR = {"PASS": "#1a7f37", "LIMIT": "#1f5fa8", "FAIL": "#b42318", "WRONG": "#b42318",
          "DAMAGE": "#b42318", "SKIP": "#9a6700", "NOT RUN": "#9a6700", "HARDWARE": "#9a6700"}
CHECK_NAMES = {"db": "Database readable", "persisted": "Recorded on both sides",
               "conserved": "Value conserved", "no_locks": "Nothing left Locked",
               "rows_valid": "Token rows consistent", "fullnode": "Fullnodes"}

HOW_TO_READ = [
    ("A case", "is a list of steps. It FAILS when a step is WRONG or DAMAGE, is NOT RUN when a required step "
               "could not be set up (a lab problem, never a Rubix result), and PASSES otherwise."),
    ("A step's outcome", "PASS - Rubix did what the step requires. LIMIT - Rubix refused part of it gently "
                         "(a stated reason, in time, nothing left broken); counts as a pass and records the "
                         "limit. WRONG - a wrong result: a valid operation refused, value lost or created, an "
                         "accepted transfer never credited, a step check that failed. DAMAGE - refused or failed "
                         "ungently: no usable reason, too late, tokens left Locked, a counter left wrong, a node "
                         "that restarted or went deaf. HARDWARE - a machine at a ceiling; inconclusive. NOT RUN - "
                         "the lab could not set it up."),
    ("A call", "is one request the lab sent to a node's API (/rubix/v1/tx): a payment, an NFT or contract "
               "deploy/execute, an FT transfer or mint. Each is listed with its result."),
    ("A transfer in Rubix", "runs on the sender's node in this order: 1 the sender loads its DID and quorum "
                            "list; 2 it picks and locks the tokens to send (largest first, splitting a whole "
                            "token into parts when the amount needs it); 3 it connects to its first quorum; "
                            "4 the quorum pledges tokens worth the value; 5 the quorum validates the transaction "
                            "(the tokens' histories, the time, ownership) and signs; 6 the sender checks the "
                            "signature and saves; 7 it reports success and only then sends the tokens to the "
                            "receiver. A refusal names the side (sender or quorum) and the stage."),
    ("Tokens", "1 RBT is one whole token (e.g. 60001_191370). A payment below 1 RBT, or with a fraction, splits a "
               "whole token into parts (values 0.5, 0.1, 0.05, 0.01, 0.005, 0.001; IDs like 60001_191372_2, "
               "'part of 60001_191372'); the parent becomes Burnt. '1.5 RBT = 2 tokens: 1 whole + 1 part' means "
               "the payment moved one whole token and a 0.5 part. 'previous tx' is the token's last transaction "
               "before this one."),
    ("Token row status", "Free - can be spent. Locked - held by a transaction in progress. Transferred - sent "
                         "away (the sender keeps the row). Pledged - a quorum's token backing a transaction, until "
                         "the receiver spends onward. Burnt - a parent split into parts. Committed - RBT backing a "
                         "contract. BurntForFT - RBT turned into FTs. Deployed / Executed - an NFT or contract "
                         "row."),
    ("Database", "transactions = one row per transaction a node took part in, with its info (tokens, quorum, "
                 "pledge); transaction_units = which DID on the node it counts for (the receiver's row = "
                 "credited); tokens = one row per token the node knows, with its owner DID and status; "
                 "tokenchain = each token's history, one entry per transaction, numbered from 0 (its mint), "
                 "so 'entry 204' is a token's 205th entry; token_denom = the per-DID "
                 "count of Free tokens of each value."),
    ("Names", "DIDs are named by their role in the case (Q, A (payer), H3 (holder)); others by their first 16 "
              "characters. .107:20300 = machine 192.168.1.107, the node whose API is port 20300 (slot 3). "
              "Transaction IDs show their first 10 characters, NFT/contract IDs their first 14. The full values "
              "are in the DB evidence JSON."),
]

# ---------------------------------------------------------------------------
# Shortening
# ---------------------------------------------------------------------------

_DID = re.compile(r"\bbafy[a-z0-9]{40,}\b")
_HEX = re.compile(r"\b[0-9a-f]{64}\b")
_QM = re.compile(r"\bQm[1-9A-HJ-NP-Za-km-z]{40,}\b")
_IP = re.compile(r"\b192\.168\.1\.(\d+)")


def tidy(text, names=None):
    names = names or {}
    t = str(text or "")
    t = _DID.sub(lambda m: names.get(m.group(0)) or m.group(0)[:16], t)
    t = _HEX.sub(lambda m: m.group(0)[:10], t)
    t = _QM.sub(lambda m: m.group(0)[:14] + "...", t)
    return _IP.sub(lambda m: "." + m.group(1), t)


def _esc(text):
    """reportlab Paragraph reads <, > and & as markup."""
    return (str(text or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _t(text, names=None, limit=None):
    s = tidy(text, names)
    if limit and len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0] + " ..."
    return _esc(s)


def _node(host):
    return tidy(host or "")


def _sid(asset_id):
    a = str(asset_id or "")
    return a[:14] + "..." if len(a) > 17 else a


def _fmt_duration(seconds):
    seconds = int(seconds or 0)
    return "{}s".format(seconds) if seconds < 60 else "{}m {}s".format(seconds // 60, seconds % 60)


def _short_name(role):
    r = str(role or "")
    return r.split(" (")[0] if " (" in r else r


def case_names(ev, base=None):
    """{DID: the name the report uses} for one case: its participants by role,
    the faucet pair, else nothing (tidy falls back to 16 characters)."""
    names = dict(base or {})
    used = {}
    for p in (ev or {}).get("participants") or []:
        did = p.get("did")
        if not did or did in names:
            continue
        name = _short_name(p.get("role")) or did[:16]
        if name == "node's own DID":
            name = "own DID of " + _node(p.get("host"))
        if name in used and used[name] != did:
            k = 2
            while "{} {}".format(name, k) in used:
                k += 1
            name = "{} {}".format(name, k)
        used[name] = did
        names[did] = name
    return names


def _cond(meta, key):
    for k, v in meta.get("conditions", []):
        if k == key:
            return v
    return ""


# ---------------------------------------------------------------------------
# Steps and calls, as words
# ---------------------------------------------------------------------------

def _what(c):
    memo = (c.get("memo") or "").lower()
    bits = []
    if c.get("kind") == "ft_mint":
        bits.append("FT mint")
    if c.get("rbt"):
        bits.append("{:g} RBT".format(c["rbt"]))
    for kind, aid in c.get("assets") or []:
        if kind == "ft":
            bits.append("FT " + str(aid))
            continue
        label = "NFT" if kind == "nft" else "contract"
        verb = ("transfer" if kind == "nft" and c.get("ownership") else
                "deploy" if "deploy" in memo else "execute")
        bits.append("{} {} {}".format(label, _sid(aid), verb))
    return " + ".join(bits) or "-"


def _memo(c):
    """The call's memo without the case ID in front (the section names the case)."""
    return re.sub(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+[:\s]+", "", c.get("memo") or "")


def _parties(c, names):
    nm = lambda d: names.get(d) or (d[:16] if d else "")
    frm, to = c.get("from") or "", c.get("to") or ""
    if not to:
        return "{} (no receiver)".format(nm(frm))
    if to == frm:
        return "{} (itself)".format(nm(frm))
    return "{} -> {}".format(nm(frm), nm(to))


def tokens_lines(c, names):
    """What an accepted call moved and pledged, from the sender's own record."""
    d = c.get("db")
    if not c.get("txid"):
        return ["Rubix gave no transaction ID"]
    if not d:
        return ["the sender's record of the transaction was not read"]
    if d.get("error"):
        return ["the sender's record could not be read: " + d["error"]]
    nm = lambda did: names.get(did) or (did[:16] if did else "?")
    out = []
    rbt = d.get("rbt") or []
    if rbt:
        whole = [t for t in rbt if t.get("kind") == "whole token"]
        parts = [t for t in rbt if t.get("kind") != "whole token"]
        kinds = ", ".join(x for x in ("{} whole".format(len(whole)) if whole else "",
                                      "{} part{}".format(len(parts), "s" if len(parts) > 1 else "")
                                      if parts else "") if x)
        out.append("{:g} RBT = {} token{}: {}".format(sum(t["value"] for t in rbt), len(rbt),
                                                       "s" if len(rbt) > 1 else "", kinds))
        for t in rbt[:8]:
            out.append("  {} - {:g} RBT, {}, previous tx {}".format(
                t["id"], t["value"], t.get("kind") or "?", (t.get("previous_tx") or "")[:10] or "none"))
        if len(rbt) > 8:
            out.append("  ... and {} more token(s)".format(len(rbt) - 8))
    for key, label in (("nft", "NFT"), ("smart_contract", "contract")):
        for t in (d.get(key) or [])[:3]:
            out.append("{} {} - built on previous tx {}".format(
                label, _sid(t["id"]), (t.get("previous_tx") or "")[:10] or "none (its genesis)"))
    if d.get("ft"):
        out.append("{} FT token(s)".format(len(d["ft"])))
    if d.get("committed"):
        out.append("committed to the contract: {} token(s), {:g} RBT".format(
            len(d["committed"]), sum(t["value"] for t in d["committed"])))
    for q in d.get("quorums") or []:
        pl = q.get("pledged") or []
        out.append("quorum {} pledged {:g} RBT in {} token{}{}".format(
            nm(q.get("did")), sum(t["value"] for t in pl), len(pl), "s" if len(pl) != 1 else "",
            ": " + ", ".join(t["id"] for t in pl[:4]) + (" ..." if len(pl) > 4 else "") if pl else ""))
    return out or ["the record names no token"]


def calls_summary(calls, faucet=()):
    if not calls:
        return "no Rubix transaction call in this step"
    acc = [c for c in calls if c.get("accepted")]
    ref = [c for c in calls if not c.get("accepted")]
    cr = [c for c in acc if c.get("credited") is True]
    nc = [c for c in acc if c.get("credited") is False]
    sides = {}
    for c in ref:
        s = (c.get("where") or {}).get("side") or rubix_reasons.UNKNOWN
        sides[s] = sides.get(s, 0) + 1
    fund = [c for c in calls if c.get("from") in faucet]
    bits = ["{} call{}: {} accepted".format(len(calls), "s" if len(calls) != 1 else "", len(acc))]
    if cr or nc:
        bits[-1] += " ({} credited to the receiver{})".format(
            len(cr), ", {} NOT credited".format(len(nc)) if nc else "")
    if ref:
        bits.append("{} refused ({})".format(len(ref), ", ".join(
            "{} by the {}".format(n, s) if s in ("sender", "quorum") else "{} {}".format(n, s)
            for s, n in sorted(sides.items(), key=lambda x: -x[1]))))
    if fund:
        bits.append("{} of them faucet top-up(s) - lab set-up".format(len(fund)))
    return "; ".join(bits)


def stopped(st, names):
    """Where the step stopped, and why, in one sentence."""
    calls = st.get("calls") or []
    if "calls" not in st and st.get("outcome") != "NOT RUN":
        return "Not recorded call by call (this report predates it): " + tidy(
            (st.get("summary") or "").split("; ")[0], names)
    if st.get("outcome") == "NOT RUN":
        return "It did not run to its end: {}. {}".format(
            tidy(st.get("summary") or "", names),
            "Calls made before that are listed below." if calls else "No Rubix call was made.")
    ref = [c for c in calls if not c.get("accepted")]
    if not ref:
        if not calls:
            return "Ran to its end (no Rubix call - reads and checks only)."
        return "Ran to its end: {} call{}, all accepted.".format(len(calls), "s" if len(calls) != 1 else "")
    f = ref[0]
    after = [c for c in calls if c["n"] > f["n"]]
    return ("First refusal at call {} of {} ({}, {}): {}. {}".format(
        f["n"], len(calls), _parties(f, names), _what(f),
        tidy(rubix_reasons.sentence(f.get("reason"), names), names),
        "{} call{} after it ({} accepted, {} refused).".format(
            len(after), "s" if len(after) != 1 else "", len([c for c in after if c.get("accepted")]),
            len([c for c in after if not c.get("accepted")])) if after else "It was the step's last call."))


def step_overview(st, names=None):
    """The step in a few fields - for the catalogue JSON."""
    calls = st.get("calls") or []
    return {"id": st.get("id"), "title": st.get("title"), "does": st.get("does", ""),
            "expect": st.get("expect"), "outcome": st.get("outcome"),
            "outcome_means": OUTCOME_WORDS.get(st.get("outcome") or "", ""),
            "wrong": st.get("wrong") or [], "damage": st.get("damage") or [],
            "stopped": stopped(st, names or {}), "calls": calls_summary(calls),
            "checks": st.get("checks") or [], "notes": st.get("notes") or [],
            "seconds": st.get("seconds")}


def decided_by(status, steps, names, titles=True):
    """titles=False leaves the step titles out (the summary table on page 1,
    where every finding must fit)."""
    bad = [s for s in steps if s.get("outcome") in ("WRONG", "DAMAGE")]
    if status == "FAIL" and bad:
        out = []
        for s in bad:
            head = "{} ({}) {}".format(s.get("id"), s.get("title"), s.get("outcome")) if titles \
                else "{} {}".format(s.get("id"), s.get("outcome"))
            # A case may say in one sentence what the step found (data "finding",
            # chain/chain_cases.py) - plainer than the first of its checks.
            finding = (s.get("data") or {}).get("finding")
            if finding:
                out.append("{}: {}".format(head, tidy(finding, names)))
                continue
            why = ((s.get("wrong") or []) + (s.get("damage") or []) + [s.get("summary") or ""])[0]
            ref = [c for c in s.get("calls") or [] if not c.get("accepted")]
            if ref and "refused" in why:
                f = ref[0]
                why = "{} call(s) refused; the first: {}, {} - {}".format(
                    len(ref), _parties(f, names), _what(f), rubix_reasons.sentence(f.get("reason"), names))
            out.append("{}: {}".format(head, tidy(why, names)))
        return "; ".join(out)
    nr = [s for s in steps if s.get("outcome") in ("NOT RUN", "HARDWARE")]
    if status == "SKIP" and nr:
        return "; ".join("{} ({}) {}: {}".format(s.get("id"), s.get("title"), s.get("outcome"),
                                                  tidy(s.get("summary") or "", names)) for s in nr[:2])
    if status == "PASS" and steps:
        lim = [s.get("id") for s in steps if s.get("outcome") == "LIMIT"]
        return "all {} steps passed{}".format(len(steps), "; at Rubix's limit: " + ", ".join(lim) if lim else "")
    return ""


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

def build_json(path, meta, rows, evidence=None):
    """The rows, plus each case's steps in a few fields when the evidence is
    given. The calls with their database detail stay in the DB evidence file."""
    out_rows = []
    for r in rows:
        r = dict(r)
        ev = (evidence or {}).get(r["test_id"])
        if ev and ev.get("steps"):
            names = case_names(ev, _base_names(meta))
            r["steps"] = [step_overview(s, names) for s in ev["steps"]]
            r["decided_by"] = decided_by(r["status"], ev["steps"], names)
        out_rows.append(r)
    payload = {
        "run": meta,
        "summary": {
            "total": len(rows),
            "passed": sum(1 for r in rows if r["status"] == "PASS"),
            "failed": sum(1 for r in rows if r["status"] == "FAIL"),
            "skipped": sum(1 for r in rows if r["status"] == "SKIP"),
            "failed_ids": [r["test_id"] for r in rows if r["status"] == "FAIL"],
            "skipped_ids": [r["test_id"] for r in rows if r["status"] == "SKIP"],
        },
        "results": out_rows,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, default=str)


def _base_names(meta):
    f = meta.get("faucet") or {}
    out = {}
    if f.get("did"):
        out[f["did"]] = "faucet"
    if f.get("quorum_did"):
        out[f["quorum_did"]] = "faucet quorum"
    return out


def module_info(mod):
    """{test_id: {"purpose", "steps"}} from a case module."""
    purpose = getattr(mod, "PURPOSE", {}) or {}
    steps = getattr(mod, "STEPS", {}) or {}
    return dict((t, {"purpose": purpose.get(t, ""), "steps": steps.get(t, [])})
                for t in set(purpose) | set(steps))


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def build_pdf(path, title, meta, rows, timing_ids=(), evidence=None, info=None):
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer,
                                        PageBreak, KeepTogether)
    except ImportError:
        return False

    ss = getSampleStyleSheet()
    S = {
        "title": ParagraphStyle("t", parent=ss["Title"], fontSize=16, leading=19, spaceAfter=4),
        "h1": ParagraphStyle("h1", parent=ss["Heading1"], fontSize=13.5, leading=16, spaceBefore=0,
                             spaceAfter=4),
        "h2": ParagraphStyle("h2", parent=ss["Heading2"], fontSize=10.5, leading=13, spaceBefore=9,
                             spaceAfter=3),
        "h3": ParagraphStyle("h3", parent=ss["Heading3"], fontSize=8.8, leading=11, spaceBefore=5,
                             spaceAfter=2),
        "body": ParagraphStyle("b", parent=ss["BodyText"], fontSize=8.4, leading=10.4, spaceAfter=2),
        "small": ParagraphStyle("s", parent=ss["BodyText"], fontSize=7.4, leading=9, spaceAfter=1),
        "cell": ParagraphStyle("c", parent=ss["BodyText"], fontSize=7.1, leading=8.6, spaceAfter=0),
        "bullet": ParagraphStyle("bl", parent=ss["BodyText"], fontSize=7.8, leading=9.6, leftIndent=9,
                                 bulletIndent=1, spaceAfter=1),
    }
    S["hdr"] = ParagraphStyle("h", parent=S["cell"], textColor=colors.white, fontName="Helvetica-Bold")
    S["key"] = ParagraphStyle("k", parent=S["cell"], fontName="Helvetica-Bold")
    margin = 34
    page_w = A4[0] - 2 * margin
    evidence = evidence or {}
    info = info or {}
    base = _base_names(meta)
    run_title = title

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawString(margin, 18, "{} - {}".format(run_title, meta.get("started_at", "")))
        canvas.drawRightString(A4[0] - margin, 18, "page {}".format(doc.page))
        canvas.restoreState()

    def P(text, style="body"):
        return Paragraph(text, S[style])

    def coloured(word, key=None):
        return '<font color="{}"><b>{}</b></font>'.format(COLOUR.get(key or word, "#000000"), _esc(word))

    def table(data, widths, header=True, zebra=False, head="#3a3a3a", key_col=False):
        t = Table(data, colWidths=[page_w * w for w in widths], repeatRows=1 if header else 0)
        style = [("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#a0a0a0")),
                 ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                 ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(head)))
        if zebra:
            style.append(("ROWBACKGROUNDS", (0, 1 if header else 0), (-1, -1),
                          [colors.white, colors.HexColor("#f4f6f8")]))
        if key_col:
            style.append(("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef0f2")))
        t.setStyle(TableStyle(style))
        return t

    def kv(pairs, widths=(0.2, 0.8)):
        return table([[P(_esc(k), "key"), P(v, "cell")] for k, v in pairs if v not in (None, "")],
                     widths, header=False, key_col=True)

    def hdr(*cols):
        return [P(_esc(c), "hdr") for c in cols]

    el = []
    passed = sum(1 for r in rows if r["status"] == "PASS")
    failed = sum(1 for r in rows if r["status"] == "FAIL")
    skipped = sum(1 for r in rows if r["status"] == "SKIP")

    # ---- 1. Summary -------------------------------------------------------
    el.append(P(_esc(title), "title"))
    el.append(kv([("Started", _esc(_cond(meta, "Run started") or meta.get("started_at", ""))),
                  ("Duration", _esc(_fmt_duration(meta.get("duration_seconds", 0)))),
                  ("Build on the nodes", _esc(_cond(meta, "Version"))),
                  ("Fleet", _esc(tidy(_cond(meta, "Pool")))),
                  ("Cases", _esc(_cond(meta, "Cases run")) + (" - " + _esc(_cond(meta, "Subset filter"))
                                                               if _cond(meta, "Subset filter") else ""))]))
    el.append(Spacer(1, 6))
    el.append(P("{} passed &nbsp; {} failed &nbsp; {} not run &nbsp; (of {})".format(
        coloured(str(passed), "PASS"), coloured(str(failed), "FAIL"), coloured(str(skipped), "SKIP"),
        len(rows)), "h2"))
    data = [hdr("Case", "Result", "What it checks", "What happened")]
    for r in rows:
        ev = evidence.get(r["test_id"]) or {}
        names = case_names(ev, base)
        # A pass says it in the case's own words; a failure or a NOT RUN by the
        # step that decided it.
        said = (decided_by(r["status"], ev.get("steps") or [], names, titles=False)
                if r["status"] != "PASS" else "") or r.get("actual")
        data.append([P("<b>{}</b>".format(_esc(r["test_id"])), "cell"),
                     P(coloured(STATUS_WORDS.get(r["status"], r["status"]), r["status"]), "cell"),
                     P(_t(r.get("case"), names, 260), "cell"),
                     P(_t(said, names, 800), "cell")])
    el.append(table(data, (0.17, 0.08, 0.33, 0.42), zebra=True))

    # ---- 2. How to read ---------------------------------------------------
    el.append(P("How to read this report", "h2"))
    for k, v in HOW_TO_READ:
        el.append(P("<b>{}</b> - {}".format(_esc(k), _esc(v)), "small"))

    # ---- 3. One section per case -----------------------------------------
    for r in rows:
        el.append(PageBreak())
        _case_section(el, r, evidence.get(r["test_id"]) or {}, info.get(r["test_id"]) or {}, base,
                      P, S, table, kv, hdr, coloured, page_w, meta)

    # ---- 4. Run details --------------------------------------------------
    el.append(PageBreak())
    el.append(P("Run details", "h1"))
    el.append(kv([(k, _t(v)) for k, v in meta.get("conditions", [])], widths=(0.2, 0.8)))

    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin,
                            bottomMargin=32, title=title)
    doc.build(el, onFirstPage=footer, onLaterPages=footer)
    return True


def _case_section(el, r, ev, inf, base, P, S, table, kv, hdr, coloured, page_w, meta):
    from reportlab.platypus import Spacer
    tid, status = r["test_id"], r["status"]
    names = case_names(ev, base)
    steps = ev.get("steps") or []
    defs = dict((d[0], d) for d in (inf.get("steps") or []))
    faucet = set(d for d, n in base.items() if n == "faucet")

    el.append(P("{} &nbsp; {}".format(_esc(tid), coloured(STATUS_WORDS.get(status, status), status)), "h1"))
    known = {}
    for s in steps:
        for k, n in (s.get("known") or {}).items():
            known[k] = known.get(k, 0) + n
    el.append(kv([
        ("What it checks", _t(inf.get("purpose") or r.get("case"), names)),
        ("Passes when", _t(r.get("expected"), names)),
        ("Result", _t(r.get("actual"), names)),
        ("Decided by", _t(decided_by(status, steps, names), names)),
        ("Known Rubix issue", _esc("; ".join("{} ({} refusal{})".format(k, n, "s" if n != 1 else "")
                                             for k, n in known.items()))),
        ("Took", _esc("{:.0f} s".format(r.get("seconds") or 0))),
    ]))

    # who took part
    parts = ev.get("participants") or []
    if parts:
        el.append(P("Who took part", "h2"))
        data = [hdr("Name", "Role in the case", "Node", "DID")]
        for p in parts:
            data.append([P("<b>{}</b>".format(_esc(names.get(p.get("did")) or "")), "cell"),
                         P(_esc(p.get("role")), "cell"), P(_esc(_node(p.get("host"))), "cell"),
                         P(_esc(p.get("did")), "cell")])
        el.append(table(data, (0.14, 0.22, 0.12, 0.52), zebra=True))

    if not steps:
        el.append(P("What happened", "h2"))
        el.append(P(_t(r.get("note"), names) or "-"))
    else:
        el.append(P("Steps", "h2"))
        data = [hdr("Step", "What it does", "Outcome", "Rubix calls", "Time")]
        for s in steps:
            calls = s.get("calls") or []
            ref = len([c for c in calls if not c.get("accepted")])
            n = ("{} call{}{}".format(len(calls), "s" if len(calls) != 1 else "",
                                      ", {} refused".format(ref) if ref else "") if calls else
                 "none" if "calls" in s else "not recorded")
            data.append([P("<b>{}</b>".format(_esc(s.get("id"))), "cell"), P(_t(s.get("title"), names), "cell"),
                         P(coloured(s.get("outcome") or "-"), "cell"), P(_esc(n), "cell"),
                         P(_esc("{:.0f} s".format(s.get("seconds") or 0)), "cell")])
        el.append(table(data, (0.08, 0.54, 0.12, 0.16, 0.10), zebra=True))
        for s in steps:
            _step_section(el, s, defs, names, faucet, P, S, table, kv, hdr, coloured)

    # the case's database check
    checks = ev.get("checks") or []
    if checks or ev.get("wallets"):
        el.append(P("Database check of the whole case", "h2"))
        if ev.get("db_summary"):
            el.append(P(_t(ev["db_summary"], names), "small"))
    if checks:
        data = [hdr("Check", "Result", "What was found", "How it was checked")]
        for c in checks:
            ok = c.get("ok")
            data.append([P(_esc(CHECK_NAMES.get(c.get("check"), c.get("check"))), "cell"),
                         P(coloured("OK", "PASS") if ok else coloured("FAILED", "FAIL") if ok is False
                           else coloured("not checked", "SKIP"), "cell"),
                         P(_t(c.get("detail"), names, 600), "cell"), P(_t(c.get("how"), names), "cell")])
        el.append(table(data, (0.15, 0.09, 0.42, 0.34), zebra=True))
        for c in checks:
            rej = c.get("rejected") or {}
            if c.get("check") == "fullnode" and rej:
                el.append(P("Fullnode rejections ({}){}:".format(
                    len(rej), "; the fullnodes DISAGREE on " + ", ".join(t[:10] for t in c.get("disagree") or [])
                    if c.get("disagree") else ""), "h3"))
                for t, why in list(rej.items())[:12]:
                    el.append(Paragraph_bullet(P, "tx {}: {}".format(_esc(t[:10]), _t(why, names, 300))))
                if len(rej) > 12:
                    el.append(P("... and {} more in the DB evidence JSON".format(len(rej) - 12), "small"))
    wallets = ev.get("wallets") or {}
    if wallets:
        el.append(P("Wallets before -> after (RBT)", "h3"))
        data = [hdr("Name", "Node", "Free", "Locked", "Pledged", "Changed")]

        def ba(w, k):
            return "{:g} -> {:g}".format((w.get("before") or {}).get(k, 0), (w.get("after") or {}).get(k, 0))
        for did, w in wallets.items():
            data.append([P("<b>{}</b>".format(_esc(names.get(did) or did[:16])), "cell"),
                         P(_esc(_node(w.get("host"))), "cell"), P(_esc(ba(w, "free")), "cell"),
                         P(_esc(ba(w, "locked")), "cell"), P(_esc(ba(w, "pledged")), "cell"),
                         P(_t(w.get("changes"), names), "cell")])
        el.append(table(data, (0.14, 0.11, 0.16, 0.12, 0.14, 0.33), zebra=True))
        for did, w in wallets.items():
            lines = w.get("rows") or []
            if lines:
                el.append(P("{} - row by row on {}".format(_esc(names.get(did) or did[:16]),
                                                           _esc(_node(w.get("host")))), "h3"))
                for line in lines[:30]:
                    el.append(Paragraph_bullet(P, _t(line, names)))
                if len(lines) > 30:
                    el.append(P("... {} more line(s) in the DB evidence JSON".format(len(lines) - 30), "small"))
    el.append(Spacer(1, 4))


def Paragraph_bullet(P, text):
    return P("&bull; " + text, "bullet")


def _step_section(el, s, defs, names, faucet, P, S, table, kv, hdr, coloured):
    from reportlab.platypus import KeepTogether
    sid = s.get("id") or ""
    outcome = s.get("outcome") or "-"
    calls = s.get("calls") or []
    # An older record has no "does": take it from the case's STEPS by title
    # (step IDs move when a case is reordered), else by ID.
    d = next((x for x in defs.values() if len(x) > 2 and x[1] == s.get("title")), None) or \
        defs.get(sid.split(" ")[0]) or ()
    does = s.get("does") or (d[2] if len(d) > 2 else "")
    head = P("{} - {} &nbsp; {} &nbsp; <font size=7 color='#666666'>({:.0f} s)</font>".format(
        _esc(sid), _t(s.get("title"), names), coloured(outcome), s.get("seconds") or 0), "h2")
    why = OUTCOME_WORDS.get(outcome, "")
    problems = (s.get("wrong") or []) + (s.get("damage") or []) + (s.get("hardware") or [])
    if problems:
        why += " " + "; ".join(tidy(x, names) for x in problems)
    block = [head, kv([("What the lab does", _t(does, names)),
                       ("What Rubix must do", _t(s.get("expect"), names)),
                       ("Outcome", _esc(why)),
                       ("Where it stopped", _t(stopped(s, names), names))])]
    el.append(KeepTogether(block))

    # every call
    if calls:
        el.append(P("Calls - " + _t(calls_summary(calls, faucet), names), "h3"))
        shown, hidden = _pick(calls)
        data = [hdr("#", "From -> to (sender's node)", "What", "Result", "Tokens used, quorum pledge / why refused")]
        last = 0
        for c in shown:
            if c["n"] > last + 1 and last:
                data.append([P("", "cell"), P("<i>... calls {}-{} not shown (same kind; all in the DB evidence "
                                              "JSON)</i>".format(last + 1, c["n"] - 1), "cell"), "", "", ""])
            last = c["n"]
            if c.get("accepted"):
                res = "accepted{}<br/>tx {}".format(
                    " ({:.1f} s)".format(c["secs"]) if c.get("secs") is not None else "", _esc(c["txid"][:10]))
                if c.get("credited") is True:
                    res += "<br/>credited to " + _esc(names.get(c.get("to")) or c.get("to", "")[:16])
                elif c.get("credited") is False:
                    res += "<br/>" + coloured("NOT credited to " + (names.get(c.get("to")) or c.get("to", "")[:16]),
                                              "FAIL")
                detail = "<br/>".join(_t(x, names) for x in tokens_lines(c, names))
            else:
                w = c.get("where") or {}
                res = "{}{}<br/>by the {}<br/>{}".format(
                    coloured("REFUSED", "FAIL"), " ({:.1f} s)".format(c["secs"]) if c.get("secs") is not None else "",
                    _esc(w.get("side") or "?"), _esc(w.get("stage") or ""))
                detail = ("<b>Why:</b> {}<br/><font color='#555555'>Rubix said: {}</font><br/>"
                          "<font color='#555555'>A refused call leaves no transaction record, so the tokens "
                          "Rubix picked are only those its message names; what the payer held is in the "
                          "step's notes.</font>").format(
                    _t(rubix_reasons.sentence(c.get("reason"), names), names),
                    _t(c.get("reason"), names, 500))
            frm = _parties(c, names)
            if c.get("from") in faucet:
                frm += " (faucet top-up)"
            data.append([P(str(c["n"]), "cell"),
                         P("{}<br/><font color='#666666'>{}</font>".format(_esc(frm), _esc(_node(c.get("node")))),
                           "cell"),
                         P("{}<br/><font color='#666666'>{}</font>".format(_esc(_what(c)), _t(_memo(c), names, 80)),
                           "cell"),
                         P(res, "cell"), P(detail, "cell")])
        el.append(table(data, (0.05, 0.19, 0.17, 0.17, 0.42)))
        if hidden:
            el.append(P("{} call(s) not shown above; every call is in the DB evidence JSON under this step's "
                        "\"calls\".".format(hidden), "small"))
    elif s.get("calls_error"):
        el.append(P("The calls could not be read: " + _esc(s["calls_error"]), "small"))

    # the step's own checks and notes
    checks = s.get("checks") or []
    if checks:
        # A case states each check as the failure it looks for (steps.Step.check).
        el.append(P("Checks this step made - each line is the failure the lab looked for", "h3"))
        for c in checks:
            ok = c.get("ok") if isinstance(c, dict) else c[0]
            detail = c.get("detail") if isinstance(c, dict) else c[1]
            el.append(Paragraph_bullet(P, "{} - {}".format(
                coloured("did not happen (OK)", "PASS") if ok else coloured("HAPPENED (FAILED)", "FAIL"),
                _t(detail, names))))
    notes = s.get("notes")
    if notes is None and s.get("summary"):
        notes = [x for x in str(s["summary"]).split("; ") if x]      # an older report
    if notes:
        el.append(P("What the step recorded", "h3"))
        for n in notes:
            el.append(Paragraph_bullet(P, _t(n, names)))
    if s.get("known"):
        el.append(P("Known Rubix issue behind refusals here: " + _esc(", ".join(
            "{} ({})".format(k, v) for k, v in s["known"].items())), "small"))


def _pick(calls, first=15, last=10, cap=40):
    """The calls a table shows: all when few; else the first and last ones and
    every refused one (up to `cap`)."""
    if len(calls) <= first + last + 5:
        return calls, 0
    keep = dict((c["n"], c) for c in calls[:first] + calls[-last:])
    for c in [c for c in calls if not c.get("accepted")][:cap]:
        keep[c["n"]] = c
    shown = [keep[n] for n in sorted(keep)]
    return shown, len(calls) - len(shown)


# ---------------------------------------------------------------------------
# Rebuild from a report's JSON files
# ---------------------------------------------------------------------------

def _load_cases(name):
    path = os.path.abspath(os.path.join(HERE, "..", name, "{}_cases.py".format(name)))
    if not os.path.exists(path):
        sys.exit("no case module at {}".format(path))
    spec = importlib.util.spec_from_file_location("{}_cases".format(name), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    ap = argparse.ArgumentParser(description="Rebuild a run report's PDF from its JSON files.")
    ap.add_argument("--rebuild", required=True, help="the catalogue_<suite>_<time>.json report")
    ap.add_argument("--evidence", help="the <suite>_db-evidence_<time>.json beside it")
    ap.add_argument("--cases", help="the suite (prs, issues, master, ...) - for each case's purpose and steps")
    ap.add_argument("--out", help="the PDF to write (default: beside the JSON, *_rebuilt.pdf)")
    a = ap.parse_args()
    with open(a.rebuild, encoding="utf-8") as fh:
        rep = json.load(fh)
    evidence = {}
    if a.evidence:
        with open(a.evidence, encoding="utf-8") as fh:
            evidence = dict((e["case"], e) for e in json.load(fh).get("cases", []))
    info = module_info(_load_cases(a.cases)) if a.cases else {}
    out = a.out or os.path.splitext(a.rebuild)[0] + "_rebuilt.pdf"
    meta = rep.get("run") or {}
    title = "Rubix Lab - {} run".format(meta.get("asset", "")).strip()
    if not build_pdf(out, title, meta, rep.get("results") or [], (), evidence=evidence, info=info):
        sys.exit("reportlab is not installed")
    print(out)


if __name__ == "__main__":
    main()

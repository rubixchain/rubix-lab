# Port security — where this stands

Three scripts, all run from the controller. Everything stays inside the lab
fleet: no office system, router or public address receives a packet.

| Script | What it does | Changes anything? |
|---|---|---|
| `scan_surface.py` | What a node EXPOSES, probed from another lab machine | No |
| `node_attacker.py` | The same, from an untrusted host (a VM) that the fleet does not know | No |
| `port_necessity.py` | What a node NEEDS: closes ports, runs real transfers | Yes — firewall, put back |
| `load_ops.py` | `port_necessity.py --load`: continuous and bulk part-token load | No (imported) |

## What has been measured

**Stage 1, 2026-12-24, all 28 machines.** Ten of fourteen ports are closed to the
network. Four answer: SSH 22, swarm 4002 (legitimate), **Postgres 5433 — the
lab's standard password opens it**, and **API 20000 — it lists DIDs with no
authentication at all**.

So any machine on the office network can spend RBT from any lab DID, using the
documented API and the product's own default password. That is the lab's
configuration, not a Rubix bug: the product binds the API to `localhost` by
default and the lab set `0.0.0.0` so the controller could reach nodes; Docker
publishes Postgres on every interface and bypasses ufw. Worth raising with core
all the same: a fund-moving API that defaults to no authentication.

**Stage 2, 2026-12-24, the full ladder** (`reports/json/port-necessity_2026-12-24_15-00-52.json`).
Node under test .108:20000; sender .110, receiver .111, quorum .112.

| Rung | sender | receiver | quorum |
|---|---|---|---|
| open, extras, db, api-lan | works | works | works |
| api-shut | cannot be driven | works | works |
| swarm-shut | cannot be driven | **works** | **works** |

**At scale, 2026-12-24** (`port-necessity_2026-12-24_15-54-01.json`), 18 machines
transacting at the same instant, none of them one of the four participants:

| Rung | sender | receiver | quorum |
|---|---|---|---|
| api-shut | cannot be driven | **18 of 18 credited** | **18 of 18 credited** |
| all-shut | cannot be driven | not read (see below) | **18 of 18 credited** |

**The answer so far: a node that is already running and peered needs NO inbound
port at all** — not the API, not Postgres, not even the swarm port. Measured in
all three roles, and at eighteen machines at once, not inferred. Load did not
change it: the machine held ~3,500–4,000 tracked connections of a 262,144 limit,
nowhere near the point where an evicted connection would start to matter.

`all-shut` as receiver is **not yet known**. The 18 transfers were accepted, but
that rung closes the node's own database, so whether it was credited could not
be read at the time — and the first version of the script wrongly called that a
failure. It now re-reads once the ports reopen.

Why that is correct rather than a mistake:

1. These rules filter **inbound** only. Nothing stops the node reaching out.
2. The chain accepts `ESTABLISHED,RELATED` above every drop, so no machine can
   lock itself or the controller out. Any packet on a connection that already
   exists is accepted whatever its port.
3. Rubix and IPFS peers hold long-lived connections that the node itself opened
   **outward**. A quorum request from .112 comes back down a connection .108
   opened, arriving on an ephemeral port — never on 4002.

`cannot be driven` for the sender is the controller being unable to call the
API to start the transfer. That is the lab's control path, not Rubix failing.

## What is still open

**What a node needs to JOIN**, as opposed to keep working. The ladder cannot see
it, because rule 2 protects every connection that already exists.

Two ways to reach it, and only one of them is sound:

- **Fresh peers at scale** (`--scale N`): transact with N nodes on machines that
  are *not* the four participants, so connections that may never have existed
  have to be made while the ports are shut. No restart, nothing disturbed.
  **This is the one to use.**
- **A real cold start** (`--restart-first`): restart the node with its ports
  already closed. Faithful, but a
  node's shutdown can kill its neighbours' IPFS daemons
  (`core/shutdown_manager.go`, `killall -9 ipfs`), so it risks deafening the
  other eight nodes on that machine. Use only deliberately.

Cutting the existing connections with iptables instead — dropping
`ESTABLISHED,RELATED` — **does not work**, and the reason is worth recording: a
node's outbound connections use kernel-shared ephemeral ports, so no rule can
single out this node's connections from the other eight nodes' on the same
machine. The only ways to cut one node's connections are to restart it, or to
delete its flows from conntrack by owning PID.

## Under load — first run 2026-12-29

`port-necessity_2026-12-29_15-22-13.json`, node under test .107:20000, sender
.108, receiver .110, quorum .111, 20 machines, eight windows of 420 s. Scored
with the corrected classification (below):

| Rung | Role | Credited | Refused | of which a token shortage |
|---|---|---|---|---|
| api-shut | receiver | 153 / 154 | 1 | 0 |
| api-shut | quorum | 161 / 177 | 16 | 0 |
| swarm-only | receiver | 181 / 189 | 8 | 0 |
| swarm-only | quorum | 233 / 244 | 11 | 0 |
| swarm-peers | receiver | 179 / 226 | 47 | 0 |
| swarm-peers | quorum | 66 / 1934 | 1868 | **1859** |
| all-shut | receiver | 15 / 407 | 392 | 140 |
| all-shut | quorum | 9 / 2638 | 2629 | **2629** |

**The finding: peers really do dial the swarm port inbound under load.** 2,541
packets from twelve addresses arrived on 4002 while the node was signing at
api-shut, and 129 from twenty-three while it was receiving. The 1 RBT runs
never saw that — which is where "no inbound port at all" came from. Through
both rungs where 4002 was open to everyone the node worked, with its API shut
and then with its API and Postgres shut. So the API, Postgres, IPFS API,
gateway, send, receive and listener ports are unnecessary under load too, and
**4002 is the port that carries real inbound traffic**.

**swarm-peers as receiver also worked** (179 credited; the 40 remaining
refusals were the lab's own 60 s client timeout waiting on a counterparty's
API, not the ports).

**swarm-peers and all-shut as quorum are inconclusive**, and all-shut as
receiver partly so: the quorum ran out of tokens to pledge with. Every pledge
holds at least one token until the receiver spends onward, so a quorum signing
a sustained stream needs about one token per transfer. It was funded 430 RBT,
signed 394 transfers in the earlier windows, and then refused 4,488 with
`lockSelectedTokens: no tokens provided`. Those rungs measured an empty wallet.

**The bulk half did not run at all** — "no parcel was built" in every window.

### Fixed after that run, not yet re-run

* **The counting chain was in the wrong place.** It was appended to the end of
  `RUBIXSEC`, so it only ever saw packets that fell through every ACCEPT and
  DROP: established traffic was accepted at rule 2 and never counted (the
  "replies to connections opened outward" line has structurally always read
  zero), dropped packets were counted by nobody, and a port opened to named
  peers was accepted above the counters. That is why swarm-peers and all-shut
  show empty paths. It is now inserted at the TOP of the chain.
* **`--quorum-tokens`** (default 1500): the signer is topped up to a token
  count before every window, not to an RBT value. `prepare()` runs with the
  ports still open, so this reaches the node under test as well.
* **UNREACH now counts only unanswered calls to the node under test.** A
  timeout calling a counterparty is the lab's own path or a slow transfer and
  is reported separately.
* **The R-31 pattern was far too broad** (`genesis|minter|allowlist`), so it
  labelled `failed to update token_denom` as the allowlist bug. Narrowed, and a
  token shortage is now named as a shortage rather than a refusal.

## How it works

Everything above moved **1 RBT: one whole token**, once, or once from each of
eighteen machines at the same instant. That is enough to say what a connected
node needs when little is happening. It cannot show a port that only matters
under load, and two things in load can make one compulsory:

1. **A connection evicted from the conntrack table is no longer ESTABLISHED**,
   so the drop rules begin to bite. The runs so far sat at 3,500–4,000 of a
   262,144 limit — nowhere near it. Only sustained traffic gets there.
2. **A part token drags in nodes that were never peers.** The quorum fetches
   the parent's whole-token genesis and chain from whoever holds it. If such a
   node dials IN, swarm 4002 is needed inbound — and a single whole-token
   transfer never asks anyone for a parent.

`--load` therefore runs each rung and role as a **window** instead of a
transfer:

* **continuous** — every machine in `--scale` pays 0.1 RBT to (or through) the
  node under test, one transfer after another, for `--window` seconds. Duration
  and connection churn.
* **bulk** — one transfer carrying `--bulk-tokens` part tokens. The default is
  1,000 tokens of 0.1 = **100 RBT in a single transaction**, which is the shape
  asked for: a small amount made of a great many tokens.

The parcel is a wallet holding nothing but 0.1 tokens, so one payment of 100
RBT takes a thousand of them with no splitting at all
(`core/parts/denom.go`, `GetSplitAndNonsplitTokenDenom`). Building the first
one costs hundreds of small payments; after that it is handed on in a single
transfer and the holder is a shaped wallet in its own right. Name it with
`--parts-bank` on later runs and the shaping is skipped.

Two traps that shape the design, both in product code:

* **A wallet holding exactly what it pays cannot pay it.** `core/parts/parts.go`
  sums token values as float64 and compares `totalBalance < transferAmount`
  without rounding to 3dp, so 1,000 × 0.1 reads as 99.9999999999986 and 100 RBT
  is refused (R-05). Every parcel carries spare tokens.
* **One whole token in the payer's wallet silently shrinks the transfer.**
  Selection takes the largest denomination first
  (`core/wallet/token_lock.go:411-560`), so a 1 RBT faucet top-up would turn a
  thousand-token transfer into a hundred-token one. The parcel's payer is
  cleared of whole tokens before every window, with the ports still open.

### What it records, and what it does not

Nothing is judged. The run reports, per rung and role: how many transfers were
attempted, accepted and **credited** (a `transaction_units` row on the
receiver's own node, never just a `transactions` row); how many were refused and
**what Rubix said**; how many **never reached Rubix at all** — the only kind of
refusal a closed port can produce; when the first refusal came, after how many
seconds and how many transfers; the peak conntrack count and Rubix's peak RSS on
the machines under load; any kernel kill during the window; and who arrived on
which of the node's ports.

Refusals that are already known Rubix issues are named as such and counted
separately — the `token_denom` deadlock on concurrent fractional pledges (R-01),
the ex-quorum unpledged refusal (R-08), the float-summed balance (R-05), a lost
quorum setup (R-15), epoch intolerance (R-20), chain disagreement (R-04/R-07).
They are not port findings and the report does not let them read as any.

A quorum's memory grows with the **square** of the tokens in one transfer (R-03:
500 RBT +2.2 GB, 1,000 +8.8 GB, then the kernel killed it), and a 1,000-token
parcel is exactly that shape. So Rubix's RSS is sampled every 5 s and
`journalctl -k` is read after each window: a node killed for memory must never
be recorded as a node that needed a port.

### Running it

```
python3 port_necessity.py --apply --load --scale 20 \
        --profiles api-shut,swarm-only,swarm-peers,all-shut \
        --roles receiver,quorum --sudo-pass-file ~/.rubix-lab-sudo
```

Eight windows of seven minutes ≈ an hour of load. The whole ladder in all three
roles is 24 windows, and the sender role cannot be driven past `api-shut`
anyway — the four rungs above are the ones where the answer can still change.
The script prints the projected minutes and the faucet draw before it starts and
stops on `--max-rbt`.

Longer windows, more machines and larger parcels are the next step once this
reading is in: `--window`, `--scale`, `--bulk-tokens`.

### It cannot run out of tokens

A window draws thousands of RBT, and the quorum holds a pledge for every
transfer it signs until the receiver spends onward — so the faucet pair drains.
From 2026-12-29 nothing here fails for that:

* a short **test DID** is funded from the faucet by transfer, as always;
* a short **faucet DID or faucet quorum** mints more inside its own allowlist
  range, automatically, from `rc.fund_did`
  (`full-test/faucet_supply.py` — run `--check` to see where both stand);
* a payer short of **part tokens** makes them: whole RBT from the faucet, then
  0.4 payments that split it into 0.1 tokens, rather than skipping the window's
  bulk transfer.

Nothing else in the lab mints, and every top-up is recorded so the audits'
fleet total follows the supply.

## The ladder

`open` → `extras` → `db` → `api-lan` → `api-shut` → `swarm-only` →
`swarm-peers` → `all-shut`, each rung tighter than the last, each tried as
sender, then receiver, then quorum. `--apply` is required; without it the exact
rules print and nothing changes.

Every rung also records **who actually reached the node** during each operation:
a second chain of rules with no `-j` target counts packets and falls through,
changing nothing. Zeroed before each operation, read after.

## Safety

* `iptables-save` before anything changes; `iptables-restore` puts it back on a
  clean finish, a crash and Ctrl-C.
* All rules live in `RUBIXSEC` and name only the node under test's own ports, so
  the machine's other eight nodes are untouched.
* Loopback, established connections and SSH are always accepted, so nothing can
  be locked out.
* Nothing is written to any node's database.
* Root comes from a password typed per run, or from a file **you** name with
  `--sudo-pass-file` — owned by you, chmod 600, outside this repo. Keep it on
  the controller. It is never printed, never written to the report, and never
  put on a command line.

## Commands

```
python3 scan_surface.py --all --include-fixed
python3 port_necessity.py                                   # print the plan only
python3 port_necessity.py --apply --sudo-pass-file ~/.rubix-lab-sudo
python3 port_necessity.py --apply --scale 20 --sudo-pass-file ~/.rubix-lab-sudo
python3 port_necessity.py --apply --restart-first --profiles api-shut,all-shut \
        --roles receiver --sudo-pass-file ~/.rubix-lab-sudo
```

A restart loses quorum setup, which lives in the node's memory and is armed
through its API. So with `--restart-first` the **quorum** role can only be
measured while the controller can still reach the API — `open` through
`api-lan`. Past that it is reported NOT RUN with that reason, rather than
measured wrongly. The **receiver** role has no such limit, and is the
informative one anyway.

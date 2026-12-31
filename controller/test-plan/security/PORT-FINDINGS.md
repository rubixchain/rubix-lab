# Rubix node ports: what is visible, and what is actually needed

Written to be read and acted on without the surrounding conversation. Every
claim is labelled **MEASURED**, **CODE** or **NOT MEASURED**, and names the file
or source line it comes from. Treat nothing unlabelled as fact.

Build under test: `vaishnav/custom-testnet-Nov-30`, commit `c7a9bd05`
(`v1.0.5-49-gc7a9bd05`), the same binary on every node of the fleet.

Fleet: 192.168.1.0/24, one private LAN. Nine Rubix nodes per machine, Postgres
in Docker, bare-metal node process. No internet exposure was tested — see
section 9.

---

## 1. The port map

**CODE** — `core/config/config.go:141-152`, `constants/ipfs.go`. Every port a
node uses is derived from one number, `node_index` in its `config.toml`. `i`
below is that number.

| Name used here | Formula | What listens | Bound to |
|---|---|---|---|
| `api` | `20000 + i` | Rubix HTTP API (the whole command surface) | `[server] host` in config.toml |
| `send` | `21000 + i` | Rubix | all interfaces |
| `receive` | `(22000 + 1000*i) mod 65536` | Rubix | all interfaces |
| `listener` | `receive + 10` | Rubix peer listener | **127.0.0.1 only** (`core/core.go:238`) |
| peer pool | `receive + 11`, 5,000 ports wide | Rubix outbound peer sockets | ephemeral, outbound |
| `swarm` | `4002 + i` | IPFS (kubo) libp2p swarm | all interfaces |
| `ipfs` | `5002 + i` | IPFS HTTP API | all interfaces |
| `gateway` | `8081 + i` | IPFS gateway | all interfaces |
| `db` | `5433 + i` | Postgres, **published by Docker** | all interfaces |

Two consequences that matter for firewalling:

- **`listener` is bound to loopback.** Peer traffic does not arrive on it from
  the network; it arrives through the IPFS swarm and is forwarded in over
  loopback by kubo's `p2p` service. This is why nothing was ever counted on it.
- **`db` is published by Docker.** Docker's own NAT rules run before the
  filter table's INPUT chain, so a rule in INPUT does **not** close it. It must
  be closed in the `DOCKER-USER` chain, and after DNAT the destination port
  there is the container's `5432`, not `5433 + i`.

**Lab spacing.** This fleet uses `node_index` 0, 100, 200 … 800 for slots 0–8.
Slot `k` therefore has `i = 100k`. `receive` wraps: slot 7 (`i = 700`) gives
`receive` 1104 and `listener` 1114, inside the low port range.

---

## 2. What is visible today, with no firewall

**MEASURED** — `scan_surface.py`, 2026-12-24, all 28 machines, probed from
another lab machine (not from the controller, which is allowed in by design).

Of the fourteen ports probed per node, **ten were closed and four answered**:

| Port | State | What an unauthenticated caller on the LAN can do |
|---|---|---|
| 22 | open | SSH (key required) |
| `swarm` | open | libp2p handshake; this is the network's own transport |
| `db` | **open** | **The lab's standard Postgres password opens it.** Full read/write on the node's wallet tables |
| `api` | **open** | **No authentication of any kind.** `GET /rubix/v1/dids` lists every DID; the transfer endpoints move funds |

Conclusion recorded at the time: any machine on the office network can spend
RBT from any lab DID using the documented API. That is this fleet's
configuration, not a Rubix defect — the product binds the API to `localhost`
unless told otherwise (`config.EnsureServerSection`, PR #762) and the lab sets
`0.0.0.0` so the controller can drive nodes. It is still worth raising with
core that a fund-moving API has no authentication option at all.

---

## 3. What a node needs inbound — basic state

Basic state = one transfer of 1 RBT, one whole token, with the node already
running and already peered.

**MEASURED** — `port_necessity.py --apply`, 2026-12-24,
`reports/json/port-necessity_2026-12-24_15-00-52.json` (node under test
.108:20000; sender .110, receiver .111, quorum .112) and
`port-necessity_2026-12-24_15-54-01.json` (`--scale 20`, 18 machines
transacting at the same instant, none of them a participant).

| Rung (what was closed) | as sender | as receiver | as quorum |
|---|---|---|---|
| open / extras / db / api-lan | works | works | works |
| api-shut | cannot be driven¹ | works | works |
| swarm-shut (every own port dropped) | cannot be driven¹ | **works** | **works** |
| at 18 machines at once, api-shut | cannot be driven¹ | 18 of 18 credited | 18 of 18 credited |
| at 18 machines at once, all-shut | cannot be driven¹ | not readable² | **18 of 18 credited** |

¹ "Cannot be driven" is the **controller** being unable to call the API to
start a transfer. It is the lab's control path, not Rubix failing. A sender is
by definition called by a client, so its API must be reachable *from that
client* and from nowhere else.

² That rung closes the node's own database, so delivery could not be read while
it was shut. The script now re-reads after the ports reopen.

**Finding: a node that is already running and already peered needs no inbound
port at all to receive or to sign.**

---

## 4. What a node needs inbound — scaled state

Scaled state = 20 machines each paying 0.1 RBT repeatedly for 420 s, eight
windows, with the node under test in the receiver role and then the quorum
role.

**MEASURED** — `reports/port-necessity_2026-12-29_18-07-14.json`, node under
test .107:20000, 24 watched addresses. Counters are per source address per
port, read back from iptables after each window.

| Rung | Role | Credited / attempted | Inbound packets on `swarm` | On any other own port |
|---|---|---|---|---|
| api-shut | receiver | 187 / 458 | 35,197 | **0** |
| api-shut | quorum | 242 / 398 | 1,153,669 | **0** |
| swarm-only | receiver | 260 / 433 | 33,252 | **0** |
| swarm-only | quorum | 223 / 401 | 1,179,397 | **0** |
| swarm-peers | receiver | 228 / 413 | 31,010 | **0** |
| swarm-peers | quorum | 197 / 374 | 1,055,269 | **0** |
| all-shut | receiver | 241 / 427 | 30,563 | **0** |
| all-shut | quorum | 59 / 302 | 725,602 | **0** |

Across all eight windows only three counters ever recorded a packet:
everything the address sent to the machine, replies on connections opened
outward, and the node's `swarm` port. **The counters for `api`, `db`, `ipfs`,
`gateway`, `send`, `receive` and `listener` read zero in every window.**

**Finding: under sustained load, `swarm` is the only port of a Rubix node that
receives inbound traffic at all. Every other port is unused from the network.**

The node nevertheless kept receiving and signing with `swarm` dropped as well,
because the rule set accepts `ESTABLISHED,RELATED` above every drop and the
peers' connections had been opened by the node itself, outward.

### Two caveats an agent must carry forward

1. **The `swarm` counter does not separate new dials from existing
   connections.** It counted every packet to that port, established ones
   included — and 37–84% of everything those addresses sent to the machine was
   on established connections. How much of the `swarm` traffic was a peer
   *dialling in* is therefore **NOT MEASURED**. Counters that match
   `ctstate NEW` only were added after this run and have not yet been read.
2. **The machine-wide counters are machine-wide.** The "everything it sent" and
   "replies" rules carry no destination port, so they count traffic to all nine
   nodes on the machine, not only the node under test. Only the per-port
   counters are node-specific — and those are the zeros above.

### What was not achieved

**NOT MEASURED — the bulk part-token transfer.** The intended second half of
each window is one transfer carrying 1,000 part tokens of 0.1 RBT (100 RBT in
one transaction), which is what makes a quorum fetch parent-token genesis data
from nodes that were never its peers — the one mechanism that could make an
inbound `swarm` dial unavoidable. The parcel failed to build in both runs and
no bulk transfer was sent. Until it runs, **the scaled finding covers
continuous small transfers only.**

### Confounders in that run, none of them a port

- `.118:20000` refused 139–140 times in **every** window and completed no
  transfer all run (`lockSelectedTokens: no tokens provided`). Its own wallet,
  most likely `token_denom` drift (R-30). That is the whole shortage column.
- 9–132 refusals per window from one or two payers with R-31, the whole-token
  genesis fetch for a second-hand part.
- 94 timeouts from `.119` at all-shut/quorum only — but `.119`'s own counters
  show 31,744 packets reaching `swarm`, so it reached the node. Consensus, not
  connectivity.

---

## 5. Why a node works with everything closed

**CODE** and **MEASURED** together. Three facts, in order:

1. iptables `INPUT` filters **inbound only**. Nothing in these rule sets stops
   a node from reaching out.
2. The rule set accepts `ESTABLISHED,RELATED` above every drop, deliberately,
   so that no machine can lock itself or the controller out. Any packet on a
   connection that already exists is accepted whatever port it lands on.
3. Rubix and IPFS peers hold long-lived connections that the node itself
   opened outward. A pledge request from a quorum's peer comes back down a
   connection this node opened, arriving on an **ephemeral** port — never on
   `swarm`.

**Therefore: the measured answer applies to a node that is already connected.**
A node that has just started, or whose conntrack table has been flushed, or
whose peers have all restarted, must make connections again. Who dials whom in
that situation is **NOT MEASURED** (section 8).

**CODE** — dropping `ESTABLISHED,RELATED` to force the question does not work
and should not be attempted: a node's outbound connections use kernel-shared
ephemeral ports, so no rule can tell this node's connections from the other
eight nodes' on the same machine. Only restarting the node, or deleting its
flows from conntrack by owning PID, cuts one node's connections.

---

## 6. The ruleset this supports, per role

Inbound default DROP, with these exceptions. Ports are the node's own, by the
formulas in section 1.

| Port | Sender | Receiver | Quorum | Reason |
|---|---|---|---|---|
| `api` | **from its client only** | drop | drop | A sender is called by a client; a receiver and a quorum are never called by one. MEASURED: zero inbound packets in the receiver and quorum roles |
| `swarm` | allow from peers | allow from peers | allow from peers | The only port that carries inbound traffic. Whether a dial-in is *required* is NOT MEASURED — keep it open until section 8 is answered |
| `db` | drop | drop | drop | Rubix reaches Postgres over loopback/Docker. MEASURED: zero inbound. **Must be dropped in `DOCKER-USER`, dport 5432** |
| `ipfs` | drop | drop | drop | MEASURED: zero inbound. An open IPFS API is a full repo-control surface |
| `gateway` | drop | drop | drop | MEASURED: zero inbound |
| `send` | drop | drop | drop | MEASURED: zero inbound |
| `receive` | drop | drop | drop | MEASURED: zero inbound |
| `listener` | drop | drop | drop | CODE: bound to 127.0.0.1, unreachable from the network in any case |
| 22 | admin hosts only | admin hosts only | admin hosts only | Operations, not Rubix |

**This table is for a POOL node.** A fullnode, the faucet and the faucet quorum
have never been measured - see section 7 before applying anything to those.

Required in every case, or the node stops working:

- **All outbound traffic.** Everything above rests on the node opening its own
  connections.
- **`ESTABLISHED,RELATED` inbound.**
- **Loopback.** The peer listener and the database are reached over it.

A node is usually more than one role at once; take the union.

---

## 7. Roles not yet measured

**Everything in sections 3 and 4 came from a pool node.** Three roles on this
fleet have never been measured and must not inherit those findings:

| Role | Why it may differ | Status |
|---|---|---|
| **fullnode** (.101–.104) | Holds no DID, signs nothing, is never called by a client. It subscribes to every published transaction (`core/core.go:259`) and answers DID→peer lookups for the whole fleet — so other nodes ask *it* for things, where a pool node only needs its own transfer partners. Its inbound need is plausibly greater, not smaller. **Also: these four are the bootstrap list** (`systems/bootstrap-nodes.txt`), so closing their swarm ports has fleet-wide reach | Test built (`--fullnodes`), **not yet run** |
| **faucet** (.105) and **faucet quorum** (.106) | Every RBT in the fleet comes from them; the quorum signs every funding transfer | **Never measured** |

Until the fullnode watch has run, **treat a fullnode's swarm port as required**
and close only the ports that read zero everywhere.

## 8. Open questions, in priority order

1. **What does a node need inbound in order to JOIN?** Unanswered. The ladder
   cannot see it, because the `ESTABLISHED,RELATED` rule protects every
   connection that already exists. Two routes: transact with machines that are
   *not* the usual participants, so connections that may never have existed
   must be made while the ports are shut (`--scale N`, sound, nothing
   disturbed); or restart the node with its ports already closed
   (`--restart-first`, faithful but a node's shutdown can kill its neighbours'
   IPFS daemons — `core/shutdown_manager.go`, `killall -9 ipfs`). Use the
   first. Note `--restart-first` cannot measure the quorum role beyond
   `api-lan`, because a restart loses quorum setup and that is armed through
   the API.
2. **How much of the `swarm` traffic is peers dialling in?** Counters matching
   `ctstate NEW` only now exist, on every watched address and on the swarm
   port, inserted above the policy rules so a peer turned away by a drop is
   still counted. Not yet read.
3. **The bulk part-token transfer.** Section 4. The parcel has never built.
4. **`all-shut` as receiver in the basic ladder** — accepted but not readable
   at the time; the re-read after reopening is in place, not yet exercised.

---

## 9. Internet exposure

**Out of scope, and nothing about it has been measured.** All testing stays
inside the lab LAN; no office system, router or public address receives a
packet from these scripts.

Three facts an agent should carry into any VM firewall decision:

- **Traffic cannot arrive at a LAN node carrying an outside source address
  anyway.** TCP needs a return path; a node given a foreign source replies via
  its gateway, the reply is lost, and every port reads closed. That measures
  the missing route, not the node. It does not need testing: a node applies
  **no** source-address check of its own, so an unknown host on the LAN is the
  same test.
- **CODE: neither `setup.sh` nor Rubix sets kubo's
  `Swarm.DisableNatPortMap`.** Every node therefore asks its router for a
  port mapping for its swarm port. Whether any succeeded is only visible in the
  router's own forwarding table. **If a VM must not be reachable from outside,
  set `Swarm.DisableNatPortMap = true` in its kubo config as well as filtering
  inbound** — a firewall on the VM does not stop the node asking the network
  above it for a path.
- **Whether anything is forwarded today is a question for whoever runs the
  office network** (ask for the port-forwarding table), not a test to run.

---

## 10. Evidence index

| File | What it holds |
|---|---|
| `reports/json/port-necessity_2026-12-24_15-00-52.json` | The basic ladder, all three roles |
| `reports/json/port-necessity_2026-12-24_15-54-01.json` | The basic ladder at `--scale 20` |
| `reports/port-necessity_2026-12-29_15-22-13.json` | First load run. Its paths are unreliable: the counting chain was appended below the accept and drop rules |
| `reports/port-necessity_2026-12-29_18-07-14.json` | Second load run, the one section 4 is read from |
| `controller/test-plan/security/README.md` | How the scripts work, and each run as it was read |
| `controller/test-plan/RUBIX-ISSUES.md` | R-30, R-31 and the other product issues named above |

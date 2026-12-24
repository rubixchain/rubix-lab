# Port security — where this stands

Three scripts, all run from the controller. Everything stays inside the lab
fleet: no office system, router or public address receives a packet.

| Script | What it does | Changes anything? |
|---|---|---|
| `scan_surface.py` | What a node EXPOSES, probed from another lab machine | No |
| `node_attacker.py` | The same, from an untrusted host (a VM) that the fleet does not know | No |
| `port_necessity.py` | What a node NEEDS: closes ports, runs real transfers | Yes — firewall, put back |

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

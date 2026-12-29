# Rubix Lab — Setup and Operating Runbook

## Start here — which of the two jobs is yours?

> **The lab is already installed. It is switched off.**
> → **"Starting the fleet from cold"**, the next section. Ten minutes, nothing
> is rebuilt, every DID and every RBT is still there.
>
> **Bare machines, or the fleet has to be built again from nothing.**
> → **Phases A-K**, in order. Hours, and it **destroys what is there**: Phase D
> wipes every node's database, Phase F mints new faucet DIDs. Everything the
> fleet holds — roughly 918 DIDs and 400,000 RBT of accumulated test state — is
> gone.

⚠️ **If you only need the lab running again, do NOT start at Phase A.** It is
the rebuild, and it cannot be undone.

**How to read this.** Every command block says where it runs: *on the
controller* (.120, from `~/Desktop/rubix/rubix-lab/controller` — the default
when nothing says otherwise), *at a lab machine's own keyboard*, or *over SSH
from the controller*. Every step ends with a **Check** — what the output must
say before you move on. Every machine keeps the lab in the same place,
`~/Desktop/rubix/rubix-lab`; the product repo is at
`~/Desktop/rubix/rubixgoplatform`; every controller tool reads
`controller/hosts.txt` through `controller/fleet.py`.

What the lab is: ~30 office desktops running one private Rubix testnet — four
fullnodes, a faucet pair, 22 pool machines of nine nodes each, a controller that
drives everything, and an explorer. It imitates Rubix's default testnet (testnet
mode, a `testnetswarm.key`, a fixed bootstrap list, an allowlist of minters) on
a network of its own: the lab's swarm key, the lab's four fullnodes as the
bootstrap peers, the lab's faucet DIDs as the allowed minters, compiled into the
build every node runs (`vaishnav/custom-testnet-Nov-30`, commit `c7a9bd05`, as
of 2026-12-28 — `node-versions.py` says what is actually out there).

---

## Starting the fleet from cold

Everything is installed, the LAN is up, the machines are off. Nothing below
changes a node's data. Work down the list; each step says what the output must
say.

### Which machine is the controller?

**`192.168.1.120`, hostname `rbxtk-020`.** Every machine in the lab is named
`rbxtk-0NN` after the last part of its address, so the shell prompt tells you
where you are: `rubix@rbxtk-020` is the controller, `rubix@rbxtk-025` is .125.

It is the machine that **runs no Rubix node** and holds the tooling. To be sure
you are on it:
```
hostname -I
ls ~/Desktop/rubix/rubix-lab/controller/hosts.txt
```
**Check:** the address is `192.168.1.120`, and `hosts.txt` is there — that file
is the lab's host list and exists on no other machine. The two other
no-node machines are .123 (the explorer) and any machine left out of `hosts.txt`.

Power the controller on first and work from its keyboard or over TeamViewer.
Everything below runs there, from `~/Desktop/rubix/rubix-lab/controller`, unless
a step says otherwise.

### The steps

**1. Power on every machine** — the physical button on each desktop. Nothing in
the lab configures Wake-on-LAN, so this part cannot be done from a keyboard.
Which machines, from the controller:
```
cd ~/Desktop/rubix/rubix-lab/controller
python3 fleet.py hosts --include-fixed
```
A machine commented out of `hosts.txt` is deliberately out — leave it off.

**The nodes start by themselves.** Nobody starts a node by hand: the install
enabled each one as a systemd unit (`systemctl enable --now
rubixgoplatform@<slot>`), so every slot starts at boot, and each node's
PostgreSQL container runs with `--restart always`, so Docker brings the
databases back too. Powering a machine on brings up its nine nodes, its nine
databases and its IPFS daemons, in that order, with no instruction from the
controller. The explorer on .123 is the one exception — it is not a service, and
Phase J starts it by hand.

So give the fleet **3 minutes** before checking anything. The unit waits on
`docker.service`, Docker waits on the network, and a check run too early reports
failures that fix themselves a minute later.

**2. Is everything up? Run on the controller:**
```
cd ~/Desktop/rubix/rubix-lab/controller
./preflight-check.sh --include-fixed
```
**Check:** every machine `ok` across SSH, DOCKER, CLOCK, UNITS, PGSQL, BIN,
SUDO, API, and the DID count at target (`38/38` for a pool machine). The last
line should read `N/N machine(s) fully ready`.

A machine that is not ready: see *Common problems* at the end — the three that
happen are a machine that never came back on the network, a machine whose nodes
did not start, and a machine that was never installed.

**3. Pick up any node that did not come back.** Skip this if step 2 said every
machine is ready — the nodes start themselves, so there is usually nothing to do
here. Otherwise, on the controller:
```
./restart-nodes.sh --include-fixed
```
It restarts only what is down, and stops all of a machine's nodes before
starting any (a Rubix shutdown kills every IPFS on its machine).
**Check:** it reports every selected node up.

**4. Can every node still receive? Run on the controller:**
```
./p2p-check.sh --include-fixed
```
**Check:** `N/N machine(s) with every node able to receive`, and
`IPFS restarts since the nodes started: 0`. A node can answer its API and still
be deaf — it would silently receive nothing in a test. The line names the fix:
`./restart-nodes.sh --host <ip> --force`.

**5. Is every node on the same build? Run on the controller:**
```
python3 node-versions.py --include-fixed
```
**Check:** the last line says `Uniform`, naming one commit. `MIXED` means a
machine was off during the last deploy and came back on the old build — deploy
to it:
```
cd exec-update
PREBUILT_BINARY="$HOME/Desktop/rubix/rubix-lab/systems/prerequisite/rubixgoplatform" ./update-exec.sh <branch> <that machine's ip>
cd .. && python3 node-versions.py --include-fixed
```

**6. Count the nodes, the DIDs and the money. Run on the controller:**
```
python3 check-nodes.py --include-fixed
```
**Check:** `Reachable: N/N node(s)`; the DID count matches the layout (plus the
four fullnodes' own DIDs, which the layout does not count); the faucet (.105)
and the faucet quorum (.106) each hold tens of thousands of RBT. This is also
the record of what the fleet held before the day's work.

**7. Re-arm the faucet quorum. Run on the controller:**
```
python3 faucet-setup.py
```
Quorum setup lives in memory and died with the power. Without this no test can
be funded. It never mints once the faucet node has a quorum, so re-running it is
safe.
**Check:** it reports the faucet quorum set up (it does not mint).

**8. The explorer and its UI on .123** — Phase J. Start it **before** any run you
want it to show: it records only what arrives while it is running.

**9. The lab web UI (optional). Run on the controller:**
```
python3 ~/Desktop/rubix/rubix-lab/controller/ui/server.py
```
Opens at `http://192.168.1.120:8470` — fleet, run builder, live runs, reports.

**10. Prove the fleet actually transacts. Run on the controller:**
```
cd test-plan/full-test
python3 smoke_test.py
```
**Check:** every node sends and its transfer is credited. This is the real
answer to "is the lab up" — steps 2-6 only say the processes are alive.

Then Phase K to run the tests.

---

## Phase A — Roles and layout

### A1. Roles (`controller/hosts.txt`)

| Role | Machines | Runs |
|---|---|---|
| `fullnode` | .101 .102 .103 .104 (one keyboard/mouse set) | one node, `-fullnode`, no DID. Together the bootstrap peers (`systems/bootstrap-nodes.txt`) |
| `faucet` | .105 | one node, the faucet DID |
| `faucet-quorum` | .106 | one node, the faucet quorum DID |
| `controller` | .120 | no node — drives everything |
| `explorer` | .123 | the explorer — no node |
| pool (no role) | every other machine | the 9 nodes of `systems/node-layout.txt` |

Quorum, sender and receiver are not roles: the test runner picks them per case
from the pool nodes. Down machines stay commented out with a reason and date.

### A2. Nodes on a pool machine (`systems/node-layout.txt`)

| Slot | node_index | API | Swarm | Postgres | DIDs |
|---|---|---|---|---|---|
| 0 | 0 | 20000 | 4002 | 5433 | 1 |
| 1 | 100 | 20100 | 4102 | 5533 | 1 |
| 2 | 200 | 20200 | 4202 | 5633 | 1 |
| 3–7 | 300–700 | 20300–20700 | 4302–4702 | 5733–6133 | 5 each |
| 8 | 800 | 20800 | 4802 | 6233 | 10 |

38 DIDs per machine. With today's 26 pool machines: 234 nodes, 988 DIDs. The
fullnode, faucet and faucet-quorum nodes are slot 0: port 20000. Every node
lives in `~/Desktop/rubix/rubix-lab/nodes/node<slot>` and runs as systemd unit
`rubixgoplatform@<slot>`. Live logs: `controller/node-logs.sh` (README.md,
"Where a node is, and how to see its live log").

### A3. Standardise access

- Same OS user on every machine: `rubix`
- Same wallet password on every node (the controller needs it for every call)
- Static IP or DHCP reservation for every machine — everything is keyed on it

**Check:** `python3 controller/fleet.py hosts --include-fixed` lists every
machine with the right role.

---

## Phase B — The controller (.120)

The controller runs no node, so it needs no Docker.

### B1. Packages

```
sudo apt update
sudo apt install -y git python3 python3-psycopg2 python3-reportlab python3-openpyxl \
                    curl rsync build-essential
```
plus **Go for building the product: 1.22 (what `go.mod` asks for) up to
1.26 — not newer.** A binary built with a newer Go cannot create DIDs:
`DID: invalid private key created, test signature failed, err: ecdsa: hash
length does not match hash function`. The product signs the raw message
`"test"` as if it were a SHA-256 hash (`BIPSign`, `crypto/bip39.go`), which
newer Go refuses (seen on .120, 2026-10-14). Pin the build's Go version,
whatever Go is installed (it downloads that version once):
```
go env -w GOTOOLCHAIN=go1.22.12
go version                      # prints go1.22.12
```
`go version ~/Desktop/rubix/rubixgoplatform/linux/rubixgoplatform` shows which Go
built a binary.

### B2. This repo and the product repo

```
git clone <rubix-lab repo> ~/Desktop/rubix/rubix-lab
chmod +x ~/Desktop/rubix/rubix-lab/controller/*.sh ~/Desktop/rubix/rubix-lab/controller/exec-update/*.sh
git clone https://github.com/rubixchain/rubixgoplatform ~/Desktop/rubix/rubixgoplatform
```
`controller/hosts.txt` is gitignored (real lab IPs), so a fresh clone does
not have it: copy it over, or write it from `hosts.txt.example` with the roles
in A1. If the product repo lives elsewhere, set `REPO_DIR` in
`controller/exec-update/exec-update.env` (copy the `.example`).

### B3. Passwordless SSH to every machine

```
cd ~/Desktop/rubix/rubix-lab/controller
./setup-ssh.sh
```
Asks each machine's login password once; safe to re-run after adding machines
to `hosts.txt` (machines that already have the key are skipped).

**Check:** `setup-ssh.sh` ends with every machine `OK`.

---

## Phase C — Docker Engine on every machine that runs a node

Fullnodes, the faucet pair and every pool machine.

**Use Docker Engine from the command line. Do not use Docker Desktop for Linux.**
Docker Desktop runs containers inside a VM and needs a logged-in desktop
session; these nodes must survive reboots with nobody logged in.

```
sudo apt update
sudo apt install -y docker.io
sudo systemctl enable --now docker     # start now AND at every boot
sudo usermod -aG docker $USER          # use docker without sudo
```

Log out and back in so the group change takes effect. Ubuntu's own `docker.io`
is enough: `setup.sh` uses plain `docker run`, no Compose.

**`enable` is the important one.** The database containers are created with
`--restart always`, but that only helps if the Docker service itself starts at
boot. Skip it and every reboot leaves the nodes with no database.

**Check (on the machine):** `docker run --rm hello-world` works without sudo,
and `systemctl is-enabled docker` prints `enabled`.

> **Do not purge and reinstall Docker to "start clean".** Stopping
> `docker.socket` breaks the daemon: Docker runs as `dockerd -H fd://`, which
> means systemd hands it a pre-opened socket from `docker.socket`. With that
> socket stopped, `dockerd` exits immediately with
> `failed to load listeners: no sockets found via socket activation`, retries,
> and then systemd rate-limits it with `Start request repeated too quickly`.
>
> Recover with:
> ```
> sudo systemctl reset-failed docker.service docker.socket
> sudo systemctl start docker.socket
> sudo systemctl start docker
> ```
> `reset-failed` must come first, or systemd refuses to start the unit at all.
>
> Also harmless: `Deleting nftables IPv4/IPv6 rules error="exit status 1"` at
> startup — info level, Docker starts normally afterwards.

---

## Phase D — Clear out the old installs (once)

Decided 2026-10-09: the old tokens are flushed, so the old DIDs go too, and
the faucet gets new DIDs and a new mint (Phase F). There is no undo. It is the
only wipe: the fresh fleet then runs on without being wiped again.

### D1. The old single node on every machine

```
cd ~/Desktop/rubix/rubix-lab/controller
./wipe-node-db.sh --legacy --include-fixed          # dry run: what it would do, per machine
./wipe-node-db.sh --legacy --include-fixed --yes    # type 'wipe' to confirm
```
It stops `rubixgoplatform.service`, deletes the `node` (or `rubix-node-db`)
container and volume, the old node's profile (config, DIDs, IPFS repo) and its
binaries. It refuses on a machine where a Rubix node is still running.
On .120 and .123 (no node any more) remove the old unit file by hand:
`sudo systemctl disable rubixgoplatform && sudo rm /etc/systemd/system/rubixgoplatform.service`

### D2. Everything else from the old setups

The legacy wipe only knows the standard single-node layout. Old Postgres
containers under other names, old localnet/testnet folders, the old faucet
folder and old swarm keys are found with two scans and removed by name:

- containers and listeners on the node machines:
  ```
  for h in $(python3 fleet.py hosts --include-fixed --with-nodes | awk '{print $1}'); do out=$(ssh -o BatchMode=yes -o ConnectTimeout=5 rubix@$h "docker ps -a --format '{{.Names}}  {{.Image}}  {{.Status}}  {{.Ports}}'; ss -ltn | grep -E ':(20000|4002) '; pgrep -af '[r]ubixgoplatform run'" 2>&1); [ -n "$out" ] && printf '== %s\n%s\n' "$h" "$out"; done
  ```
- old folders and keys on every machine (current nodes, the controller's
  repos and `~/old_reports` are left out):
  ```
  for h in $(python3 fleet.py hosts --include-fixed | awk '{print $1}'); do out=$(ssh -o BatchMode=yes -o ConnectTimeout=5 rubix@$h 'find ~ -maxdepth 4 \( -name localnet -o -name testnet -o -name .ipfs -o -name "*swarm.key" -o -iname "faucet*" \) -not -path "$HOME/rubix-lab/*" -not -path "$HOME/Desktop/rubix/rubix-lab/*" -not -path "$HOME/Desktop/rubix/rubixgoplatform/*" -not -path "$HOME/old_reports/*" 2>/dev/null' 2>&1); [ -n "$out" ] && printf '== %s\n%s\n' "$h" "$out"; done
  ```
Keep the old controller's reports (.103): copy them to `~/old_reports` before
deleting its old folders.

### D3. Strays on the lab key

Every node on the lab key finds the others on the LAN by itself, so any
machine still running IPFS or a node with that key joins the new network.
On 2026-10-13 a fullnode's peer list showed a node on .143 (outside the lab,
out of reach) and an old IPFS daemon on .102 port 4001. So the rebuild runs on
a **new** `prerequisite/testnetswarm.key` (2026-10-14): nothing still holding
the old key can connect, whether or not anyone can reach it. Old daemons on
lab machines are still stopped, as leftovers. A fullnode's peer list:
```
ssh rubix@192.168.1.101 'IPFS_PATH=$HOME/Desktop/rubix/rubix-lab/nodes/node0/.ipfs $HOME/Desktop/rubix/rubix-lab/nodes/node0/ipfs swarm peers'
```

**Check:** both scans print nothing, and a fullnode's peer list holds only
the lab machines you installed.

---

## Phase E — The build, the fullnodes, the faucet pair

`install-nodes.sh` copies `systems/` to each machine and runs `setup.sh` there
over SSH — no git clone needed on the machines. One machine at a time; each
asks for its sudo password once. See `systems/install/README.md`.

### E0. Build `vaishnav/temp-custom-testnet` and make it the install binary

`systems/prerequisite/rubixgoplatform` in git is an old release (v1.0.4) with
no custom-testnet code. Build the lab's branch once and put it there on the
controller, so every node starts on it:
```
cd ~/Desktop/rubix/rubixgoplatform
git fetch origin
git checkout vaishnav/temp-custom-testnet
git pull --ff-only origin vaishnav/temp-custom-testnet
make compile-linux
cp ~/Desktop/rubix/rubixgoplatform/linux/rubixgoplatform ~/Desktop/rubix/rubix-lab/systems/prerequisite/rubixgoplatform
```
Git on the controller then shows that file as modified - expected.

### E1. The fullnodes, then the bootstrap list

```
cd ~/Desktop/rubix/rubix-lab/controller
./install-nodes.sh --role fullnode
```
Then write their peer IDs into `systems/bootstrap-nodes.txt`:
```
cd ~/Desktop/rubix/rubix-lab && { grep '^#' systems/bootstrap-nodes.txt; for h in 101 102 103 104; do p=$(curl -s --max-time 5 http://192.168.1.$h:20000/rubix/v1/node/peer_id | python3 -c 'import json,sys; print(json.load(sys.stdin)["message"])' 2>/dev/null); case "$p" in 12D3Koo*) echo "/ip4/192.168.1.$h/tcp/4002/p2p/$p" ;; *) echo "ERROR: .$h gave no peer ID" >&2 ;; esac; done; } > systems/bootstrap-nodes.new && mv systems/bootstrap-nodes.new systems/bootstrap-nodes.txt && cat systems/bootstrap-nodes.txt
```
⚠️ **Commit and push `systems/bootstrap-nodes.txt` — it is empty in git.** Only
the comment header is committed; the four multiaddrs have always been filled in
here and left uncommitted, so a fresh copy of the repo installs nodes with
`testnet_bootstrap_nodes = []` and they never find the fleet (this is what
happened to .125 on 2026-12-28). While the file is empty, do **not** run
`install-nodes.sh --force` on a working machine either: `setup.sh` syncs each
`config.toml`'s bootstrap line to this file, so it would strip a good machine's
list too. Check it any time with:
```
grep -c '^/ip4/' ~/Desktop/rubix/rubix-lab/systems/bootstrap-nodes.txt    # must be 4
```
Then give the fullnodes each other and restart them:
```
cd ~/Desktop/rubix/rubix-lab/controller
./install-nodes.sh --role fullnode --force
for h in 101 102 103 104; do ./restart-nodes.sh --host 192.168.1.$h --force; done
```

**Check:** every fullnode's `config.toml` lists the other three, its log shows
`Minter allowlist: custom testnet` and `Successfully subscribed to topic: rubix_txn`.

### E2. The faucet pair

```
./install-nodes.sh --role faucet --role faucet-quorum
```

---

## Phase F — Faucet DIDs, the allowlist build, faucet tokens

### F1. Create the two faucet DIDs

```
python3 dids-to-excel.py --host 192.168.1.105
python3 dids-to-excel.py --host 192.168.1.106
```
Each prints the DID it created.

### F2. Put them in the minter allowlist

Every node checks who minted each token against `CustomNetAllowedMinters` in
the build it runs (`core/minterallowlist/mint_access_control.go`). Until this
step it names the OLD faucet DIDs, so every node would reject tokens minted by
the new ones.

On branch `vaishnav/temp-custom-testnet`, replace the two DIDs in
`CustomNetAllowedMinters` — keep `Level: 60001` and the ranges: the faucet DID
`1`–`2150000`, the faucet quorum `2150001`–`4300000`. Commit (push when you
can; `update-exec.sh` builds a local commit too). On the controller, reading
both DIDs from their nodes (the two old DIDs are the ones in the 658cb33f list):
```
cd ~/Desktop/rubix/rubix-lab/controller/test-plan/full-test
F=$(python3 -c 'import rubix_client as rc; print(rc._only_did("192.168.1.105", 20000, "faucet", 8)[0] or "")')
Q=$(python3 -c 'import rubix_client as rc; print(rc._only_did("192.168.1.106", 20000, "faucet quorum", 8)[0] or "")')
cd ~/Desktop/rubix/rubixgoplatform && [ ${#F} -eq 59 ] && [ ${#Q} -eq 59 ] && sed -i "s/bafybmib5743qlxfoho35dmnk4b4nvte6e2yqrejhgtgzkwnh5woozlpdum/$F/; s/bafybmidrq3arfhz5eigcnodusamddztsdbfln375bnw4adfvddwio4coyi/$Q/" core/minterallowlist/mint_access_control.go && grep -A3 "^var CustomNetAllowedMinters" core/minterallowlist/mint_access_control.go
git commit -m "Custom testnet allowlist: lab faucet DIDs" core/minterallowlist/mint_access_control.go
```

### F3. Deploy that build to the installed nodes, and make it the install binary

```
cd ~/Desktop/rubix/rubix-lab/controller/exec-update
./update-exec.sh vaishnav/temp-custom-testnet 192.168.1.101 192.168.1.102 192.168.1.103 192.168.1.104 192.168.1.105 192.168.1.106
cp ~/Desktop/rubix/rubixgoplatform/linux/rubixgoplatform ~/Desktop/rubix/rubix-lab/systems/prerequisite/rubixgoplatform
cd ~/Desktop/rubix/rubix-lab/controller && python3 node-versions.py --include-fixed
```
The six installed nodes show the new commit (pool rows fail until Phase G).

### F4. Mint and wire the faucet

```
cd ~/Desktop/rubix/rubix-lab/controller
nohup python3 -u faucet-setup.py > ~/faucet-setup.log 2>&1 &
tail -f ~/faucet-setup.log
```
`faucet-setup.py` mints 200,000 RBT for each DID inside its range (level
60001), both at once in batches of 5,000 — the faucet quorum as much as the
faucet, because every payout stays pledged on it until the receiver spends it.
Then it runs quorum setup on the faucet-quorum node and makes the faucet
quorum the **only** quorum on the faucet node. Each batch prints its rate, so
the first line tells you how long the rest takes. If it stops, run it again:
it continues from the next token number. Run it again too after either faucet
node restarts (quorum setup is held in memory). The lab never mints anything
else (CLAUDE.md "Funding rule").

**Check:** Phase H's smoke test starts with the faucet line
`Faucet: ... faucet holds N RBT free` — anything else is printed as the reason.

---

## Phase G — The pool

### G1. One pool machine first — the pilot

```
./install-nodes.sh --host 192.168.1.107
```

Then check, before installing the rest:

1. **Capacity.** On .107: `free -h`, `uptime`, and
   `systemctl status 'rubixgoplatform@*' --no-pager | grep -E '●|Memory'`
   (each line's memory includes that node's IPFS daemon) and
   `docker stats --no-stream`. Look again during a burst (Phase H's smoke
   test). Nine nodes must leave the machine memory to spare.
2. **One node's shutdown must not take the others' IPFS down.** The product's
   last-resort IPFS kill is `pkill -f "ipfs daemon"` / `killall -9 ipfs`
   (`core/shutdown_manager.go:280`), reached when the node's saved IPFS PID
   is stale — and an IPFS auto-restart never updates it. On .107:
   ```
   pgrep -fc "[i]pfs daemon"
   for p in $(pgrep -f "[i]pfs daemon"); do [ "$(readlink /proc/$p/cwd)" = "$HOME/Desktop/rubix/rubix-lab/nodes/node3" ] && kill "$p" && echo "killed node 3's IPFS (pid $p)"; done
   pgrep -fc "[i]pfs daemon"
   ```
   The first count is 9; after node 3 restarts its IPFS (its `log.txt` says
   when) it is 9 again. Then, on the controller:
   ```
   ./restart-nodes.sh --host 192.168.1.107 --slot 3 --force
   ssh rubix@192.168.1.107 'pgrep -fc "[i]pfs daemon"'
   ./preflight-check.sh --host 192.168.1.107
   ```
   Fewer than 9 means stopping one node killed its neighbours' IPFS - a
   product finding to report to core, and a reason to restart nodes one
   machine at a time until it is fixed.
3. **Reboot.** `ssh -t rubix@192.168.1.107 'sudo reboot'`; after ~3 minutes
   `./preflight-check.sh --host 192.168.1.107` shows `9/9` everywhere.

### G2. The rest of the pool

```
./install-nodes.sh --role pool
./preflight-check.sh --include-fixed
python3 check-nodes.py --include-fixed
```
Machines whose nodes already all answer are skipped (`--force` to re-run).

### G3. The pool's DIDs

```
python3 dids-to-excel.py
python3 check-nodes.py
```
Creates up to 988 DIDs: one at a time per node, nodes in parallel, re-reading
the node's DID list before and after every create (creating a DID cannot be
safely repeated - `core/did.go`). A node where anything looks off is stopped
and named, never retried; look at it by hand and run the tool again. It writes
`dids.xlsx` (sheet `DIDs`: one row per DID).

**Check:** `python3 check-nodes.py` ends with `DIDs : 988 held, 988 in the layout`.

---

## Phase H — Smoke test

```
cd ~/Desktop/rubix/rubix-lab/controller/test-plan/full-test
python3 smoke_test.py          # 3 quorums, 14 sender/receiver pairs, spread over machines
```

Then confirm every fullnode recorded the transactions (python3-psycopg2 is
already on the controller; psql is not):
```
for h in 101 102 103 104; do python3 -c "import psycopg2; c = psycopg2.connect(host='192.168.1.$h', port=5433, dbname='rubix', user='rubix', password='rubixpass'); cur = c.cursor(); cur.execute('SELECT count(*) FROM fullnode_transactions'); print('.$h', cur.fetchone()[0])"; done
```
Then bring up the explorer on .123 (Phase J) and confirm it shows them too —
it only records what arrives while it is running, so start it before the smoke
test if you want these transactions in it.

**Check:** the smoke test passes, all four fullnodes have rows, and the
explorer shows the transactions.

---

## Phase I — Record the baseline

The first full run on a known-good build sets the baselines every later run
is compared against:
```
python3 test_runner.py --collect-versions
```
Limits recorded on the old 31-node fleet do not carry over — e.g.
`senders: "all"` cases now run ~230 senders through one quorum.

---

## Phase J — The explorer and its UI (.123)

The explorer is a separate program from the nodes, kept on **.123**:

| | |
|---|---|
| Backend | `~/Desktop/rubix/rubix-de-explorer` — rubixchain/**rubix-de-explorer**, branch `vaishnav/temp-custom-testnet`, commit `40e36ec` |
| Binary | `explorer-server` in that folder, built 2026-10-15. **.123 has no Go**, so this prebuilt binary is the only way to run it |
| UI | `~/Desktop/rubix/rubix-de-explorer-ui` — rubixchain/rubix-de-explorer-ui, a Vite/React app |

It runs on the one machine that deliberately runs **no Rubix node**, because it
starts an IPFS daemon of its own: a node's shutdown falls through to
`killall -9 ipfs` (`core/shutdown_manager.go:280-300`) and would kill the
explorer's daemon, and whatever stops the explorer's IPFS leaves that machine's
nodes deaf (they keep answering their API, but no peer can reach them until they
are restarted).

Four facts, all confirmed from its code and its startup log:

- **It only listens live.** It subscribes to `rubix_txn`, `rubix_did` and
  `rubix_unpledge` (`database/models/constants.go` — the README's `rubix_txns`
  is wrong) and never catches up. Start it **before** anything you want it to
  show; the faucet mint publishes each genesis once.
- **No Docker.** It needs a PostgreSQL server of its own — on .123 the system
  one (`systemctl is-active postgresql`), nothing to do with the nodes'
  containers on 5433+. It reads `PG_HOST`, `PG_USER`, `PG_PASSWORD`, `PG_DB`,
  `PG_PORT` (`database/database.go`) and falls back to
  `localhost / postgres / postgres123 / explorer / 5432`. **This tree has no
  `.env`**, so those defaults are what apply. Tables it creates itself (GORM
  AutoMigrate); the `explorer` database has to exist.
- **Its IPFS is bundled and separate from the nodes'**: binary
  `ipfs/ipfs_bin/ipfs-linux`, repo `ipfs/.ipfs`, swarm on **4001**, IPFS API on
  **5001**, mDNS on, the default bootstrap nodes removed and
  `LIBP2P_FORCE_PNET=1`. Those ports do not collide with a node's (4002+i and
  5002+i). After a power cut it finds a stale `ipfs/.ipfs/repo.lock` and clears
  it itself at the next start.
- **It keeps its own copy of the minter allowlist** (`util/minter_allowlist.go`
  — commit `40e36ec` is "minter allowlist: new DIDs added for custom testnet"),
  so new faucet DIDs go in there as well as in the node build (Phase F2).

### J1. The database (PostgreSQL on .123)

The explorer keeps its own database. This is **not** one of the nodes'
`rubix-db-<N>` containers and has nothing to do with Docker: it is the system
PostgreSQL on .123, and the explorer connects to it over TCP as
`postgres / postgres123` on `localhost:5432`, database `explorer`
(`database/database.go` defaults, and this tree has no `.env` to override them).

**1. Is it there? Run at .123's own keyboard:**
```
systemctl is-active postgresql
```
**Check:** `active`. If it says `inactive` or `could not be found`, install and
enable it — once per machine:
```
sudo apt update
sudo apt install -y postgresql
sudo systemctl enable --now postgresql
systemctl is-active postgresql
```

**2. The database and the password. Run at .123's own keyboard:**
```
sudo -u postgres psql -c "\l" | grep explorer
```
**Check:** a line naming `explorer`. If there is none, create it, and set the
password the explorer expects (harmless to re-run — it just sets it again):
```
sudo -u postgres psql -c "CREATE DATABASE explorer;"
sudo -u postgres psql -c "ALTER USER postgres PASSWORD 'postgres123';"
```

**3. Prove the explorer's own connection works.** The two commands above go
through the local socket as the `postgres` system user, which always works and
therefore proves nothing about the explorer's path. This is the real check —
same host, port, user, password and database the explorer uses:
```
PGPASSWORD=postgres123 psql -h localhost -p 5432 -U postgres -d explorer -c '\dt'
```
**Check:** either `Did not find any relations.` (first ever start — the explorer
creates its own tables with GORM AutoMigrate) or a list of tables. A
`password authentication failed` means step 2's `ALTER USER` was not run; a
`could not connect` means PostgreSQL is not listening on 5432.

If the explorer later logs `Failed to connect WriteDB`, it is one of these three
— work back through them in order.

### J2. Is anything already running?

The explorer refuses to start twice: the second one cannot bind 8082 and cannot
open the IPFS repo. **Run at .123's own keyboard:**
```
pgrep -af explorer-server
ss -ltn | grep -E ':8082|:3000'
```
**Check:** nothing printed = nothing running, go on to J3. If it IS running and
you want a fresh one:
```
pkill -f explorer-server
sleep 3
pgrep -af explorer-server || echo "stopped"
```
It clears its own stale `ipfs/.ipfs/repo.lock` at the next start, so a hard kill
or a power cut needs no cleanup.

### J3. The swarm key

With an old key the explorer joins nothing and shows nothing — the key was
replaced fleet-wide on 2026-10-14. Compare the two fingerprints.

**Run at .123's own keyboard:**
```
sha256sum /home/rubix/testnetswarm.key | cut -c1-12
```
**Run on the controller:**
```
sha256sum ~/Desktop/rubix/rubix-lab/systems/prerequisite/testnetswarm.key | cut -c1-12
```
**Check:** the two strings are identical (`7ac5333ae232` on 2026-12-28). The
`config/swarm.key` and `config/testswarm.key` in the explorer's own folder are
the PUBLIC mainnet and testnet keys compiled into the build (`config/embed.go`)
— not the lab's; that is why `-swarmkey` has to be given.

### J4. Start the explorer

**Run at .123's own keyboard**, in the foreground, so the first lines are on
screen:
```
cd ~/Desktop/rubix/rubix-de-explorer
mkdir -p logs
./explorer-server -testnet -swarmkey /home/rubix/testnetswarm.key
```
Both flags are needed: `-swarmkey` joins the lab's private network, `-testnet`
sets the network filter that rejects cross-network pubsub. Leave that terminal
open — Ctrl+C stops the explorer.

To start it **over SSH from the controller** instead (it must survive the
session closing):
```
ssh rubix@192.168.1.123 'cd ~/Desktop/rubix/rubix-de-explorer && mkdir -p logs && nohup ./explorer-server -testnet -swarmkey /home/rubix/testnetswarm.key >> logs/run.out 2>&1 </dev/null & echo started'
```

**Where its logs go.** A few seconds in, the explorer redirects its own output
into a dated file `logs/explorer_<date>_<time>.log`, so the terminal running it
goes quiet and `-h` prints only a banner. **Run at .123's own keyboard** in a
second terminal:
```
cd ~/Desktop/rubix/rubix-de-explorer
tail -f logs/$(ls -t logs | head -1)
```
Those files grow large on a busy fleet (one reached 162 MB over six weeks) —
delete old ones, never the one in use.

**Check — in the log:** `Using custom swarm key (/home/rubix/testnetswarm.key)`,
`Swarm Key Loaded`, `IPFS daemon is ready`,
`Successfully subscribed to IPFS PubSub topic: rubix_txn` (and `rubix_did`,
`rubix_unpledge`), `Explorer Server listening on port :8082`.

**Check — run on the controller:**
```
curl -s http://192.168.1.123:8082/api/get-txn-count; echo
```
A count comes back (e.g. `{"all_transaction_count":460252}`), and it grows while
a test run is going.

### J5. The UI

**Run at .123's own keyboard** (`node_modules` is already there; `npm install`
only if that folder is missing):
```
cd ~/Desktop/rubix/rubix-de-explorer-ui
npm run dev -- --host 0.0.0.0
```
It serves on **port 3000**: open `http://192.168.1.123:3000`. The
`--host 0.0.0.0` makes it answer other machines; without it Vite binds localhost
only and the page opens on .123 alone. Leave that terminal open — Ctrl+C stops
the UI. (`npm run dev` is Vite's dev server, the only way this copy runs; there
is no build or service.)

⚠️ **Check which backend it points at.** `.env` holds
`VITE_API_BASE_URL_TESTNET`, and the **browser** resolves it, not the server. On
.123 it reads `http://localhost:8082`, which works only in a browser running on
.123 itself — from any other desk that address is that desk's own machine. To
open the UI from elsewhere:
```
cd ~/Desktop/rubix/rubix-de-explorer-ui
sed -i 's|VITE_API_BASE_URL_TESTNET=.*|VITE_API_BASE_URL_TESTNET=http://192.168.1.123:8082|' .env
cat .env
```
then restart `npm run dev` (Vite reads `.env` only at startup; the backend sets
`cors.Default()`, so a cross-origin GET is allowed). `VITE_API_MARKET_INFO`
points at a public market-figures URL; on an isolated lab that one call fails
and nothing else breaks.

**Check:** the page lists transactions, and they match
```
curl -s 'http://192.168.1.123:8082/api/get-latest-transactions?limit=5'
```
If the page loads but every panel is empty, it is almost always the `.env`
address above — the browser is calling its own machine, not .123.

---

## Phase K — Test runs

Before every run (the first three are the usual reasons a run is wasted):
```
cd ~/Desktop/rubix/rubix-lab/controller
python3 node-versions.py --include-fixed     # must end "Uniform" - one build on every node
./p2p-check.sh --include-fixed               # every node still holds its IPFS listener
python3 faucet-setup.py                      # re-arm the faucet quorum (its setup is in memory,
                                             # lost on any restart; it never mints twice)
python3 check-nodes.py --include-fixed       # DIDs and balances; quorums need >= 1000 RBT
```

Then the suites — all from `controller/test-plan/full-test`:
```
python3 test_runner.py                       # the master catalogue (17 cases)
python3 test_runner.py --cases basic         # basic operations at scale
python3 test_runner.py --cases issues        # one check per known Rubix issue
python3 test_runner.py --cases prs           # the last PRs' features and fixes
python3 test_runner.py --cases chain         # the non-monolithic chain checks
python3 test_runner.py --cases unpledged     # the unpledged whole token
python3 smoke_test.py                        # a quick fleet-wide transfer check
```
`--collect-versions` records each node's build in the report. Only **one run at
a time**: every runner takes `full-test/fleet-run.lock` first and refuses while
another holds it.

Results land in `reports/pdf` (the report to read), `reports/json` (the same
data plus the DB evidence) and `reports/logs`. The report explains every case
step by step — what the lab did, what Rubix must do, where it stopped and why.

The lab's own web UI — fleet view, run builder, live run, reports — is on the
controller:
```
python3 ~/Desktop/rubix/rubix-lab/controller/ui/server.py       # http://192.168.1.120:8470
```
It starts runs as its own `test_runner.py` subprocess, so a browser reload or a
UI restart never interrupts one.

---

## Shutting the fleet down, and bringing it back

Stop the nodes cleanly first, then power the machines off — never a bare power
cut, which can leave a node mid-consensus:
```
cd ~/Desktop/rubix/rubix-lab/controller
python3 shutdown-fleet.py                    # prints the plan, changes nothing
python3 shutdown-fleet.py --apply            # asks for the sudo password once
python3 shutdown-fleet.py --apply --nodes-only   # stop the nodes, leave Ubuntu running
```
It never touches the controller, leaves machines commented out of `hosts.txt`
alone, and checks the password on every machine before powering any of them off.
Phase 1 is covered by the `setup.sh` sudo grant; the power-off is not, which is
why it asks.

**Coming back: "Starting the fleet from cold", at the top of this document.**
It is by hand from the power buttons on — nothing here configures Wake-on-LAN.

---

## Routine checks

Before every test cycle, and after any reboot or power cut:
```
./preflight-check.sh --include-fixed
python3 check-nodes.py --include-fixed
```
- A node down → `./restart-nodes.sh` (restarts only nodes that are down)
- DIDs below target → `python3 dids-to-excel.py`
- CLOCK `FAIL` → `sudo timedatectl set-ntp true` on that machine

---

## Bringing a machine back, or adding one

A machine left out of the rebuild still has whatever it ran before. .142 and
.143 were not working on 2026-10-14 and still hold the old single node, which
starts at boot. On the old swarm key it cannot connect to the fleet, so
powering one on is harmless; it joins only through these steps. Written for
.142; for any other machine the steps are the same with its own address.

1. **On the machine:** Ubuntu, user `rubix`, its usual IP (A3). After an
   Ubuntu reinstall also `sudo apt install -y openssh-server` and Docker
   Engine (Phase C).
2. **Back into `hosts.txt`** (no role = pool machine), then check it is listed:
   ```
   cd ~/Desktop/rubix/rubix-lab/controller
   sed -i -E 's/^#[[:space:]]*(192\.168\.1\.142)([[:space:]].*)?$/\1/' hosts.txt
   python3 fleet.py hosts --host 192.168.1.142
   ```
   Make the same change in any other copy of `hosts.txt` you keep.
3. **SSH key** — asks the machine's login password once. The first line drops
   an old host key (an Ubuntu reinstall changes it); answer `yes` to the new one:
   ```
   ssh-keygen -R 192.168.1.142
   ssh-copy-id rubix@192.168.1.142
   ```
4. **Remove the old install** (dry run first; the second asks you to type `wipe`):
   ```
   ./wipe-node-db.sh --legacy --host 192.168.1.142
   ./wipe-node-db.sh --legacy --host 192.168.1.142 --yes
   ssh rubix@192.168.1.142 'find ~ -maxdepth 4 \( -name localnet -o -name testnet -o -name .ipfs -o -name "*swarm.key" -o -iname "faucet*" \) 2>/dev/null; docker ps -a --format "{{.Names}}  {{.Image}}  {{.Status}}"; ss -ltn | grep -E ":(20000|4001|4002) "'
   ```
   The last command must print nothing. Anything it lists is from the old
   setup: remove it on the machine and run it again.
5. **The build the fleet runs** becomes the install binary — copied from a
   running pool node, so the new machine matches whatever was deployed last:
   ```
   scp rubix@192.168.1.107:Desktop/rubix/rubix-lab/nodes/node0/rubixgoplatform ~/Desktop/rubix/rubix-lab/systems/prerequisite/rubixgoplatform
   ```
6. **Install** — asks the machine's sudo password once:
   ```
   ./install-nodes.sh --host 192.168.1.142
   ```
7. **Check:**
   ```
   ./preflight-check.sh --host 192.168.1.142
   python3 node-versions.py --host 192.168.1.142 --host 192.168.1.107
   ssh rubix@192.168.1.142 'n=$HOME/Desktop/rubix/rubix-lab/nodes/node0; sha256sum $n/.ipfs/swarm.key | cut -c1-12; grep testnet_bootstrap_nodes $n/config.toml; grep -m1 "Minter allowlist" $n/log.txt; IPFS_PATH=$n/.ipfs $n/ipfs swarm peers | head -5'
   ```
   9 of 9 nodes up; the same commit as .107; the key's first 12 characters
   equal `sha256sum ~/Desktop/rubix/rubix-lab/systems/prerequisite/testnetswarm.key` on the
   controller; the bootstrap line lists the four fullnodes;
   `Minter allowlist: custom testnet`; peers listed.
8. **DIDs** — re-run until the machine has 38:
   ```
   python3 dids-to-excel.py --host 192.168.1.142
   python3 check-nodes.py --host 192.168.1.142
   ```

Nothing else: the runner reads `hosts.txt`, finds the new nodes by itself and
funds their DIDs from the faucet as cases need them.

---

## Common problems

The first four are what goes wrong when the fleet is powered back on.

| Symptom | Likely cause |
|---|---|
| Preflight says `No route to host` / `SSH FAIL` for a whole machine, right after a power-on | Most often it is simply still booting — wait 2 minutes and re-run `./preflight-check.sh --host <ip>`. If it stays: `ping -c3 <ip>` from the controller. Ping works but SSH does not → a firewall on the machine (`sudo ufw status` at its keyboard). No ping at all → it is off, or came back on a different address (`ip -brief addr` at its keyboard); set it back to its own address rather than editing `hosts.txt`, because every other node's peer records name it. Genuinely dead → comment it out of `hosts.txt` with the date and the reason. |
| The machine's own screen shows all nine nodes up, but the controller cannot reach it | The console probes `127.0.0.1`, so it reports the nodes, not the network. Believe the controller: the row above. |
| Preflight says `9/9` units but `0/9` API, or BIN/PGSQL short | The nodes did not start. `./restart-nodes.sh --host <ip> --force`. If they still do not: `ssh rubix@<ip> 'systemctl is-enabled docker; journalctl -u rubixgoplatform@0 -n 50'` — the unit needs `docker.service`, so Docker not enabled at boot stops every node without ever reaching the binary. |
| A machine has no `nodes/` folder, no Docker, no SSH key — nothing | It was never installed, or was reinstalled. Not a start-up problem: *Bringing a machine back, or adding one*, below. |
| The node console is not on a machine's screen | Its autostart entry only fires **at login**, so a session that was already open when the lab was installed never gets it. Run `~/Desktop/rubix/rubix-lab/systems/console/rubix-console.sh` in any terminal there, or log out and back in. An idle fleet writes no log lines, so a still screen is normal — press `s` for the status table. |
| `failed to load listeners: no sockets found via socket activation` | `docker.socket` was stopped. See the box in Phase C. |
| `Start request repeated too quickly` | systemd rate-limited the unit. `sudo systemctl reset-failed <unit>` first, then fix the cause. |
| `setup.sh` refuses: old container `node`, or a port "already taken by container" | An old install is still there — Phase D. |
| A node will not start after a restart: its swarm, IPFS or Postgres port is "already in use" | Another node's peer-port pool holds it — the cost of the 100 spacing, see `systems/node-layout.txt`. `ss -ltnp | grep <port>` names the holder; restart the node that is down. |
| Several nodes on one machine lose IPFS when one node is stopped | The product's last-resort `pkill -f "ipfs daemon"` (Phase G1 check 2). `./restart-nodes.sh --host <ip>`; report it. |
| Unknown peers in a fullnode's peer list | A machine still running IPFS or a node on the lab key — Phase D3. |
| Transfers refused with `invalid epoch` | Clocks differ — the product allows no difference (`core/consensus/checks.go:61`). Preflight's CLOCK column. |
| Every faucet transfer refused naming the minter allowlist | That node runs a build without the new faucet DIDs — `node-versions.py --include-fixed`, then Phase F3. |
| Works on the machine, not from the controller | Firewall on the machine, or network client isolation. `setup.sh` opens the ports only when `ufw` is active. |
| Nodes not starting after reboot | Docker not enabled at boot (Phase C), or a unit not enabled — preflight shows which. |
| Transfers fail with pledge errors | Quorum out of funds — top up; the run is invalid. |
| Node cannot find peers | Wrong swarm key or bootstrap list — compare `config.toml` with another machine's, and `systems/bootstrap-nodes.txt`. |
| Transfers fail on a machine that was down | DID announcements made while it was offline never reached it. The test runner announces every DID at the start of each run; for a hand test, register the DIDs involved again (`POST /rubix/v1/dids/<did>/register`, then sign). |

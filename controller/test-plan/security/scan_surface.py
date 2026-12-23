#!/usr/bin/env python3
"""
scan_surface.py - what a Rubix node on a lab machine exposes to the rest of the
network. READ-ONLY: it changes no firewall, no config and no node. Run it from
the controller.

Why from another machine. A node's console and the controller both reach a node
over paths that are allowed by design, so neither shows what an ORDINARY host on
the office network can reach. This script therefore probes each target machine
FROM another lab machine (over SSH), and - for comparison - from the controller
as well. The difference between the two columns is the answer to "who can reach
this node".

What it probes, per target machine, for every node the layout gives it:

    swarm      4002 + node_index     the only port a PEER needs (libp2p)
    API       20000 + node_index     clients: the controller drives tests here
    send      21000 + node_index
    receive   22000 + 1000*index     (uint16, so a large index wraps)
    listener  receive + 10           the node's own p2p listener - 127.0.0.1 only
                                     (core/core.go:238), so it MUST read closed
    IPFS API   5002 + node_index     local control of the node's IPFS daemon
    gateway    8081 + node_index
    Postgres   5433 + node_index     published by Docker, which bypasses ufw

plus the usual service ports (22, 80, 443, 3000, 5432, 8080). With --all-ports
it sweeps all 65,535 instead, which takes a few minutes per machine.

For a port that answers it makes ONE safe read - nothing is written, nothing is
exploited, nothing is flooded:

    GET  /rubix/v1/node/peer_id   is this a Rubix API, and does it answer?
    GET  /rubix/v1/dids           does it list DIDs with no authentication?
    POST /api/v0/id               is this an IPFS API, open to this host?
    Postgres SSLRequest           does this port speak Postgres? (no login)

Whether the known database password still works is checked separately, from the
controller (which is allowed in anyway), so the report can say both "a stranger
can reach the database port" and "these credentials open it" without ever
sending credentials from the probing machine.

    python3 scan_surface.py                       # 3 pool machines, probed from another
    python3 scan_surface.py --host 192.168.1.108  # one machine
    python3 scan_surface.py --all --include-fixed # every machine with nodes
    python3 scan_surface.py --host 192.168.1.108 --all-ports

The reading goes to reports/json/security-surface_<time>.json. Stage 2
(port_necessity.py) uses it to decide which ports are worth closing.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONTROLLER = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(CONTROLLER, ".."))
sys.path.insert(0, CONTROLLER)

import fleet as fleet_inventory      # noqa: E402

SSH_USER = "rubix"
SSH_TIMEOUT = 420               # seconds one machine's whole sweep may take
CONNECT_TIMEOUT = 0.4           # seconds a single TCP connect attempt waits
WORKERS = 200                   # parallel connect attempts on the probing machine
COMMON_PORTS = (22, 80, 443, 3000, 5432, 8080)

# What each kind of port is for, and who legitimately needs to reach it. This is
# the EXPECTATION the scan is measured against; Stage 2 tests it for real.
NEEDED_BY = {
    "swarm": "peers - every other node (libp2p)",
    "API": "clients only - the controller",
    "Postgres": "the controller only - the lab's database checks",
    "send": "nobody outside the machine",
    "receive": "nobody outside the machine",
    "listener": "nobody - it is bound to 127.0.0.1",
    "IPFS API": "nobody outside the machine",
    "gateway": "nobody outside the machine",
    "service": "-",
}


def node_ports(node):
    """{port: (kind, label)} for one node, as the product derives them
    (core/config/config.go:141-152, constants/ipfs.go). Ports are uint16, so a
    large node_index wraps - the lab's indexes are 0, 100 ... 800."""
    i = node["index"]
    receive = (22000 + 1000 * i) % 65536
    out = {}
    for port, kind in ((node["swarm_port"], "swarm"),
                       (node["api_port"], "API"),
                       (21000 + i, "send"),
                       (receive, "receive"),
                       ((receive + 10) % 65536, "listener"),
                       (5002 + i, "IPFS API"),
                       (8081 + i, "gateway"),
                       (node["db_port"], "Postgres")):
        if 0 < port <= 65535:
            out[port] = (kind, "node {} {}".format(node["slot"], kind))
    return out


def candidates(nodes):
    """{port: (kind, label)} for every node on one machine, plus common ports."""
    out = {}
    for n in nodes:
        for port, what in node_ports(n).items():
            out.setdefault(port, what)
    for port in COMMON_PORTS:
        out.setdefault(port, ("service", "service port"))
    return out


# ---------------------------------------------------------------------------
# The prober: pure stdlib, runs on whichever machine is doing the looking
# ---------------------------------------------------------------------------

PROBE = r'''
import json, socket, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor

JOB = json.loads(%s)
TARGET, PORTS, TIMEOUT, WORKERS = JOB["target"], JOB["ports"], JOB["timeout"], JOB["workers"]


def reachable(port):
    s = socket.socket()
    s.settimeout(TIMEOUT)
    try:
        s.connect((TARGET, port))
        return port
    except Exception:
        return None
    finally:
        try:
            s.close()
        except Exception:
            pass


def http(url, post=False):
    """One safe read. Returns the parsed body, or None."""
    try:
        req = urllib.request.Request(url, data=b"" if post else None)
        with urllib.request.urlopen(req, timeout=3) as r:
            body = r.read(20000)
        return json.loads(body or b"null")
    except Exception:
        return None


def tcp_identity(port):
    """What a plain TCP port is, from one connection. Nothing is sent until the
    port has had its chance to speak first: SSH announces itself unprompted
    ("SSH-2.0-..."), Postgres stays silent and answers an SSLRequest with a
    single 'S' or 'N'. No login, no credentials, no query - the protocol only.
    Reading the greeting first is what keeps SSH's banner, whose first byte is
    'S', from being read as Postgres' 'S'."""
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect((TARGET, port))
        s.settimeout(1.5)
        try:
            hello = s.recv(64)
        except socket.timeout:
            hello = b""
        if hello:
            if hello.startswith(b"SSH-"):
                return "ssh"
            return ""          # it spoke first, so it is not Postgres
        s.settimeout(3)
        s.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")
        return "postgres" if s.recv(1) in (b"S", b"N") else ""
    except Exception:
        return ""
    finally:
        try:
            s.close()
        except Exception:
            pass


def identify(port):
    out = {"port": port, "answered": []}
    base = "http://%%s:%%d" %% (TARGET, port)
    peer = http(base + "/rubix/v1/node/peer_id")
    if isinstance(peer, dict) and (peer.get("message") or peer.get("status") is not None):
        out["answered"].append("rubix-api")
        out["peer_id"] = str(peer.get("message") or "")[:80]
        dids = http(base + "/rubix/v1/dids")
        if isinstance(dids, dict) and isinstance(dids.get("result"), list):
            out["answered"].append("dids-without-auth")
            out["dids"] = len(dids["result"])
    ipfs = http(base + "/api/v0/id", post=True)
    if isinstance(ipfs, dict) and ipfs.get("ID"):
        out["answered"].append("ipfs-api")
        out["ipfs_id"] = str(ipfs["ID"])[:80]
    plain = tcp_identity(port)
    if plain:
        out["answered"].append(plain)
    return out


with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    open_ports = sorted(p for p in ex.map(reachable, PORTS) if p)
found = []
if open_ports:
    with ThreadPoolExecutor(max_workers=min(32, len(open_ports))) as ex:
        found = list(ex.map(identify, open_ports))
print("RUBIX-SCAN " + json.dumps({"open": open_ports, "found": found}))
'''


def _probe_script(target, ports):
    job = json.dumps({"target": target, "ports": sorted(ports),
                      "timeout": CONNECT_TIMEOUT, "workers": WORKERS})
    return PROBE % (repr(job),)


def probe_from(machine, target, ports):
    """Run the prober on `machine` against `target`. machine None = here (the
    controller). Returns ({port: result}, [open ports], why it failed)."""
    script = _probe_script(target, ports)
    try:
        if machine is None:
            p = subprocess.run([sys.executable, "-"], input=script, capture_output=True,
                               text=True, timeout=SSH_TIMEOUT)
        else:
            p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                "{}@{}".format(SSH_USER, machine), "python3", "-"],
                               input=script, capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {}, [], "the probe did not finish within {}s".format(SSH_TIMEOUT)
    except Exception as e:
        return {}, [], "{}: {}".format(type(e).__name__, e)
    line = next((l for l in (p.stdout or "").splitlines() if l.startswith("RUBIX-SCAN ")), "")
    if not line:
        why = (p.stderr or p.stdout or "").strip().splitlines()
        return {}, [], (why[-1][:160] if why else "the probe printed nothing")
    got = json.loads(line[len("RUBIX-SCAN "):])
    return dict((f["port"], f) for f in got["found"]), got["open"], ""


# ---------------------------------------------------------------------------
# The database credential check - from the controller, which is allowed in
# ---------------------------------------------------------------------------

def credentials_work(machine, port):
    """True if the lab's standard database password opens this node's Postgres.
    Run from the controller only: it shows the credentials are live, while the
    probing machine's SSLRequest shows a stranger can reach the port."""
    try:
        import psycopg2
    except ImportError:
        return None
    try:
        conn = psycopg2.connect(host=machine, port=port, dbname="rubix", user="rubix",
                                password="rubixpass", connect_timeout=5)
        conn.close()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

_SSH_OK = {}


def _ssh_works(machine):
    """Can the controller reach this machine over SSH at all. Cached: .107 and
    .141 are off the network (2026-12-22) and are the first pool machines in
    hosts.txt, so picking a prober without checking would fail every scan."""
    if machine not in _SSH_OK:
        try:
            p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                                "{}@{}".format(SSH_USER, machine), "command -v python3"],
                               capture_output=True, text=True, timeout=20)
            _SSH_OK[machine] = p.returncode == 0 and bool((p.stdout or "").strip())
        except Exception:
            _SSH_OK[machine] = False
    return _SSH_OK[machine]


def pick_prober(machine, pool_machines):
    """A lab machine that is not the target and that the controller can reach:
    an ordinary host on the office network, with python3 to probe from."""
    for m in pool_machines:
        if m != machine and _ssh_works(m):
            return m
    return None


def describe(found):
    names = {"rubix-api": "Rubix API answers", "dids-without-auth": "lists DIDs with NO auth",
             "ipfs-api": "IPFS API answers", "postgres": "speaks Postgres",
             "ssh": "SSH offers a login"}
    bits = [names.get(a, a) for a in found.get("answered", [])]
    if found.get("dids") is not None:
        bits = [b if "NO auth" not in b else "{} ({} DID(s))".format(b, found["dids"]) for b in bits]
    return ", ".join(bits) or "open, did not identify itself"


def scan_machine(entry, nodes, prober, all_ports):
    ports = candidates(nodes)
    sweep = range(1, 65536) if all_ports else sorted(ports)
    out = {"machine": entry["host"], "role": entry["role"] or "pool", "nodes": len(nodes),
           "prober": prober, "all_ports": bool(all_ports)}
    print("\n== {} ({}, {} node(s)) ==".format(entry["host"], out["role"], len(nodes)))
    if prober:
        print("   probed from {} - an ordinary machine on the office network".format(prober))
    else:
        print("   WARNING: no other lab machine available to probe from; the controller's view only")
    far, far_open, why = ({}, [], "no other machine") if not prober else probe_from(prober, entry["host"], sweep)
    if why:
        print("   could not probe from {}: {}".format(prober or "-", why))
        out["error_from_network"] = why
    near, near_open, why_near = probe_from(None, entry["host"], sweep)
    if why_near:
        print("   could not probe from the controller: {}".format(why_near))
        out["error_from_controller"] = why_near
    seen = sorted(set(far_open) | set(near_open))
    rows = []
    for port in seen:
        kind, label = ports.get(port, ("unknown", "not a node port"))
        row = {"port": port, "kind": kind, "what": label,
               "from_network": port in far_open, "from_controller": port in near_open,
               "answered": (far.get(port) or near.get(port) or {}).get("answered", []),
               "needed_by": NEEDED_BY.get(kind, "-")}
        if kind == "Postgres" and port in near_open:
            row["lab_password_works"] = credentials_work(entry["host"], port)
        rows.append(row)
    out["ports"] = rows
    closed = [p for p in ports if p not in seen]
    out["not_reachable"] = sorted(closed)

    print("   {} of {} probed port(s) answered{}".format(
        len(seen), len(list(sweep)) if all_ports else len(ports),
        "" if not all_ports else " (full 1-65535 sweep)"))
    print("   {:<7} {:<18} {:<9} {:<9} {}".format("PORT", "WHAT", "NETWORK", "CONTROLLER", "WHAT ANSWERED"))
    for row in rows:
        found = far.get(row["port"]) or near.get(row["port"]) or {}
        extra = describe(found)
        if row.get("lab_password_works"):
            extra += "; the lab's standard password opens it"
        print("   {:<7} {:<18} {:<9} {:<9} {}".format(
            row["port"], row["what"][:18], "open" if row["from_network"] else "-",
            "open" if row["from_controller"] else "-", extra))
    return out


def summarise(results):
    print("\n" + "=" * 78)
    print("What an ordinary machine on the office network can reach")
    print("=" * 78)
    for r in results:
        by_kind = {}
        for row in r["ports"]:
            if row["from_network"]:
                by_kind.setdefault(row["kind"], 0)
                by_kind[row["kind"]] += 1
        if not by_kind:
            print("  {:<16} nothing reachable".format(r["machine"]))
            continue
        print("  {:<16} {}".format(r["machine"], ", ".join(
            "{} x {}".format(n, k) for k, n in sorted(by_kind.items(), key=lambda x: -x[1]))))
    exposed = {}
    for r in results:
        for row in r["ports"]:
            if row["from_network"] and row["kind"] not in ("swarm", "service"):
                exposed.setdefault(row["kind"], set()).add(r["machine"])
    print()
    if exposed:
        print("  Reachable from the network although no peer needs it:")
        for kind, machines in sorted(exposed.items()):
            print("    {:<10} on {} machine(s) - needed by: {}".format(
                kind, len(machines), NEEDED_BY.get(kind, "-")))
        print("  Stage 2 (port_necessity.py) closes these one group at a time and")
        print("  runs a real transfer, to show which of them a node truly needs.")
    else:
        print("  Only the swarm port is reachable from the network - nothing to pare back.")
    listener = [r["machine"] for r in results
                for row in r["ports"] if row["kind"] == "listener" and row["from_network"]]
    if listener:
        print("\n  UNEXPECTED: a node's own p2p listener answered from the network on {}. "
              "It is bound to 127.0.0.1 in the product (core/core.go:238), so this needs "
              "a closer look.".format(", ".join(sorted(set(listener)))))


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="", metavar="IP", help="just this machine")
    p.add_argument("--all", action="store_true", help="every selected machine, not a sample of 3")
    p.add_argument("--include-fixed", action="store_true",
                   help="also the fullnode and faucet machines")
    p.add_argument("--all-ports", action="store_true",
                   help="sweep all 65,535 ports instead of the node's own (slower)")
    p.add_argument("--hosts", default=fleet_inventory.HOSTS_PATH, metavar="FILE")
    args = p.parse_args()

    hosts = fleet_inventory.load_hosts(args.hosts)
    layout = fleet_inventory.load_layout()
    chosen = fleet_inventory.select(hosts, args.include_fixed, args.host or None)
    chosen = [h for h in chosen if h["role"] not in fleet_inventory.NO_NODE_ROLES]
    if not chosen:
        sys.exit("ERROR: no machine with nodes selected.")
    pool = [h["host"] for h in hosts if h["role"] == ""]
    if not args.host and not args.all:
        chosen = chosen[:3]
        print("Sampling {} machine(s); --all does every one.".format(len(chosen)))

    print("READ-ONLY: no firewall, config or node is changed.")
    results = []
    for entry in chosen:
        nodes = fleet_inventory.nodes_of(entry, layout)
        if not nodes:
            continue
        results.append(scan_machine(entry, nodes, pick_prober(entry["host"], pool), args.all_ports))
    if not results:
        sys.exit("ERROR: nothing was scanned.")
    summarise(results)

    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    out_dir = os.path.join(REPO, "reports", "json")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "security-surface_{}.json".format(stamp))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": stamp, "machines": results}, fh, indent=2, sort_keys=True)
    print("\nReading written to {}".format(path))


if __name__ == "__main__":
    main()

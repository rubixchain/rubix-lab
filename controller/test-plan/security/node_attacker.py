#!/usr/bin/env python3
"""
node_attacker.py - run this ON ONE LAB MACHINE (or a VM on one) to see what
another host on the network can reach of the Rubix nodes.

READ-ONLY: it changes no firewall, no config and no node. For every port that
answers it makes ONE safe read - node/peer_id, dids (does it list them with no
authentication?), the IPFS id call, and for Postgres a protocol handshake that
sends NO credentials. Nothing is written, exploited or flooded.

SANDBOXED IN THE LAB. It sends packets to the lab machines named in --targets
and to nothing else: no other office system, no router, no public address, no
multicast, no broadcast (user, 2026-12-24: "all these test should be within the
lab fleet systems only ... no other system in the network should receive any
ping or packet from our test"). A target outside 192.168.1.0/24 is refused and
there is deliberately no option to widen it. It therefore cannot answer whether
a node is reachable from the internet - that question is out of scope here, and
belongs to whoever runs the office network.

The prober has no standing of its own: it needs no SSH key, no credentials and
no entry in hosts.txt, which is the point - a node applies no source-address
check, so an unknown host on the network sees exactly what any stranger would.

Copy it to one machine and run it there - nothing is installed:

    scp ~/Desktop/rubix/rubix-lab/controller/test-plan/security/node_attacker.py \
        rubix@192.168.1.110:
    ssh rubix@192.168.1.110 'python3 node_attacker.py --targets 192.168.1.108'

    python3 node_attacker.py --targets 192.168.1.108,192.168.1.110
    python3 node_attacker.py --targets 192.168.1.108 --all-ports
    python3 node_attacker.py --targets 192.168.1.108 --out reading.json
"""

import argparse
import json
import socket
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# The lab's node_index values (systems/node-layout.txt) and the ports the
# product derives from each (core/config/config.go:141-152, constants/ipfs.go).
INDEXES = (0, 100, 200, 300, 400, 500, 600, 700, 800)
KINDS = (("swarm", 4002), ("API", 20000), ("send", 21000),
         ("IPFS API", 5002), ("gateway", 8081), ("Postgres", 5433))
COMMON = (22, 80, 443, 3000, 5432, 8080)

# Who legitimately needs to reach each kind of port.
NEEDED_BY = {
    "swarm": "peers - every other node (libp2p)",
    "API": "clients only - the controller",
    "Postgres": "the controller only - the lab's database checks",
    "send": "nobody outside the machine",
    "IPFS API": "nobody outside the machine",
    "gateway": "nobody outside the machine",
    "service port": "-",
}

CONNECT_TIMEOUT = 0.4
WORKERS = 200

# Only lab machines may be probed, with no way to override. The lab's own nodes
# are the only thing this kit has any standing to touch: everything else on the
# office network belongs to someone else (user, 2026-12-22: "in office public IP
# there are a lot of systems running and if the attack made any issue it's a big
# problem"; 2026-12-24: "no other system in the network should receive any ping
# or packet from our test. It should be a sandboxed one inside lab").
LAB_PREFIX = "192.168.1."


def candidates():
    out = {}
    for i in INDEXES:
        for kind, base in KINDS:
            port = base + i
            if 0 < port <= 65535:
                out.setdefault(port, (kind, "{} of the node at index {}".format(kind, i)))
    # receive (uint16, so a large index wraps) and the node's own p2p listener,
    # which is bound to 127.0.0.1 (core/core.go:238) and must read closed.
    for i in INDEXES:
        receive = (22000 + 1000 * i) % 65536
        if receive:
            out.setdefault(receive, ("receive", "receive port of the node at index {}".format(i)))
        listener = (receive + 10) % 65536
        if listener:
            out.setdefault(listener, ("listener", "p2p listener of the node at index {} "
                                                  "(127.0.0.1 only)".format(i)))
    for port in COMMON:
        out.setdefault(port, ("service port", "service port"))
    return out


# ---------------------------------------------------------------------------
# Probing a target
# ---------------------------------------------------------------------------

def reachable(target, port, timeout=CONNECT_TIMEOUT):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((target, port))
        return port
    except Exception:
        return None
    finally:
        try:
            s.close()
        except Exception:
            pass


def http(url, post=False, timeout=3):
    try:
        req = urllib.request.Request(url, data=b"" if post else None)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read(20000) or b"null")
    except Exception:
        return None


def speaks_postgres(target, port):
    """Postgres answers an SSLRequest with one byte, 'S' or 'N'. No login and no
    credentials are sent: this only identifies the protocol."""
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect((target, port))
        s.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")
        return s.recv(1) in (b"S", b"N")
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def identify(target, port):
    """One safe read per open port. `identity` is what pins a node down, so a
    answer identifies the node behind it."""
    answered, identity = [], ""
    base = "http://{}:{}".format(target, port)
    peer = http(base + "/rubix/v1/node/peer_id")
    if isinstance(peer, dict) and (peer.get("message") or peer.get("status") is not None):
        answered.append("a Rubix API answers")
        identity = str(peer.get("message") or "")[:80]
        dids = http(base + "/rubix/v1/dids")
        if isinstance(dids, dict) and isinstance(dids.get("result"), list):
            answered.append("it lists {} DID(s) with NO authentication".format(len(dids["result"])))
    ipfs = http(base + "/api/v0/id", post=True)
    if isinstance(ipfs, dict) and ipfs.get("ID"):
        answered.append("an IPFS API answers")
        identity = identity or str(ipfs["ID"])[:80]
    if speaks_postgres(target, port):
        answered.append("it speaks Postgres")
    return {"port": port, "answered": answered, "identity": identity}


def probe(target, ports):
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        found = sorted(p for p in ex.map(lambda p: reachable(target, p), ports) if p)
    if not found:
        return {}
    with ThreadPoolExecutor(max_workers=min(32, len(found))) as ex:
        return dict((r["port"], r) for r in ex.map(lambda p: identify(target, p), found))


def my_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.1.1", 1))
        return s.getsockname()[0]
    except Exception:
        return ""
    finally:
        s.close()


def network_mode(ip):
    """Whether this machine is really ON the lab network, or behind something.

    It matters most in a VM. Bridged, the VM takes its own 192.168.1.x and is a
    host like any other - which is what an attacker is. Behind NAT (every
    hypervisor's default) its probes still REACH the nodes, but they arrive
    carrying the HOST's address, so the targets never see the VM at all: any
    rule written per source address judges the host instead. Host-only reaches
    no node.

    Returns (ok, one line saying what was found)."""
    if not ip:
        return False, ("this machine has no route to the lab network at all - "
                       "nothing here can reach a node")
    if ip.startswith(LAB_PREFIX):
        return True, "on the lab network as {} - a host like any other".format(ip)
    return False, (
        "NOT on the lab network: this machine is {}, the nodes are on {}0/24.\n"
        "  In a VM that means NAT or host-only, not bridged. Probes may still\n"
        "  reach the nodes, but they arrive carrying the HOST's address, so what\n"
        "  the nodes see is the host and not this machine.\n"
        "  Set the VM's adapter to BRIDGED and run it again.".format(ip, LAB_PREFIX))


def report_targets(targets, ports, all_ports):
    sweep = list(range(1, 65536)) if all_ports else sorted(ports)
    results = {}
    for target in targets:
        print("\n== {} - probed from this machine ({}) ==".format(target, my_ip() or "this host"))
        found = probe(target, sweep)
        results[target] = found
        if not found:
            print("   nothing answered on {} port(s).".format(len(sweep)))
            continue
        print("   {} of {} probed port(s) answered".format(len(found), len(sweep)))
        print("   {:<7} {:<40} {}".format("PORT", "WHAT IT IS", "WHAT ANSWERED"))
        for port in sorted(found):
            kind, what = ports.get(port, ("unknown", "not a lab node port"))
            print("   {:<7} {:<40} {}".format(
                port, what[:40], "; ".join(found[port]["answered"]) or "open, silent"))
        spare = sorted(set(ports[p][0] for p in found if p in ports
                           and ports[p][0] not in ("swarm", "service port")))
        if spare:
            print("   reachable although no peer needs it: {}".format(", ".join(spare)))
        listener = [p for p in found if p in ports and ports[p][0] == "listener"]
        if listener:
            print("   UNEXPECTED: a node's own p2p listener answered ({}). It is bound to "
                  "127.0.0.1 in the product, so this needs a closer look.".format(
                      ", ".join(str(p) for p in listener)))
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--targets", default="", metavar="IP[,IP...]",
                   help="the lab machines to probe from here")
    p.add_argument("--all-ports", action="store_true",
                   help="sweep all 65,535 ports of the named lab machines instead of "
                        "their nodes' own (slower)")
    p.add_argument("--out", default="", metavar="FILE", help="write the reading as JSON")
    args = p.parse_args()

    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if not targets:
        sys.exit("ERROR: pass --targets 192.168.1.108[,...] - the lab machines to probe.")

    # Lab machines only, with no way to override. Everything this kit does stays
    # inside the fleet (user, 2026-12-24: "all these test should be within the
    # lab fleet systems only ... no other system in the network should receive
    # any ping or packet from our test").
    stray = [t for t in targets if not t.startswith(LAB_PREFIX)]
    if stray:
        sys.exit("ERROR: {} is not a lab machine ({}0/24).\n"
                 "       This kit probes the lab's own nodes and nothing else - no office\n"
                 "       system, no router, no public address receives a single packet\n"
                 "       from it. There is deliberately no option to widen that."
                 .format(", ".join(stray), LAB_PREFIX))

    ports = candidates()
    print("READ-ONLY: no firewall, no config and no node is changed.")
    here = my_ip()
    bridged, how = network_mode(here)
    print("Running {}".format(how))
    if not bridged:
        print("  ** The reading below is not what a host on the lab network sees. **")
    print("Touches: {} - nothing else on the network".format(", ".join(targets)))

    lan = report_targets(targets, ports, args.all_ports)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"from": here,
                       "lan": dict((t, list(v.values())) for t, v in lan.items())},
                      fh, indent=2, sort_keys=True)
        print("\nReading written to {}".format(args.out))


if __name__ == "__main__":
    main()

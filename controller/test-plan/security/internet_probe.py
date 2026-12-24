#!/usr/bin/env python3
"""
internet_probe.py - can a Rubix node be reached from OUTSIDE the office network.
READ-ONLY: it changes nothing, writes nothing to any node, and makes one safe
read per port that answers.

Run this ON A MACHINE THAT IS NOT ON THE OFFICE NETWORK - a laptop on a phone
hotspot, or any connection outside the office - against the office's public
address. Nothing on the lab network can answer this question, because every lab
machine and the controller are already inside.

    python3 internet_probe.py 203.0.113.45

This file is deliberately self-contained: stdlib only, no repo imports, so it
can be copied to any laptop on its own.

    The office's public address, from the controller:   curl -s ifconfig.me
    Agree the probe with whoever runs the office network first. It is a
    connectivity check of your own addresses, but an outside scan of a company
    address should not be a surprise to them.

What it looks for, for the lab's nine node_index values (0, 100 ... 800):

    swarm      4002 + node_index     libp2p
    API       20000 + node_index     the Rubix API - reads need no authentication
    Postgres   5433 + node_index     Docker publishes it, bypassing ufw
    IPFS API   5002 + node_index     local control of the node's IPFS daemon
    gateway    8081 + node_index
    send      21000 + node_index

plus 22, 80, 443, 3000, 5432, 8080.

Anything reachable here is reachable from the whole internet. Expected result:
NOTHING answers, because the office router forwards no port to these machines.
Each answer is a finding to take to whoever runs the network.
"""

import argparse
import json
import socket
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

INDEXES = (0, 100, 200, 300, 400, 500, 600, 700, 800)
COMMON = (22, 80, 443, 3000, 5432, 8080)
CONNECT_TIMEOUT = 2.0       # generous: an internet path is slower than a LAN

# Deliberately gentle. This probe arrives at the office's own router, which
# every other system in the building shares: a burst of connections can fill a
# small router's NAT/conntrack table, and THAT - not anything the probe reads -
# is the one way an outside probe could disturb the office network. A handful
# of ports at four at a time is nothing; 65,535 at a hundred at a time is a
# port scan, so --all-ports has to be asked for twice (see --sweep-anyway).
WORKERS = 4
PACE = 0.05                 # seconds between connection attempts

KINDS = (("swarm", 4002), ("API", 20000), ("send", 21000),
         ("IPFS API", 5002), ("gateway", 8081), ("Postgres", 5433))


def candidates():
    """{port: what it is} for every node the lab layout defines."""
    out = {}
    for i in INDEXES:
        for kind, base in KINDS:
            port = base + i
            if 0 < port <= 65535:
                out.setdefault(port, "{} of the node at index {}".format(kind, i))
    for port in COMMON:
        out.setdefault(port, "service port")
    return out


def reachable(target, port, timeout):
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


def http(url, post=False):
    try:
        req = urllib.request.Request(url, data=b"" if post else None)
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read(20000) or b"null")
    except Exception:
        return None


def speaks_postgres(target, port):
    """Postgres answers an SSLRequest with one byte, 'S' or 'N'. No login and no
    credentials are sent - this only identifies the protocol."""
    s = socket.socket()
    s.settimeout(5)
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
    """One safe read per open port: nothing is written or exploited."""
    answered, detail = [], {}
    base = "http://{}:{}".format(target, port)
    peer = http(base + "/rubix/v1/node/peer_id")
    if isinstance(peer, dict) and (peer.get("message") or peer.get("status") is not None):
        answered.append("a Rubix API answers")
        detail["peer_id"] = str(peer.get("message") or "")[:80]
        dids = http(base + "/rubix/v1/dids")
        if isinstance(dids, dict) and isinstance(dids.get("result"), list):
            answered.append("it lists {} DID(s) with no authentication".format(len(dids["result"])))
            detail["dids"] = len(dids["result"])
    ipfs = http(base + "/api/v0/id", post=True)
    if isinstance(ipfs, dict) and ipfs.get("ID"):
        answered.append("an IPFS API answers")
        detail["ipfs_id"] = str(ipfs["ID"])[:80]
    if speaks_postgres(target, port):
        answered.append("it speaks Postgres")
    return answered, detail


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", help="the office's public address (IP or hostname)")
    p.add_argument("--all-ports", action="store_true",
                   help="sweep all 65,535 ports instead of the node's own. This is a "
                        "port scan of a company address: it needs --sweep-anyway too, "
                        "and the agreement of whoever runs the network.")
    p.add_argument("--sweep-anyway", action="store_true",
                   help="confirm --all-ports, having read why it is gated")
    p.add_argument("--timeout", type=float, default=CONNECT_TIMEOUT,
                   help="seconds to wait for each connection (default %(default)s)")
    p.add_argument("--workers", type=int, default=WORKERS,
                   help="connections in flight at once (default %(default)s, kept low "
                        "so the office router's state table is never stressed)")
    p.add_argument("--pace", type=float, default=PACE,
                   help="seconds between connection attempts (default %(default)s)")
    p.add_argument("--out", default="", metavar="FILE", help="also write the reading as JSON")
    args = p.parse_args()

    if args.all_ports and not args.sweep_anyway:
        sys.exit(
            "REFUSED: --all-ports opens 65,535 connections to a company address.\n"
            "  Nothing it READS can corrupt anything - it makes one safe read per open\n"
            "  port and never writes - but that many connections can fill a small\n"
            "  router's NAT table, which would slow the whole office's internet, and it\n"
            "  will look like a port scan to any monitoring the ISP or the office runs.\n"
            "  The node ports alone (the default) answer the question. If you still want\n"
            "  the sweep, agree it with whoever runs the network and add --sweep-anyway.")

    ports = candidates()
    sweep = list(range(1, 65536)) if args.all_ports else sorted(ports)
    workers = max(1, min(args.workers, len(sweep)))
    print("Probing {} on {} port(s), {} at a time. READ-ONLY - nothing is changed.".format(
        args.target, len(sweep), workers))
    print("Run this from OUTSIDE the office network, or every port will look open.\n")

    def gentle(port):
        if args.pace > 0:
            time.sleep(args.pace)
        return reachable(args.target, port, args.timeout)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        found = sorted(x for x in ex.map(gentle, sweep) if x)

    rows = []
    for port in found:
        answered, detail = identify(args.target, port)
        rows.append({"port": port, "what": ports.get(port, "not a lab node port"),
                     "answered": answered, "detail": detail})

    if not found:
        print("Nothing answered. No lab port is reachable from this network - the")
        print("expected result: the office router forwards none of these ports.")
    else:
        print("REACHABLE FROM OUTSIDE THE OFFICE NETWORK - every line is a finding:")
        print("  {:<7} {:<34} {}".format("PORT", "WHAT IT SHOULD BE", "WHAT ANSWERED"))
        for row in rows:
            print("  {:<7} {:<34} {}".format(
                row["port"], row["what"][:34], "; ".join(row["answered"]) or "open, silent"))
        print("\n{} port(s) open to the internet. Take this to whoever runs the office".format(
            len(found)))
        print("network: a Rubix API needs no authentication to read, and the node")
        print("databases use one shared password.")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"target": args.target, "open": found, "ports": rows}, fh,
                      indent=2, sort_keys=True)
        print("\nReading written to {}".format(args.out))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

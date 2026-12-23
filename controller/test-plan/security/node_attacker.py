#!/usr/bin/env python3
"""
node_attacker.py - run this ON ONE LAB MACHINE to see what a machine on the
office network, and what the internet, can reach of the Rubix nodes.
READ-ONLY: it changes no firewall, no router setting and no node, and it only
ever reads.

Copy it to one machine and run it there - no external system is needed:

    scp ~/Desktop/rubix/rubix-lab/controller/test-plan/security/node_attacker.py \
        rubix@192.168.1.110:
    ssh rubix@192.168.1.110 'python3 node_attacker.py --targets 192.168.1.108'

It does three separate things.

1. THE OFFICE NETWORK. It probes each target's node ports from this machine -
   an ordinary host on the network, with no special standing. For every port
   that answers it makes ONE safe read: node/peer_id, dids (does it list them
   with no authentication?), the IPFS id call, and for Postgres a protocol
   handshake that sends NO credentials. Nothing is written, exploited or
   flooded.

2. WHAT THE ROUTER EXPOSES TO THE INTERNET. This is the honest way to answer the
   internet question from inside, and it needs no outside help: it asks the
   office gateway over UPnP for its public address and its full port-forwarding
   table, then reports any forward that points at a lab machine. This matters
   for Rubix specifically: IPFS asks the router for a port mapping by default
   (kubo's Swarm.DisableNatPortMap is off unless set), so on a router with UPnP
   enabled a node can open a path to itself without anyone deciding to.
   It only READS the table. It never adds a mapping.

3. THE PUBLIC ADDRESS, CHECKED FOR A LOOP-BACK. If the router gives up its
   public address, this machine probes it too - but a probe of your own public
   address FROM INSIDE is not an internet test. Routers often route it straight
   back in ("hairpin NAT"), so every port looks open when nothing is exposed.
   So each answer on the public address is compared with the same port on the
   LAN: an identical node identity means the router looped you back, and the
   result says nothing about the internet. That comparison is the only thing
   that makes a public-address probe from inside worth reading.

For a real outside view, internet_probe.py run on a laptop off the office
network is still the only certain test. Where the two disagree, believe the
router's table and the outside laptop, not a hairpinned probe.

    python3 node_attacker.py --targets 192.168.1.108,192.168.1.110
    python3 node_attacker.py --targets 192.168.1.108 --all-ports
    python3 node_attacker.py --router-only        # just the router's table
    python3 node_attacker.py --targets 192.168.1.108 --out reading.json
"""

import argparse
import json
import socket
import sys
import urllib.request
import xml.etree.ElementTree as ET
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

# Only lab machines may be probed. The office's public address sits in front of
# every other system in the building, and the lab's own nodes are the only thing
# this kit has any standing to touch (user, 2026-12-22: "in office public IP
# there are a lot of systems running and if the attack made any issue it's a big
# problem"). --allow-any-target is deliberately awkward to reach.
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
    probe of the public address can be compared with the same port on the LAN."""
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


# ---------------------------------------------------------------------------
# The router: its public address and what it forwards inward
# ---------------------------------------------------------------------------

SSDP = ("M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        "MAN: \"ssdp:discover\"\r\n"
        "MX: 2\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n")

WAN_SERVICES = ("urn:schemas-upnp-org:service:WANIPConnection:1",
                "urn:schemas-upnp-org:service:WANIPConnection:2",
                "urn:schemas-upnp-org:service:WANPPPConnection:1")


def find_gateways(wait=3):
    """[description URL] of every UPnP gateway that answers on this network."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.settimeout(wait)
    urls = []
    try:
        s.sendto(SSDP.encode(), ("239.255.255.250", 1900))
        while True:
            try:
                data, _addr = s.recvfrom(65535)
            except socket.timeout:
                break
            for line in data.decode("utf-8", "replace").splitlines():
                if line.lower().startswith("location:"):
                    url = line.split(":", 1)[1].strip()
                    if url not in urls:
                        urls.append(url)
    except Exception:
        pass
    finally:
        s.close()
    return urls


def _tag(elem):
    return elem.tag.split("}")[-1]


def wan_service(desc_url):
    """(control URL, service type) of the gateway's WAN connection service."""
    try:
        with urllib.request.urlopen(desc_url, timeout=5) as r:
            root = ET.fromstring(r.read(400000))
    except Exception:
        return None, None
    for service in root.iter():
        if _tag(service) != "service":
            continue
        kids = dict((_tag(k), (k.text or "").strip()) for k in service)
        if kids.get("serviceType") in WAN_SERVICES and kids.get("controlURL"):
            control = kids["controlURL"]
            if not control.startswith("http"):
                base = desc_url.split("/", 3)
                control = "{}//{}{}".format(base[0], base[2],
                                            control if control.startswith("/") else "/" + control)
            return control, kids["serviceType"]
    return None, None


def soap(control, service, action, body=""):
    """One read-only SOAP call to the gateway. Returns {field: value} or None."""
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        '<s:Body><u:{a} xmlns:u="{s}">{b}</u:{a}></s:Body></s:Envelope>'
    ).format(a=action, s=service, b=body)
    req = urllib.request.Request(control, data=envelope.encode(), headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": '"{}#{}"'.format(service, action)})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            root = ET.fromstring(r.read(200000))
    except Exception:
        return None
    out = {}
    for elem in root.iter():
        name = _tag(elem)
        if name.startswith("New"):
            out[name] = (elem.text or "").strip()
    return out


def router_view():
    """What the gateway says: its public address and every port it forwards in.
    Read only - no mapping is ever added."""
    out = {"asked": False, "public_ip": "", "mappings": [], "why": ""}
    urls = find_gateways()
    if not urls:
        out["why"] = ("no router answered UPnP on this network. Either UPnP is off (good - "
                      "then no node can open a path to itself) or it is filtered. Ask whoever "
                      "runs the office network for the port-forwarding table.")
        return out
    out["gateway"] = urls[0]
    control, service = wan_service(urls[0])
    if not control:
        out["why"] = "the router answered UPnP but exposes no WAN connection service to read."
        return out
    out["asked"] = True
    got = soap(control, service, "GetExternalIPAddress")
    out["public_ip"] = (got or {}).get("NewExternalIPAddress", "")
    for i in range(0, 200):
        got = soap(control, service, "GetGenericPortMappingEntry",
                   "<NewPortMappingIndex>{}</NewPortMappingIndex>".format(i))
        if not got or "NewInternalClient" not in got:
            break
        out["mappings"].append({
            "external_port": got.get("NewExternalPort", ""),
            "protocol": got.get("NewProtocol", ""),
            "to_host": got.get("NewInternalClient", ""),
            "to_port": got.get("NewInternalPort", ""),
            "description": got.get("NewPortMappingDescription", "")[:60],
            "enabled": got.get("NewEnabled", ""),
        })
    return out


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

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
    rule written per source address judges the host instead, and SSDP multicast
    does not cross the NAT, so the router part finds nothing. Host-only reaches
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
        "  the nodes see is the host and not this machine - and the router part\n"
        "  below will find nothing, since SSDP does not cross a NAT.\n"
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


def report_router(view, lan_results, ports):
    print("\n" + "=" * 78)
    print("What the office router exposes to the internet")
    print("=" * 78)
    if not view["asked"]:
        print("  " + view["why"])
        return
    print("  public address: {}".format(view["public_ip"] or "the router would not say"))
    if not view["mappings"]:
        print("  the router forwards NO port inward. Nothing of the lab is reachable from")
        print("  the internet through it, and no node has opened a path for itself.")
    else:
        print("  {} port forward(s) - each one is a path from the internet:".format(
            len(view["mappings"])))
        print("  {:<9} {:<5} {:<18} {:<6} {}".format("EXTERNAL", "PROTO", "TO HOST", "PORT", "DESCRIPTION"))
        for m in view["mappings"]:
            print("  {:<9} {:<5} {:<18} {:<6} {}".format(
                m["external_port"], m["protocol"], m["to_host"], m["to_port"], m["description"]))
        lab = [m for m in view["mappings"] if m["to_host"].startswith("192.168.1.")]
        if lab:
            print("\n  {} of them point at a machine on this network. Take these to whoever".format(
                len(lab)))
            print("  runs the office network: a Rubix API needs no authentication to read,")
            print("  and every node database shares one password.")


def report_hairpin(public_ip, ports, lan_results, all_ports):
    """A probe of our own public address from inside, read only for what it can
    prove: whether the router loops us back."""
    if not public_ip:
        return {}
    print("\n" + "=" * 78)
    print("The public address {}, probed from inside".format(public_ip))
    print("=" * 78)
    sweep = list(range(1, 65536)) if all_ports else sorted(ports)
    found = probe(public_ip, sweep)
    if not found:
        print("  nothing answered. From INSIDE that means little: most routers drop a probe")
        print("  of their own public address from within. Believe the forwarding table above,")
        print("  or run internet_probe.py from a laptop off this network.")
        return found
    known = set(r["identity"] for host in lan_results.values()
                for r in host.values() if r["identity"])
    looped = [p for p in found if found[p]["identity"] and found[p]["identity"] in known]
    print("  {} port(s) answered on the public address.".format(len(found)))
    if looped:
        print("  {} of them answered with the SAME node identity as the LAN probe: the router".format(
            len(looped)))
        print("  is routing you back inside (hairpin NAT). This is NOT the internet, and these")
        print("  ports are not shown to be exposed. Read the forwarding table above instead.")
    else:
        print("  None matched a node identity seen on the LAN, so this does not look like a")
        print("  loop-back. If the forwarding table above is empty too, confirm with")
        print("  internet_probe.py from a laptop off this network before acting.")
    return found


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--targets", default="", metavar="IP[,IP...]",
                   help="the lab machines to probe from here")
    p.add_argument("--router-only", action="store_true",
                   help="skip the probing, just read the router's table")
    p.add_argument("--all-ports", action="store_true",
                   help="sweep all 65,535 ports instead of the nodes' own (slower)")
    p.add_argument("--probe-public", action="store_true",
                   help="also probe the office's PUBLIC address from here. Off by default: "
                        "that address fronts every other system in the building, and from "
                        "inside the result cannot show internet exposure anyway. The router's "
                        "forwarding table above is the real answer.")
    p.add_argument("--allow-any-target", action="store_true",
                   help="probe targets outside the lab subnet {} (do not use on office "
                        "infrastructure)".format(LAB_PREFIX + "0/24"))
    p.add_argument("--out", default="", metavar="FILE", help="write the reading as JSON")
    args = p.parse_args()

    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if not targets and not args.router_only:
        sys.exit("ERROR: pass --targets 192.168.1.108[,...], or --router-only.")
    stray = [t for t in targets if not t.startswith(LAB_PREFIX)]
    if stray and not args.allow_any_target:
        sys.exit("ERROR: {} is not a lab machine ({}0/24). This kit probes the lab's own\n"
                 "       nodes only - the office network carries other people's systems.\n"
                 "       If you really mean it, --allow-any-target.".format(
                     ", ".join(stray), LAB_PREFIX))
    ports = candidates()
    print("READ-ONLY: no firewall, router setting or node is changed.")
    here = my_ip()
    bridged, how = network_mode(here)
    print("Running on {}".format(how))
    if not bridged:
        print("  ** The reading below is not what a host on the lab network sees. **")

    lan = report_targets(targets, ports, args.all_ports) if targets else {}
    view = router_view()
    report_router(view, lan, ports)
    public = {}
    if args.probe_public:
        public = report_hairpin(view.get("public_ip", ""), ports, lan, args.all_ports)
    elif view.get("public_ip"):
        print("\n  The public address was NOT probed. From inside, a probe of it cannot show")
        print("  internet exposure (the router either loops it back or drops it), and that")
        print("  address fronts every other system in the building. The forwarding table")
        print("  above is the answer. --probe-public overrides this.")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"from": my_ip(), "lan": dict((t, list(v.values())) for t, v in lan.items()),
                       "router": view, "public": list(public.values())},
                      fh, indent=2, sort_keys=True)
        print("\nReading written to {}".format(args.out))


if __name__ == "__main__":
    main()

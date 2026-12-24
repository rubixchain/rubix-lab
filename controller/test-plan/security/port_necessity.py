#!/usr/bin/env python3
"""
port_necessity.py - how many ports a Rubix node actually needs to take part in
transfers. Run from the controller.

Stage 1 (scan_surface.py) showed what a node EXPOSES. This stage closes those
ports one group at a time on ONE node and runs a real 1 RBT transfer with that
node as sender, then receiver, then quorum - because the three roles use the
network differently. A sender is driven through its API; a quorum is asked to
pledge and sign over the peer network and is never called by a client at all.
So the minimum differs by role, and only a transfer can show it.

The ladder, each profile tighter than the one before:

    open        nothing closed - the fleet as it runs today
    extras      IPFS API, gateway, send, receive and the listener closed to
                everyone (no peer should need any of them)
    db          + Postgres closed to the network (the controller still allowed,
                so the lab can still read what happened)
    api-lan     + the API closed to the network (the controller still allowed)
    api-shut    + the API closed to EVERYONE, the controller included
    swarm-shut  + the swarm port closed - expected to break every role, which
                is what proves the swarm port is the one a peer needs

What each profile is expected to do is written next to it below, and the report
says where reality differed. "api-shut" is the interesting rung: if a receiver
and a quorum still work with no inbound API at all, then the API is the lab's
control plane and not a requirement of Rubix - which is the answer to "for a node
to do operations at scale, how many ports are actually needed".

SAFETY. The firewall is only ever touched on the node under test's machine:

  * `iptables-save` takes a snapshot before anything changes, and
    `iptables-restore` puts it back - on a clean finish, on a crash, and on
    Ctrl-C. Restoring is one atomic reload of the whole table.
  * Every rule lives in a chain of its own, RUBIXSEC, and names only THIS
    node's own ports, so the machine's other eight nodes keep working.
  * Loopback, established connections and SSH are always accepted, so no
    machine can lock itself - or the controller - out.
  * The controller's own address is read from $SSH_CLIENT on the machine
    itself, so it is right even if hosts.txt is not.
  * Nothing is written to any node's database, and no node is restarted.

THE SUDO PASSWORD. Changing a firewall needs root, and this script asks for the
password every run rather than leaving a standing permission behind on the
machines (user, 2026-12-24). Two ways to give it, both of which need you to act:

    (no option)              it prompts, the password is never written anywhere
    --sudo-pass-file PATH    read it from a file only you can read

The file is yours, not the lab's. Keep it on the CONTROLLER, outside this repo -
~/.rubix-lab-sudo is a good place - owned by you and chmod 600. Create it
without putting the password in your shell history:

    umask 077 && cat > ~/.rubix-lab-sudo
    <type the password, press Enter, then Ctrl-D>

The script refuses a file that anyone else can read, one owned by another user,
a symlink, or one inside this repo. It never prints the password, never writes
it to the report, and never passes it on a command line where `ps` would show
it - it goes to the remote `sudo -S` on standard input. There is no default path
and no environment variable: nothing reads the file unless you name it.

Why the controller and not a laptop: the agent working in this repo has no
access to the controller at all - every command here is run by hand by the
user - so a password kept there is out of its reach as a matter of fact, not of
promise. No agent may read that file or use the password for anything the user
has not asked for in that moment (see CLAUDE.md, "Rules that must not be
broken").

It moves real RBT (1 per transfer, from the faucet by the usual route), so it
takes the fleet run lock like every other runner.

    python3 port_necessity.py                          # print the plan, change nothing
    python3 port_necessity.py --apply                  # really do it (asks for sudo)
    python3 port_necessity.py --apply --sudo-pass-file ~/.rubix-lab-sudo
    python3 port_necessity.py --apply --node 192.168.1.108:20300
    python3 port_necessity.py --apply --profiles open,extras,db

The reading goes to reports/json/port-necessity_<time>.json.
"""

import argparse
import atexit
import datetime
import getpass
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TEST_PLAN = os.path.abspath(os.path.join(HERE, ".."))
CONTROLLER = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(CONTROLLER, ".."))
sys.path.insert(0, CONTROLLER)
sys.path.insert(0, os.path.join(TEST_PLAN, "full-test"))

import fleet as fleet_inventory          # noqa: E402
import rubix_client as rc                # noqa: E402
import db_client as db                   # noqa: E402
import run_lock                          # noqa: E402

SSH_USER = "rubix"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new"]
CHAIN = "RUBIXSEC"
SNAPSHOT = "/tmp/rubixsec-iptables.save"
TRANSFER_RBT = 1
QUORUM_FLOOR = 5                 # RBT a quorum must hold before it signs for 1
SETTLE = 3                       # seconds to let a firewall change take effect

# Every port group this script can close, and what it is. The ports themselves
# come from the node's own index, the way the product derives them
# (core/config/config.go:141-152, constants/ipfs.go).
GROUPS = ("swarm", "api", "send", "receive", "listener", "ipfs", "gateway", "db")

# name, what it does, closed to everyone, closed to all but the controller,
# and what each role is expected to do.
PROFILES = [
    ("open", "nothing closed - the fleet as it runs today",
     (), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("extras", "IPFS API, gateway, send, receive and the listener closed to everyone",
     ("ipfs", "gateway", "send", "receive", "listener"), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("db", "and Postgres closed to the network",
     ("ipfs", "gateway", "send", "receive", "listener"), ("db",),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("api-lan", "and the API closed to the network",
     ("ipfs", "gateway", "send", "receive", "listener"), ("db", "api"),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("api-shut", "and the API closed to everyone, the controller included",
     ("ipfs", "gateway", "send", "receive", "listener", "api"), ("db",),
     {"sender": "cannot be driven", "receiver": "works", "quorum": "works"}),
    ("swarm-shut", "and the swarm port closed - nothing should work now",
     ("ipfs", "gateway", "send", "receive", "listener", "api", "swarm"), ("db",),
     {"sender": "cannot be driven", "receiver": "fails", "quorum": "fails"}),
]

ROLES = ("sender", "receiver", "quorum")


# ---------------------------------------------------------------------------
# The machine: every firewall change goes through here
# ---------------------------------------------------------------------------

def read_password(path):
    """The sudo password, from the file you point at or from a prompt.

    A file is only accepted if nobody else can read it: a password that opens
    root on every lab machine is worth more than the firewall it changes, so a
    group- or world-readable file is refused rather than quietly used. Nothing
    here writes the password anywhere, and no part of this script passes it on
    a command line."""
    if not path:
        return getpass.getpass("sudo password for the lab machines "
                               "(not stored, this run only): ")
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        sys.exit("ERROR: no such file: {}".format(path))
    if os.path.islink(path):
        sys.exit("ERROR: {} is a symlink. Point --sudo-pass-file at the real "
                 "file, so its permissions are the ones being checked.".format(path))
    info = os.stat(path)
    if info.st_mode & 0o077:
        sys.exit("ERROR: {} can be read by others (mode {:o}). A sudo password "
                 "must not be.\n       Fix it with:  chmod 600 {}".format(
                     path, info.st_mode & 0o777, path))
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        sys.exit("ERROR: {} belongs to another user (uid {}). Use your own file, "
                 "not one someone else can rewrite.".format(path, info.st_uid))
    if os.path.abspath(path).startswith(REPO + os.sep):
        sys.exit("ERROR: {} is inside the lab repo. Keep the password outside it, "
                 "so it can never be committed - ~/.rubix-lab-sudo for example.".format(path))
    with open(path, encoding="utf-8") as fh:
        word = fh.read().strip()
    if not word:
        sys.exit("ERROR: {} is empty.".format(path))
    return word


class Machine(object):
    """One lab machine, reached over SSH. Holds the firewall snapshot and puts
    it back whatever happens."""

    def __init__(self, ip, apply_changes, password=""):
        self.ip = ip
        self.apply = apply_changes
        self._password = password    # never printed, never written to the report
        self.saved = False
        self.applied = None          # the profile currently in force

    def run(self, command, timeout=60, sudo=False):
        """One command on the machine. Returns (ok, output).

        With sudo=True the command is prefixed by one `sudo -S -v`, which reads
        the password from standard input - not from the command line, where it
        would be visible in `ps` to every user on both machines. Everything
        after it in the same chain runs within sudo's own timestamp, so the
        password is sent once per call however many sudo commands follow."""
        data = None
        if sudo:
            command = "sudo -S -p '' -v && " + command
            data = self._password + "\n"
        p = subprocess.run(["ssh"] + SSH_OPTS + ["{}@{}".format(SSH_USER, self.ip), command],
                           capture_output=True, text=True, timeout=timeout, input=data)
        out = (p.stdout or "") + (p.stderr or "")
        if self._password and self._password in out:
            out = out.replace(self._password, "<password>")
        return p.returncode == 0, out

    def controller_ip(self):
        """Where the controller reaches this machine from, according to the
        machine itself. $SSH_CLIENT is set in this very SSH session."""
        ok, out = self.run("echo $SSH_CLIENT | cut -d' ' -f1")
        ip = out.strip().splitlines()[-1].strip() if ok and out.strip() else ""
        if not ip:
            raise RuntimeError("could not read the controller's address from "
                               "$SSH_CLIENT on {}".format(self.ip))
        return ip

    def can_sudo(self):
        """Check the password opens root on this machine, before anything is
        changed - so a wrong password fails at the start, not half way through
        a profile with the firewall already altered."""
        ok, out = self.run("sudo iptables -S INPUT >/dev/null && echo yes", sudo=True)
        if ok and "yes" in out:
            return True, "sudo works"
        low = out.lower()
        if "incorrect password" in low or "sorry, try again" in low or "try again" in low:
            why = "the password was not accepted"
        elif "not in the sudoers" in low or "not allowed" in low:
            why = "this user may not run sudo on that machine"
        else:
            why = "sudo did not give root"
        return False, "{}: {}".format(why, out.strip()[:200])

    def container_ip(self, container):
        """The Postgres container's own address. Docker publishes the node's DB
        port, so a host INPUT rule never sees that traffic - it has to be caught
        in DOCKER-USER, where the destination is the container and the port is
        5432 again (the publish is a DNAT, done before filtering)."""
        ok, out = self.run("docker inspect -f "
                           "'{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "
                           + container)
        ip = out.strip().splitlines()[-1].strip() if ok else ""
        return ip if ip and ip.count(".") == 3 else ""

    def snapshot(self):
        if not self.apply:
            self.saved = True
            return
        ok, out = self.run("sudo iptables-save > {} && wc -l < {}".format(SNAPSHOT, SNAPSHOT),
                           sudo=True)
        if not ok:
            raise RuntimeError("could not snapshot the firewall on {}: {}".format(self.ip, out))
        self.saved = True
        atexit.register(self.restore)
        print("   firewall snapshot taken on {} ({} rule lines)".format(
            self.ip, out.strip().splitlines()[-1].strip()))

    def restore(self):
        """Put the firewall back exactly as it was. Safe to call twice."""
        if not self.saved or not self.apply:
            return
        self.saved = False           # never restore twice
        ok, out = self.run("sudo iptables-restore < {} && sudo iptables -F {} "
                           "2>/dev/null; sudo iptables -X {} 2>/dev/null; "
                           "rm -f {}; echo restored".format(SNAPSHOT, CHAIN, CHAIN, SNAPSHOT),
                           sudo=True)
        self.applied = None
        if ok and "restored" in out:
            print("   firewall restored on {}".format(self.ip))
        else:
            print("   !! COULD NOT RESTORE the firewall on {}: {}".format(self.ip, out.strip()))
            print("      Put it back by hand:  ssh {}@{} 'sudo iptables-restore < {}'".format(
                SSH_USER, self.ip, SNAPSHOT))


def rules_for(profile, ports, controller, container):
    """The exact shell the machine will run for one profile. Returned as a list
    of lines so --apply can run it and a dry run can print it."""
    _, _, hard, lan, _ = profile
    lines = ["sudo iptables -N {c} 2>/dev/null || sudo iptables -F {c}".format(c=CHAIN),
             "sudo iptables -C INPUT -j {c} 2>/dev/null || "
             "sudo iptables -I INPUT 1 -j {c}".format(c=CHAIN),
             # Never lock anything out: loopback, replies on connections already
             # accepted, and SSH come first and are always allowed.
             "sudo iptables -A {} -i lo -j ACCEPT".format(CHAIN),
             "sudo iptables -A {} -m conntrack --ctstate ESTABLISHED,RELATED "
             "-j ACCEPT".format(CHAIN),
             "sudo iptables -A {} -p tcp --dport 22 -j ACCEPT".format(CHAIN)]

    # Drops that apply to EVERYONE go above the controller's exemption; drops
    # that spare the controller go below it. That ordering is the whole
    # difference between "closed to the network" and "closed".
    for group in hard:
        for port in ports.get(group, ()):
            lines.append("sudo iptables -A {} -p tcp --dport {} -j DROP".format(CHAIN, port))
    lines.append("sudo iptables -A {} -s {} -j ACCEPT".format(CHAIN, controller))
    for group in lan:
        if group == "db":
            continue             # Docker's traffic is not filtered here - see below
        for port in ports.get(group, ()):
            lines.append("sudo iptables -A {} -p tcp --dport {} -j DROP".format(CHAIN, port))

    # Postgres: published by Docker, so it is filtered in DOCKER-USER instead,
    # by the container's own address and its internal port.
    if "db" in hard or "db" in lan:
        if container:
            spare = "" if "db" in hard else "! -s {} ".format(controller)
            lines.append("sudo iptables -I DOCKER-USER 1 {}-d {} -p tcp --dport 5432 "
                         "-j DROP".format(spare, container))
        else:
            lines.append("echo 'NOTE: the Postgres container has no address - DB left open'")
    return lines


def apply_profile(machine, profile, ports, controller, container):
    lines = rules_for(profile, ports, controller, container)
    if not machine.apply:
        return lines
    ok, out = machine.run(" && ".join(lines) + " && echo applied", timeout=120, sudo=True)
    if not ok or "applied" not in out:
        raise RuntimeError("could not apply profile {} on {}: {}".format(
            profile[0], machine.ip, out.strip()))
    time.sleep(SETTLE)
    machine.applied = profile[0]
    return lines


def open_up(machine):
    """Back to wide open, between profiles, without losing the snapshot."""
    if not machine.apply:
        return
    machine.run("sudo iptables -F {} 2>/dev/null; "
                "sudo iptables-restore < {}".format(CHAIN, SNAPSHOT), timeout=60, sudo=True)
    machine.applied = None
    time.sleep(SETTLE)


# ---------------------------------------------------------------------------
# Choosing who takes part
# ---------------------------------------------------------------------------

def ports_of(node):
    """{group: (port, ...)} for one node."""
    i = node["index"]
    receive = (22000 + 1000 * i) % 65536
    return {"swarm": (node["swarm_port"],),
            "api": (node["api_port"],),
            "send": (21000 + i,),
            "receive": (receive,),
            "listener": ((receive + 10) % 65536,),
            "ipfs": (5002 + i,),
            "gateway": (8081 + i,),
            "db": (node["db_port"],)}


def alive(host):
    """node/peer_id is the liveness check every lab tool uses - never
    node/ping, which pings ANOTHER peer and fills the log with errors."""
    ok, _ = rc.http_json("GET", rc.base_url(host) + rc.EP_PEER_ID, timeout=8)
    return bool(ok)


def dids_on(host):
    try:
        ok, dids, _ = rc.get_dids(host)
        return list(dids or []) if ok else []
    except Exception:
        return []


def pick_participants(nodes_by_machine, wanted):
    """The node under test plus three helpers, each on a DIFFERENT machine, so
    every hop crosses the network. Returns (nut, payer, payee, quorum)."""
    chosen = {}
    machines = sorted(nodes_by_machine)
    if wanted:
        ip = wanted.split(":")[0]
        if ip not in nodes_by_machine:
            sys.exit("ERROR: {} is not a pool machine in hosts.txt.".format(ip))
        match = [n for n in nodes_by_machine[ip] if n["host"] == wanted]
        if not match:
            sys.exit("ERROR: {} is not a node of {}.".format(wanted, ip))
        chosen["nut"] = match[0]
        machines.remove(ip)

    for name in ("nut", "payer", "payee", "quorum"):
        if name in chosen:
            continue
        while machines:
            ip = machines.pop(0)
            for node in nodes_by_machine[ip]:
                if alive(node["host"]) and dids_on(node["host"]):
                    chosen[name] = node
                    break
            if name in chosen:
                break
        if name not in chosen:
            sys.exit("ERROR: not enough machines with a reachable node and a DID "
                     "(need 4 on different machines).")
    return chosen


# ---------------------------------------------------------------------------
# One transfer, with the node under test in one role
# ---------------------------------------------------------------------------

def run_transfer(role, who, apply_changes):
    """Do the 1 RBT transfer for this role and say what happened. Returns
    (verdict, detail). Verdicts: works / refused / cannot be driven /
    not delivered / not run."""
    if not apply_changes:
        return "not run", "dry run - no transfer was made"

    nut, payer, payee, quorum = who["nut"], who["payer"], who["payee"], who["quorum"]
    if role == "sender":
        sender, receiver, signer = nut, payee, quorum
    elif role == "receiver":
        sender, receiver, signer = payer, nut, quorum
    else:
        sender, receiver, signer = payer, payee, nut

    s_did, r_did = who["dids"][sender["host"]], who["dids"][receiver["host"]]
    q_did = who["dids"][signer["host"]]

    status, message, result = rc.initiate_transaction(
        sender["host"], s_did, r_did, rbt=TRANSFER_RBT,
        memo="port-necessity {} {}".format(role, time.strftime("%H:%M:%S")))

    if not status:
        text = str(message or "")[:200]
        low = text.lower()
        if ("timed out" in low or "refused" in low or "unreachable" in low
                or "no route" in low or "connection" in low or not text):
            return ("cannot be driven" if role == "sender" else "fails",
                    "the API did not answer: {}".format(text or "no answer"))
        return "refused", text

    tx = ""
    if isinstance(result, dict):
        tx = str(result.get("transactionID") or result.get("TransactionID") or "")

    # Delivered means credited to the receiver's DID on its own node - a
    # transactions row is not enough (db_client.received).
    deadline = time.time() + 60 + 0.1 * TRANSFER_RBT
    while time.time() < deadline:
        try:
            if tx and db.received(receiver["host"], [(tx, r_did)]):
                return "works", "transaction {} credited".format(tx[:8])
        except Exception as exc:
            return "works", "accepted ({}), delivery not readable: {}".format(
                tx[:8] or "no id", str(exc)[:80])
        time.sleep(3)
    return "not delivered", "accepted as {} but never credited".format(tx[:8] or "no id")


def prepare(who, signer_role, apply_changes):
    """Arm the quorum and point the participants at it, with the firewall OPEN.
    Quorum setup lives in the node's memory and is done through its API, so it
    must happen before the ports close - that is the lab's own plumbing, not
    part of what is being measured."""
    if not apply_changes:
        return True, "dry run"
    nut, payer, payee, quorum = who["nut"], who["payer"], who["payee"], who["quorum"]
    signer = nut if signer_role == "quorum" else quorum
    q_did = who["dids"][signer["host"]]

    if signer_role == "sender":
        participants = [nut, payee]
    elif signer_role == "receiver":
        participants = [payer, nut]
    else:
        participants = [payer, payee]

    # Whoever pays in this role must be able to afford it, or the transfer is
    # refused for an empty wallet and the rung reads as a port problem when it
    # is nothing of the kind. The payer is the node under test only when it is
    # the sender; otherwise it is the payer node.
    payer_node = nut if signer_role == "sender" else payer
    p_did = who["dids"][payer_node["host"]]

    try:
        for node, did, floor, what in ((signer, q_did, QUORUM_FLOOR, "quorum"),
                                       (payer_node, p_did, TRANSFER_RBT + 1, "payer")):
            held = db.wallet_totals(node["host"], did)
            free = held.get(db.FREE, (0.0, 0))[0]
            if free < floor:
                rc.fund_did(node["host"], did, floor)
                print("      topped the {} up to {} RBT from the faucet "
                      "(it held {})".format(what, floor, free))
        for node in participants:
            rc.quorum_reset(node["host"], [q_did])
        rc.quorum_setup(signer["host"], q_did)
    except Exception as exc:
        return False, str(exc)[:160]
    return True, "quorum {} armed on {}".format(q_did[:12], signer["host"])


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def summarise(rows):
    print()
    print("=" * 78)
    print("What a node needs, by role")
    print("=" * 78)
    print("   {:<12} {:<16} {:<18} {:<18}".format("PROFILE", "ROLE", "EXPECTED", "WHAT HAPPENED"))
    for row in rows:
        flag = "" if row["verdict"] == row["expected"] else "   <-- differs"
        print("   {:<12} {:<16} {:<18} {:<18}{}".format(
            row["profile"], row["role"], row["expected"], row["verdict"], flag))

    worked = {}
    for row in rows:
        if row["verdict"] == "works":
            worked.setdefault(row["role"], []).append(row["profile"])
    print()
    tightest = {}
    order = [p[0] for p in PROFILES]
    for role, profiles in worked.items():
        tightest[role] = sorted(profiles, key=lambda p: order.index(p))[-1]
        print("   as {:<9} still worked with: {}".format(role, tightest[role]))
    if not worked:
        print("   nothing worked in any profile - read the detail above before trusting it")
    return tightest


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true",
                   help="really change the firewall and make the transfers. "
                        "Without it, the plan and the exact rules are printed and "
                        "nothing is touched.")
    p.add_argument("--node", default="", metavar="IP:PORT",
                   help="the node under test (default: the first that answers)")
    p.add_argument("--profiles", default="", metavar="NAME[,NAME...]",
                   help="only these rungs of the ladder, in this order")
    p.add_argument("--roles", default=",".join(ROLES), metavar="ROLE[,ROLE...]")
    p.add_argument("--sudo-pass-file", default="", metavar="PATH",
                   help="read the machines' sudo password from this file, which only "
                        "you may be able to read (chmod 600, kept outside the repo). "
                        "Without it the password is asked for and never stored.")
    p.add_argument("--hosts", default=fleet_inventory.HOSTS_PATH, metavar="FILE")
    args = p.parse_args()

    wanted = [n.strip() for n in args.profiles.split(",") if n.strip()]
    profiles = [p for p in PROFILES if not wanted or p[0] in wanted]
    if wanted:
        unknown = set(wanted) - set(p[0] for p in PROFILES)
        if unknown:
            sys.exit("ERROR: unknown profile(s): {}. Known: {}".format(
                ", ".join(sorted(unknown)), ", ".join(p[0] for p in PROFILES)))
    roles = [r.strip() for r in args.roles.split(",") if r.strip()]

    hosts = fleet_inventory.load_hosts(args.hosts)
    layout = fleet_inventory.load_layout()
    # Every RBT a test DID holds comes from the faucet DID, signed by the faucet
    # quorum - this points rc.fund_did at the machines hosts.txt names.
    rc.use_fleet_roles(hosts)
    nodes_by_machine = {}
    for entry in fleet_inventory.select(hosts, include_fixed=False):
        nodes = fleet_inventory.nodes_of(entry, layout)
        if nodes:
            nodes_by_machine[entry["host"]] = nodes

    print("Rubix port necessity - which ports a node needs to transfer.")
    print("{}\n".format("CHANGES THE FIREWALL on the node under test's machine, and "
                        "puts it back."
                        if args.apply else
                        "DRY RUN: nothing is changed. Add --apply to run it for real."))

    who = pick_participants(nodes_by_machine, args.node)
    who["dids"] = {}
    for name in ("nut", "payer", "payee", "quorum"):
        node = who[name]
        dids = dids_on(node["host"])
        who["dids"][node["host"]] = dids[0]
        print("   {:<8} {:<22} slot {}  DID {}".format(
            name, node["host"], node["slot"], dids[0][:16]))

    nut = who["nut"]
    ports = ports_of(nut)
    print("\n   the node under test is {} - its own ports:".format(nut["host"]))
    for group in GROUPS:
        print("      {:<9} {}".format(group, ", ".join(str(x) for x in ports[group])))

    password = read_password(args.sudo_pass_file) if args.apply else ""
    machine = Machine(nut["machine"], args.apply, password)
    if args.apply:
        ok, why = machine.can_sudo()
        if not ok:
            sys.exit("ERROR: could not get root on {} - nothing was changed.\n"
                     "       {}".format(nut["machine"], why))
        print("   sudo works on {} - the password is held for this run only".format(
            nut["machine"]))
        run_lock.take("port_necessity.py", by="a terminal", node=nut["host"])

    controller = machine.controller_ip() if args.apply else "<the controller>"
    container = machine.container_ip(nut["container"]) if args.apply else "<the DB container>"
    print("\n   the controller reaches this machine as {}".format(controller))
    print("   its Postgres container {} is {}".format(
        nut["container"], container or "not readable - the DB cannot be closed"))

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *a: (machine.restore(), sys.exit(130)))

    rows = []
    try:
        machine.snapshot()
        for profile in profiles:
            name, what, hard, lan, expected = profile
            print("\n-- {} : {}".format(name, what))
            for role in roles:
                ok, detail = prepare(who, role, args.apply)
                if not ok:
                    rows.append({"profile": name, "role": role,
                                 "expected": expected.get(role, "?"),
                                 "verdict": "not run", "detail": detail})
                    print("   {:<9} NOT RUN - {}".format(role, detail))
                    continue
                lines = apply_profile(machine, profile, ports, controller, container)
                if not args.apply:
                    if role == roles[0]:
                        for line in lines:
                            print("      {}".format(line))
                    rows.append({"profile": name, "role": role,
                                 "expected": expected.get(role, "?"),
                                 "verdict": "not run", "detail": "dry run"})
                    continue
                verdict, why = run_transfer(role, who, args.apply)
                rows.append({"profile": name, "role": role,
                             "expected": expected.get(role, "?"),
                             "verdict": verdict, "detail": why})
                mark = "" if verdict == expected.get(role) else "  <-- differs"
                print("   {:<9} {:<17} {}{}".format(role, verdict, why, mark))
                open_up(machine)
    finally:
        machine.restore()
        if args.apply:
            run_lock.release()

    tightest = summarise(rows) if args.apply else {}

    if args.apply:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        out = os.path.join(REPO, "reports", "json",
                           "port-necessity_{}.json".format(stamp))
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"node": nut["host"], "machine": nut["machine"],
                       "controller": controller, "ports": ports,
                       "participants": dict((k, who[k]["host"])
                                            for k in ("nut", "payer", "payee", "quorum")),
                       "rows": rows, "tightest_that_worked": tightest},
                      fh, indent=2, sort_keys=True)
        print("\nReading written to {}".format(out))
    else:
        print("\nNothing was changed. Add --apply to run the ladder for real.")


if __name__ == "__main__":
    main()

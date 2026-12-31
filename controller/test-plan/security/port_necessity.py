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
    swarm-only  + Postgres closed to everyone too - nothing open but the swarm
                port, which is the smallest set that can still work
    swarm-peers + the swarm port open ONLY to the machines this node transacts
                with, and closed to every other address
    all-shut    + that last exception removed: every port the node owns closed
                to everyone. Expected to break every role, which is what proves
                the swarm port is the one a peer needs

What each profile is expected to do is written next to it below, and the report
says where reality differed. Three rungs carry the answer:

  * api-shut    - if a receiver and a quorum still work with no inbound API at
                  all, the API is the lab's control plane, not a requirement of
                  Rubix.
  * swarm-peers - the tightest set that should still work: ONE port, open to a
                  known list of peers. That is the production lockdown.
  * all-shut    - the control. swarm-peers and all-shut differ by exactly one
                  ACCEPT rule, so if the first works and the second fails, the
                  swarm port is proven to be the whole requirement.

THE COMMUNICATION PATH. Every rung also records who actually reached the node
during each operation, so "works" and "fails" come with the reason. A second
chain, RUBIXSEC_SEEN, holds rules with no -j target: they count the packets they
match and fall through, so they change nothing. Zeroed before each operation and
read after, they say which participant knocked on which of this node's ports, and
how much arrived on connections the NODE ITSELF opened outward (the
ESTABLISHED,RELATED line). That last figure is the one that explains a node still
transacting with every port shut: nothing can reach it, but it can still reach
out, and the replies come back on a connection it opened. The reading is printed
under each role and kept per row in the report as "path".

Rungs that close the swarm port are followed by a recovery check: a node whose
IPFS restarts comes back without its p2p listener and can no longer be reached
by any peer (core/ipfs_recovery.go), which would make every later rung fail for
a reason that has nothing to do with ports. If that happens the ladder stops and
names the restart that fixes it.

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
    python3 port_necessity.py --apply --profiles all-shut      # one case, all closed
    python3 port_necessity.py --apply --profiles swarm-peers,all-shut
    python3 port_necessity.py --apply --scale 20               # 20 machines at once
    python3 port_necessity.py --apply --restart-first --roles receiver

UNDER LOAD (--load). A single 1 RBT transfer of one whole token cannot show a
port that only matters at scale. Two things in real load can:

  * a connection evicted from the conntrack table is no longer ESTABLISHED, so
    the drop rules begin to bite. Only sustained traffic gets there.
  * a part token drags in nodes that were never peers - the quorum fetches the
    parent's whole-token genesis and chain from whoever holds it - and if such
    a node dials IN, the swarm port is needed inbound.

So --load runs each rung and role as a WINDOW: every machine paying a small
part transfer over and over for --window seconds, plus one bulk transfer
carrying --bulk-tokens part tokens (1,000 tokens of 0.1 = 100 RBT, in a single
transaction). Nothing is judged - every refusal is recorded with Rubix's own
words and classified, so a core bug or a token problem is never counted as a
port problem. See load_ops.py.

    python3 port_necessity.py --apply --load --scale 20 \
            --profiles api-shut,swarm-only,swarm-peers,all-shut \
            --roles receiver,quorum --sudo-pass-file ~/.rubix-lab-sudo

THE FULLNODES (--fullnodes). A fullnode holds no DID and signs nothing: it
subscribes to every published transaction and answers DID -> peer lookups, so
it has ONE job, not three roles, and the question is only whether it still did
that job with its ports closed. There are four of them, so rather than closing
one at a time, each takes a DIFFERENT port state during the SAME window of
fleet traffic - four readings from one stream, directly comparable, with one
left wide open as the control. It must stay open for a second reason: the four
fullnodes ARE the bootstrap list, so a node restarting mid-window must still
find a peer. Judged on rows in each fullnode's own fullnode_transactions for
the transactions that window made. Nothing restarts a fullnode and nothing
writes to its database.

    python3 port_necessity.py --apply --fullnodes --scale 22 --rotations 4 \
            --sudo-pass-file ~/.rubix-lab-sudo

The reading goes to reports/json/port-necessity_<time>.json, or
port-necessity-fullnodes_<time>.json for the fullnode watch.
"""

import argparse
import atexit
import datetime
import getpass
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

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
import fleet_health                      # noqa: E402
import load_ops                          # noqa: E402

SSH_USER = "rubix"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new"]
CHAIN = "RUBIXSEC"
SEEN = "RUBIXSEC_SEEN"           # counts only, changes nothing - see counting_rules
SNAPSHOT = "/tmp/rubixsec-iptables.save"
TRANSFER_RBT = 1
QUORUM_FLOOR = 5                 # RBT a quorum must hold before it signs for 1
SETTLE = 3                       # seconds to let a firewall change take effect

# Every port group this script can close, and what it is. The ports themselves
# come from the node's own index, the way the product derives them
# (core/config/config.go:141-152, constants/ipfs.go).
GROUPS = ("swarm", "api", "send", "receive", "listener", "ipfs", "gateway", "db")

EXTRAS = ("ipfs", "gateway", "send", "receive", "listener")

# name, what it does, closed to everyone, closed to all but the controller,
# open only to the machines this node transacts with, and what each role is
# expected to do. Each rung is strictly tighter than the one before it.
PROFILES = [
    ("open", "nothing closed - the fleet as it runs today",
     (), (), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("extras", "IPFS API, gateway, send, receive and the listener closed to everyone",
     EXTRAS, (), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("db", "and Postgres closed to the network",
     EXTRAS, ("db",), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("api-lan", "and the API closed to the network",
     EXTRAS, ("db", "api"), (),
     {"sender": "works", "receiver": "works", "quorum": "works"}),
    ("api-shut", "and the API closed to everyone, the controller included",
     EXTRAS + ("api",), ("db",), (),
     {"sender": "cannot be driven", "receiver": "works", "quorum": "works"}),
    ("swarm-only", "and Postgres closed to everyone - nothing open but the swarm port",
     EXTRAS + ("api", "db"), (), (),
     {"sender": "cannot be driven", "receiver": "works", "quorum": "works"}),
    ("swarm-peers", "and the swarm port open only to the machines it transacts with",
     GROUPS, (), ("swarm",),
     {"sender": "cannot be driven", "receiver": "works", "quorum": "works"}),
    ("all-shut", "every port the node owns closed to everyone - nothing should work now",
     GROUPS, (), (),
     {"sender": "cannot be driven", "receiver": "fails", "quorum": "fails"}),
]

ROLES = ("sender", "receiver", "quorum")

# The fullnode watch. A fullnode holds no DID and signs nothing: it subscribes
# to every published transaction and answers DID -> peer lookups, so it has one
# job, not three roles. There are four of them, so instead of closing one at a
# time each takes a DIFFERENT port state during the SAME window of fleet
# traffic: four readings from one stream, directly comparable, with one
# fullnode left wide open as the control.
#
# One must stay open for another reason too: the four fullnodes ARE the
# bootstrap list (`systems/bootstrap-nodes.txt`, written into every node's
# config.toml), so a node restarting mid-window must still find a peer.
FULLNODE_PROFILES = ("open", "api-shut", "swarm-only", "all-shut")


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

        With sudo=True the whole command runs inside ONE `sudo -S sh -c`, which
        reads the password from standard input - not from the command line,
        where it would be visible in `ps` to every user on both machines.

        One sudo, not one per command: relying on sudo's own timestamp to cover
        the commands that follow is not dependable (a machine can be configured
        not to cache it, and a session with no terminal keys the record
        differently), and when it is not cached a bare sudo asks for a password
        it has no terminal to read, which is how the path counters came back
        unreadable on 2026-12-24. The command strings keep their own `sudo` for
        printing, and it is stripped here because everything already runs as
        root."""
        data = None
        if sudo:
            inner = command.replace("sudo ", "")
            command = "sudo -S -p '' sh -c " + shlex.quote(inner)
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


def counting_rules(ports, watched):
    """Rules that COUNT and change nothing, so every rung can show the
    communication path: which participant knocked on which of this node's ports,
    and how much came back on connections the node itself opened.

    A rule with no -j target counts the packets it matches and falls through to
    the next rule, and a chain that reaches its end returns to where it was
    called from. So RUBIXSEC_SEEN is pure accounting: the policy rules in
    RUBIXSEC decide what happens, exactly as they would without it.

    It is INSERTED FIRST, above every ACCEPT and DROP. Appended last - as it
    was until 2026-12-29 - it saw only packets that fell through the whole
    chain: established traffic was accepted at rule 2 and never counted, so the
    "replies to connections opened outward" line always read zero; dropped
    packets were counted by nobody, so the tight rungs could never show who had
    tried; and a port opened to named peers was accepted above the counters
    too. The 2026-12-29 load run read empty paths for swarm-peers and all-shut
    for exactly that reason."""
    lines = ["sudo iptables -N {s} 2>/dev/null || sudo iptables -F {s}".format(s=SEEN),
             "sudo iptables -I {c} 1 -j {s}".format(c=CHAIN, s=SEEN)]
    for ip in watched:
        lines.append("sudo iptables -A {} -s {}".format(SEEN, ip))
        # Fresh connections, counted apart from the rest. This is the one
        # reading that can answer what a node needs to JOIN rather than to keep
        # working: a peer whose connection already exists is let in by the
        # ESTABLISHED rule whatever the drops say, so only a NEW packet to a
        # closed port shows a peer being turned away.
        lines.append("sudo iptables -A {} -s {} -m conntrack --ctstate NEW"
                     .format(SEEN, ip))
        for port in ports.get("swarm", ()):
            lines.append("sudo iptables -A {} -s {} -p tcp --dport {} "
                         "-m conntrack --ctstate NEW".format(SEEN, ip, port))
        # Replies on connections opened OUTWARD from this machine. With every
        # port shut this is the only way traffic can still arrive, so it is the
        # answer to "how are they still talking?". It cannot be narrowed to one
        # node: the return traffic lands on an ephemeral port, so it counts the
        # machine's nine nodes together.
        lines.append("sudo iptables -A {} -s {} -m conntrack "
                     "--ctstate ESTABLISHED,RELATED".format(SEEN, ip))
        for group in GROUPS:
            for port in ports.get(group, ()):
                lines.append("sudo iptables -A {} -s {} -p tcp --dport {}"
                             .format(SEEN, ip, port))
    return lines


def read_paths(machine, watched, ports, controller):
    """Read the counters back: {"<ip>": {"<group> <port>": packets, ...}}. Says
    who reached this node on which port during the operation just run."""
    if not machine.apply:
        return {}
    ok, out = machine.run("sudo iptables -L {} -v -n -x".format(SEEN), sudo=True)
    if not ok:
        return {"note": "the counters could not be read: {}".format(out.strip()[:120])}
    port_name = {}
    for group in GROUPS:
        for port in ports.get(group, ()):
            port_name[str(port)] = group
    who = dict((ip, {}) for ip in watched)
    for line in out.splitlines():
        fields = line.split()
        if not fields or not fields[0].isdigit():
            continue
        pkts = int(fields[0])
        source = next((f for f in fields if f in who), "")
        if not source or not pkts:
            continue
        match = re.search(r"dpt:(\d+)", line)
        fresh = "NEW" in line and "ESTABLISHED" not in line
        if "ESTABLISHED" in line:
            who[source]["replies to connections opened outward"] = pkts
        elif match and fresh:
            port = match.group(1)
            who[source]["FRESH connections to {} {}".format(
                port_name.get(port, "port"), port)] = pkts
        elif fresh:
            who[source]["fresh connections to this machine"] = pkts
        elif match:
            port = match.group(1)
            who[source]["{} {}".format(port_name.get(port, "port"), port)] = pkts
        else:
            who[source]["everything it sent"] = pkts
    return dict((ip, v) for ip, v in who.items() if v)


def show_paths(paths, controller):
    """One readable line per participant that reached this node."""
    if not paths:
        print("      nobody reached this node on any of its own ports")
        return
    for key in sorted(paths):
        value = paths[key]
        if not isinstance(value, dict):
            print("      {}".format(value))
            continue
        # "everything it sent" is the total; the named ports are what it reached.
        detail = ", ".join("{} ({} packets)".format(k, v)
                           for k, v in sorted(value.items())
                           if k != "everything it sent")
        label = "the controller" if key == controller else key
        print("      {} -> {}".format(label, detail or "{} packets, none of them to "
                                      "a port of this node".format(
                                          value.get("everything it sent", 0))))


def rules_for(profile, ports, controller, container, peers=()):
    """The exact shell the machine will run for one profile. Returned as a list
    of lines so --apply can run it and a dry run can print it."""
    _, _, hard, lan, peer_groups, _ = profile
    lines = ["sudo iptables -N {c} 2>/dev/null || sudo iptables -F {c}".format(c=CHAIN),
             "sudo iptables -C INPUT -j {c} 2>/dev/null || "
             "sudo iptables -I INPUT 1 -j {c}".format(c=CHAIN),
             # Never lock anything out: loopback, replies on connections already
             # accepted, and SSH come first and are always allowed.
             "sudo iptables -A {} -i lo -j ACCEPT".format(CHAIN),
             "sudo iptables -A {} -m conntrack --ctstate ESTABLISHED,RELATED "
             "-j ACCEPT".format(CHAIN),
             "sudo iptables -A {} -p tcp --dport 22 -j ACCEPT".format(CHAIN)]

    # A port open only to named peers: let those addresses in FIRST, then let
    # the drops below close the same port to every other address.
    for group in peer_groups:
        for ip in peers:
            for port in ports.get(group, ()):
                lines.append("sudo iptables -A {} -s {} -p tcp --dport {} -j ACCEPT"
                             .format(CHAIN, ip, port))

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


def apply_profile(machine, profile, ports, controller, container, peers=(),
                  watched=()):
    lines = rules_for(profile, ports, controller, container, peers)
    if not machine.apply:
        return lines
    # The counting chain goes on after the policy rules, then both counters are
    # zeroed, so what they read afterwards belongs to this operation alone.
    # counting_rules inserts its jump at the TOP of the policy chain, so the
    # order these lines are run in does not decide what is counted.
    lines = lines + counting_rules(ports, watched or peers) + [
        "sudo iptables -Z {}".format(CHAIN), "sudo iptables -Z {}".format(SEEN)]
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
    every hop crosses the network. Returns (under_test, sender, receiver, quorum)."""
    chosen = {}
    machines = sorted(nodes_by_machine)
    if wanted:
        ip = wanted.split(":")[0]
        if ip not in nodes_by_machine:
            sys.exit("ERROR: {} is not a pool machine in hosts.txt.".format(ip))
        match = [n for n in nodes_by_machine[ip] if n["host"] == wanted]
        if not match:
            sys.exit("ERROR: {} is not a node of {}.".format(wanted, ip))
        chosen["under_test"] = match[0]
        machines.remove(ip)

    for name in ("under_test", "sender", "receiver", "quorum"):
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
    (verdict, detail, pending). Verdicts: works / refused / cannot be driven /
    not delivered / not run. `pending` is set when the transfer was accepted but
    the receiver's database was itself closed by the profile, so whether it was
    credited can only be read once the ports reopen - see settle_delivery."""
    if not apply_changes:
        return "not run", "dry run - no transfer was made", None

    sender, receiver, quorum = roles_for(role, who)
    s_did, r_did = who["dids"][sender["host"]], who["dids"][receiver["host"]]
    q_did = who["dids"][quorum["host"]]

    status, message, result = rc.initiate_transaction(
        sender["host"], s_did, r_did, rbt=TRANSFER_RBT,
        memo="port-necessity {} {}".format(role, time.strftime("%H:%M:%S")))

    if not status:
        text = str(message or "")[:200]
        low = text.lower()
        if ("timed out" in low or "refused" in low or "unreachable" in low
                or "no route" in low or "connection" in low or not text):
            return ("cannot be driven" if role == "sender" else "fails",
                    "the API did not answer: {}".format(text or "no answer"), None)
        return "refused", text, None

    tx = ""
    if isinstance(result, dict):
        tx = str(result.get("transactionID") or result.get("TransactionID") or "")
    if not tx:
        return "not delivered", "accepted, but the node returned no transaction id", None

    # Delivered means credited to the receiver's DID on its own node - a
    # transactions row is not enough (db_client.received).
    deadline = time.time() + 60 + 0.1 * TRANSFER_RBT
    while time.time() < deadline:
        try:
            if db.received(receiver["host"], [(tx, r_did)]):
                return "works", "transaction {} credited".format(tx[:8]), None
        except Exception:
            # The profile closed this node's own database, so the lab cannot
            # read it right now. Judged after the ports reopen, never assumed.
            return ("pending", "accepted as {} - its database is closed, so delivery "
                    "is read once the ports reopen".format(tx[:8]),
                    (tx, receiver["host"], r_did))
        time.sleep(3)
    return "not delivered", "accepted as {} but never credited".format(tx[:8]), None


def settle_delivery(pending):
    """Read whether a pending transfer was credited, now the ports are open."""
    tx, host, did = pending
    deadline = time.time() + 60
    last = ""
    while time.time() < deadline:
        try:
            if db.received(host, [(tx, did)]):
                return "works", "transaction {} credited (read once the ports reopened)".format(tx[:8])
        except Exception as exc:
            last = str(exc)[:80]
        time.sleep(3)
    if last:
        return "not readable", "accepted as {} but its database still could not be " \
                               "read: {}".format(tx[:8], last)
    return "not delivered", "accepted as {} but never credited".format(tx[:8])


def pick_counterparties(nodes_by_machine, who, want):
    """`want` nodes to transact with, one per machine, on machines that are NOT
    the four participants'. Two reasons. Traffic from a node on the SAME machine
    goes over loopback, which is always accepted, so it could never need a port.
    And the four participants have been peered with this node for weeks: a fresh
    machine may have no connection to it at all, so one has to be MADE while the
    ports are shut - which is the whole question at scale."""
    taken = set(who[k]["machine"] for k in
                ("under_test", "sender", "receiver", "quorum"))
    out = []
    for machine in sorted(nodes_by_machine):
        if machine in taken:
            continue
        for node in nodes_by_machine[machine]:
            dids = dids_on(node["host"])
            if dids:
                out.append((node, dids[0]))
                break                     # one per machine, so traffic spreads
        if len(out) >= want:
            break
    return out


def run_at_scale(role, who, others):
    """The same operation, but one from every machine in `others` at the same
    instant. Returns (verdict, detail). A quorum pledges at least the value of
    every transfer it signs, so the signer is funded for all of them first."""
    under_test = who["under_test"]
    if role == "sender":
        # One node paying many: its own API drives every call, so this says
        # nothing about inbound ports that the single transfer did not.
        pairs = [(under_test, who["dids"][under_test["host"]], node, did)
                 for node, did in others]
        quorum, q_did = who["quorum"], who["dids"][who["quorum"]["host"]]
    elif role == "receiver":
        pairs = [(node, did, under_test, who["dids"][under_test["host"]])
                 for node, did in others]
        quorum, q_did = who["quorum"], who["dids"][who["quorum"]["host"]]
    else:
        receiver = who["receiver"]
        pairs = [(node, did, receiver, who["dids"][receiver["host"]])
                 for node, did in others]
        quorum, q_did = under_test, who["dids"][under_test["host"]]

    results, lock = [], threading.Lock()
    gate = threading.Barrier(len(pairs))

    def one(pair):
        s_node, s_did, r_node, r_did = pair
        try:
            gate.wait(timeout=120)
        except threading.BrokenBarrierError:
            pass
        status, message, result = rc.initiate_transaction(
            s_node["host"], s_did, r_did, rbt=TRANSFER_RBT,
            memo="port-necessity {} at scale".format(role))
        tx = ""
        if status and isinstance(result, dict):
            tx = str(result.get("transactionID") or result.get("TransactionID") or "")
        with lock:
            results.append({"from": s_node["host"], "to": r_node["host"],
                            "accepted": bool(status), "tx": tx,
                            "why": "" if status else str(message or "")[:120],
                            "receiver_host": r_node["host"], "r_did": r_did})

    with ThreadPoolExecutor(max_workers=len(pairs)) as pool:
        list(pool.map(one, pairs))

    accepted = [r for r in results if r["accepted"] and r["tx"]]
    refused = [r for r in results if not r["accepted"]]
    credited, pending = 0, []
    deadline = time.time() + 60 + 0.5 * len(accepted)
    left = list(accepted)
    while left and time.time() < deadline:
        for r in list(left):
            try:
                if db.received(r["receiver_host"], [(r["tx"], r["r_did"])]):
                    credited += 1
                    left.remove(r)
            except Exception:
                # The profile closed this receiver's own database. Read once the
                # ports reopen - never counted as a failure, which is what made
                # all-shut's receiver row read "fails" on 2026-12-24 when the
                # transfers had in fact been accepted and never checked.
                pending.append((r["tx"], r["receiver_host"], r["r_did"]))
                left.remove(r)
        if left:
            time.sleep(3)
    pending += [(r["tx"], r["receiver_host"], r["r_did"]) for r in left]

    total = len(pairs)
    detail = "{} of {} credited".format(credited, total)
    if refused:
        reasons = sorted(set(r["why"] for r in refused if r["why"]))
        detail += "; {} refused: {}".format(len(refused), clip(reasons))
    if pending:
        detail += "; {} still to read".format(len(pending))
    if credited == total:
        return "works", detail, []
    if refused and len(refused) == total and all(
            "timed out" in r["why"].lower() or "unreachable" in r["why"].lower()
            or "connection" in r["why"].lower() for r in refused):
        return ("cannot be driven" if role == "sender" else "fails"), detail, []
    if credited:
        return "partly", detail, pending
    if pending:
        return "not measured yet", detail, pending
    return "fails", detail, []


def settle_scale(verdict, detail, pending, total):
    """Read the pending ones now the ports are open, and settle the verdict."""
    credited = 0
    deadline = time.time() + 60 + 0.5 * len(pending)
    left = list(pending)
    while left and time.time() < deadline:
        for item in list(left):
            tx, host, did = item
            try:
                if db.received(host, [(tx, did)]):
                    credited += 1
                    left.remove(item)
            except Exception:
                pass
        if left:
            time.sleep(3)
    already = int(detail.split(" of ")[0]) if " of " in detail else 0
    total_credited = already + credited
    detail = "{} of {} credited ({} read once the ports reopened)".format(
        total_credited, total, credited)
    if left:
        detail += "; {} never credited".format(len(left))
    if total_credited == total:
        return "works", detail
    if total_credited:
        return "partly", detail
    return "fails", detail


def clip(reasons, width=160):
    text = " | ".join(reasons)
    return text if len(text) <= width else text[:width].rsplit(" ", 1)[0] + "..."


def read_pressure(machine):
    """How close the machine is to its limits. A connection evicted from the
    conntrack table is no longer ESTABLISHED, so the closed ports start to
    matter - which is how high load could change the port requirement."""
    if not machine.apply:
        return {}
    ok, out = machine.run(
        "cat /proc/sys/net/netfilter/nf_conntrack_count "
        "/proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null; "
        "ss -tanH 2>/dev/null | wc -l")
    if not ok:
        return {}
    numbers = [int(x) for x in out.split() if x.strip().isdigit()]
    if len(numbers) < 3:
        return {}
    return {"conntrack": numbers[0], "conntrack_max": numbers[1],
            "tcp_sockets": numbers[2]}


def cold_start(machine, node, role, hard, who):
    """Restart the node under test with this rung's ports ALREADY closed, so it
    has to make its peer connections from nothing. Returns (ok, why).

    A restart loses quorum setup, which lives in the node's memory and is armed
    through its API - so when the rung has closed the API to everyone, a quorum
    cannot be armed again and that role cannot be measured this way. Said
    plainly rather than measured wrongly."""
    ok, out = machine.run("sudo systemctl restart rubixgoplatform@{}"
                          .format(node["slot"]), timeout=120, sudo=True)
    if not ok:
        return False, "the node could not be restarted: {}".format(out.strip()[:120])
    # A normal start reaches "Server running" in about 15 seconds.
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(5)
        try:
            if dids_on(node["host"]):
                break
        except Exception:
            pass
    if role == "quorum":
        if "api" in hard:
            return False, ("the node was restarted, which loses quorum setup, and "
                           "this rung has closed its API to everyone - so it cannot "
                           "be armed again. The quorum role cannot be measured with "
                           "--restart-first past api-lan.")
        try:
            rc.quorum_setup(node["host"], who["dids"][node["host"]])
        except Exception as exc:
            return False, "could not arm the quorum again after the restart: {}".format(
                str(exc)[:100])
    return True, "restarted with the ports already closed"


def recovered(host):
    """After a rung that closed the swarm port: is the node still reachable by
    peers? A node whose IPFS restarted keeps answering its API but loses its
    p2p listener and can no longer be reached at all (core/ipfs_recovery.go),
    which would make every later rung fail for the wrong reason."""
    try:
        deaf, _ = fleet_health.deaf_nodes([host])
    except Exception as exc:
        print("   could not check whether {} can still be reached: {}".format(
            host, str(exc)[:80]))
        return True              # no evidence is not evidence of deafness
    if host in deaf:
        ip = host.split(":")[0]
        print("   !! {} IS NOW DEAF - {}".format(host, deaf[host]))
        print("      Its IPFS restarted while the swarm port was closed. Fix it with:")
        print("      bash ~/Desktop/rubix/rubix-lab/controller/restart-nodes.sh "
              "--host {} --force".format(ip))
        return False
    print("   {} still holds its p2p listener - peers can reach it again".format(host))
    return True


def roles_for(role, who):
    """Who sends, who receives and who signs this round. The node under test
    takes the named role; the spare node that normally holds it stands aside."""
    sender, receiver, quorum = who["sender"], who["receiver"], who["quorum"]
    if role == "sender":
        sender = who["under_test"]
    elif role == "receiver":
        receiver = who["under_test"]
    else:
        quorum = who["under_test"]
    return sender, receiver, quorum


def arm_quorum(who, nodes, floor):
    """Point `nodes` at the spare quorum and arm it, with the firewall open.

    The parcel is built and moved before the ladder starts, so there is no
    unit quorum yet - and a payment with no quorum on the payer's node is
    refused "failed to get quorum DID", which would look like a shaping
    failure. Quorum setup lives in the node's memory (core/quorum_initiator.go
    `c.qc`), so this is arming, not configuration."""
    quorum = who["quorum"]
    q_did = who["dids"][quorum["host"]]
    held = db.wallet_totals(quorum["host"], q_did).get(db.FREE, (0.0, 0))[0]
    if held < floor:
        rc.fund_did(quorum["host"], q_did, int(floor - held) + 2)
        print("      topped the quorum up to {} RBT from the faucet (it held {})"
              .format(floor, held))
    for node, _did in nodes:
        if node["host"] != quorum["host"]:
            rc.quorum_reset(node["host"], [q_did])
    rc.quorum_setup(quorum["host"], q_did)
    return q_did


def prepare(who, role, apply_changes, others=(), sender_floor=None,
            quorum_floor=None, also_point=()):
    """Arm the quorum and point every sender and receiver at it, with the
    firewall OPEN. Quorum setup lives in the node's memory and is done through
    its API, so it must happen before the ports close - that is the lab's own
    plumbing, not part of what is being measured.

    `sender_floor` and `quorum_floor` override what each must hold. A load
    window spends far more than one transfer: every payer makes hundreds of
    them, and the signer pledges at least the value of each and holds the
    pledge until the receiver spends onward (core/callback.go:14-19), so the
    whole window's value has to be in the signer's wallet before it starts."""
    if not apply_changes:
        return True, "dry run"
    sender, receiver, quorum = roles_for(role, who)
    q_did = who["dids"][quorum["host"]]

    # At scale the senders are the other machines, and the one quorum signing
    # for all of them pledges at least the value of every transfer.
    if others:
        if role == "sender":
            senders = [(sender, who["dids"][sender["host"]])]
            receivers = [node for node, _ in others]
        else:
            senders = list(others)
            receivers = [receiver]
        floor = QUORUM_FLOOR + TRANSFER_RBT * len(others)
    else:
        senders = [(sender, who["dids"][sender["host"]])]
        receivers = [receiver]
        floor = QUORUM_FLOOR
    if quorum_floor:
        floor = max(floor, quorum_floor)
    each = sender_floor if sender_floor else TRANSFER_RBT + 1

    try:
        # Each sender must be able to afford it and the quorum to pledge for all
        # of them, or a transfer is refused for an empty wallet and the rung
        # reads as a port problem when it is nothing of the kind.
        need = [(quorum, q_did, floor, "quorum")]
        need += [(n, d, each, "sender {}".format(n["host"]))
                 for n, d in senders]
        for node, did, want, what in need:
            held = db.wallet_totals(node["host"], did)
            free = held.get(db.FREE, (0.0, 0))[0]
            if free < want:
                rc.fund_did(node["host"], did, want)
                print("      topped the {} up to {} RBT from the faucet "
                      "(it held {})".format(what, want, free))
        # also_point: nodes that pay or receive outside the role's own pair -
        # the parcel's holder, and the node under test when it holds it. A node
        # whose quorum list still names an older signer would be refused.
        for node in [n for n, _ in senders] + list(receivers) + list(also_point):
            rc.quorum_reset(node["host"], [q_did])
        rc.quorum_setup(quorum["host"], q_did)
    except Exception as exc:
        return False, str(exc)[:160]
    return True, "quorum {} armed on {}, {} sender(s)".format(
        q_did[:12], quorum["host"], len(senders))


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def summarise_load(rows, parcel_setup=None):
    """Under load the run records what happened; it does not rule on it.

    So this is a table of facts: how much got through, what Rubix said when it
    did not, whether the lab ever reached the node at all, how hard the machine
    was pushed, and who arrived on which port. Which ports are compulsory is
    read off these rows, by a person."""
    print()
    print("=" * 78)
    print("What happened under load, rung by rung")
    print("=" * 78)
    print("   {:<12} {:<9} {:>10} {:>8} {:>7} {:>6} {:>7} {}".format(
        "PROFILE", "ROLE", "CREDITED", "REFUSED", "UNREACH", "SHORT", "QTOKENS", "BULK"))
    for row in rows:
        record = row.get("load")
        if not record:
            print("   {:<12} {:<9} {}".format(row["profile"], row["role"],
                                               row["verdict"]))
            continue
        cont = record["continuous"]
        bulk = record.get("bulk") or {}
        # The tight rungs close the receiver's own database, so most of a
        # window's deliveries can only be read once the ports reopen. Counting
        # only what was readable at the time is how the 2026-12-24 run called
        # eighteen credited transfers a failure.
        later = record.get("delivery_after_reopen") or {}
        credited = cont["credited"] + later.get("credited", 0)
        if not bulk.get("tokens_wanted"):
            bulk_text = "-"
        elif bulk.get("skipped"):
            bulk_text = "not sent"
        elif bulk.get("accepted"):
            bulk_text = "{} tokens in {}s, {}".format(
                bulk["tokens_wanted"], bulk.get("secs"),
                "credited" if bulk.get("credited") == "yes" else str(bulk.get("credited")))
        else:
            bulk_text = "refused"
        print("   {:<12} {:<9} {:>10} {:>8} {:>7} {:>6} {:>7} {}".format(
            row["profile"], row["role"],
            "{}/{}".format(credited, cont["attempted"]),
            cont["refused"], cont["never_reached_rubix"],
            cont.get("shortages", 0),
            row.get("quorum_free_tokens_before") if
            row.get("quorum_free_tokens_before") is not None else "-",
            bulk_text))

    print()
    print("   CREDITED counts what reached the receiver's DID on its own node, read")
    print("   after the ports reopened where the rung had closed the database itself.")
    print("   UNREACH counts only calls to the NODE UNDER TEST that went unanswered -")
    print("   the one kind a closed port can produce. A call to another machine that")
    print("   timed out is the lab's own path or a slow transfer, counted separately.")
    print("   SHORT counts refusals where the payer or the quorum had no token the")
    print("   planner could take; QTOKENS is the free tokens the signer held going in.")
    print("   A rung whose SHORT is large measured a wallet, not a port - raise")
    print("   --quorum-tokens and run it again.")
    print("   RSS peaks and conntrack are in the report's \"pressure\" per row.")
    gone = {}
    for row in rows:
        for payer in ((row.get("load") or {}).get("continuous", {})
                      .get("payers_dropped") or []):
            gone.setdefault(payer["host"], set()).add(row["profile"])
    if gone:
        print()
        print("   Machines dropped mid-window for want of a token they could spend -")
        print("   their own wallet, nothing to do with these ports:")
        for host in sorted(gone):
            print("      {} - in rung(s): {}".format(host, ", ".join(sorted(gone[host]))))
    if parcel_setup and parcel_setup.get("asked_for") and not parcel_setup.get("built"):
        print()
        print("   BULK reads \"not sent\" in every rung because the parcel of {} part"
              .format(parcel_setup["asked_for"]))
        print("   tokens was never built. Where its set-up stopped:")
        for step in parcel_setup.get("stages") or []:
            print("      {} {} - {}".format(
                "ok  " if step["ok"] else "STOP", step["stage"], step["note"]))
        if not parcel_setup.get("stages"):
            print("      nothing was attempted - the run was not --apply, or "
                  "--bulk-tokens was 0.")
    known = {}
    for row in rows:
        for group in ((row.get("load") or {}).get("continuous", {}).get("reasons") or []):
            if group["known_issue"]:
                known[group["known_issue"]] = known.get(group["known_issue"], 0) + group["count"]
    if known:
        print()
        print("   Refusals that are known Rubix issues, not port findings:")
        for name, count in sorted(known.items(), key=lambda kv: -kv[1]):
            print("      x{} {}".format(count, name))
    reached, tried = {}, {}
    for row in rows:
        for who_ip, detail in (row.get("path") or {}).items():
            if not isinstance(detail, dict):
                continue
            for port_name, packets in detail.items():
                if port_name.startswith("replies") or port_name.startswith("everything"):
                    continue
                if port_name.startswith("fresh connections to this"):
                    continue
                if port_name.startswith("FRESH"):
                    # A peer opening a connection of its own - counted whether the
                    # rung let it through or dropped it, because the counting
                    # chain sits above both. This is the reading for what a node
                    # needs to JOIN, as against to keep working.
                    name = port_name[len("FRESH connections to "):]
                    seen = tried.setdefault(name, {"rungs": set(), "packets": 0,
                                                   "addresses": set()})
                    seen["rungs"].add(row["profile"])
                    seen["packets"] += packets
                    seen["addresses"].add(who_ip)
                    continue
                reached.setdefault(port_name, set()).add(row["profile"])
    print()
    if reached:
        print("   Ports of the node that anything arrived ON, inbound, during the run:")
        for port_name in sorted(reached):
            print("      {} - in rung(s): {}".format(
                port_name, ", ".join(sorted(reached[port_name]))))
    else:
        print("   Nothing arrived on any port of the node itself in any rung: every")
        print("   packet came back on a connection the node had opened outward.")
    if tried:
        print()
        print("   Ports a peer tried to OPEN a connection to (counted above the rung's")
        print("   own accept and drop, so a rung that closed the port still shows them):")
        for name in sorted(tried, key=lambda k: -tried[k]["packets"]):
            seen = tried[name]
            print("      {} - {} packets from {} address(es), in rung(s): {}".format(
                name, seen["packets"], len(seen["addresses"]),
                ", ".join(sorted(seen["rungs"]))))
    return {}


def watch_fullnodes(watchers, profiles, rotations, who, others, parcel,
                    args, password, say=print):
    """Put every fullnode under a DIFFERENT port state and run one window of
    fleet traffic past all of them at once.

    `watchers` is [{"node", "machine", "ports", "container", "controller"}] -
    one per fullnode, each with its own snapshot. The load is pool machines
    paying a pool node, exactly as the receiver rung at scale: no fullnode is a
    participant, because a fullnode never is. What is measured is whether each
    still recorded what the fleet published.

    Nothing restarts a fullnode and nothing writes to its database. A fullnode
    carries the whole chain's history, is slow to come back, and Rubix's
    shutdown path can kill the machine's other IPFS daemons
    (`core/shutdown_manager.go`) - so a cold start is not something to do to
    one in passing."""
    rows = []
    try:
        for watcher in watchers:
            watcher["machine"].snapshot()

        for rotation in range(1, rotations + 1):
            # Rotate which fullnode holds which state, so a fullnode that is
            # simply slower than its fellows cannot be mistaken for a rung's
            # doing. With four of each, four rotations put every fullnode in
            # every state.
            assignment = []
            for position, watcher in enumerate(watchers):
                profile = profiles[(position + rotation - 1) % len(profiles)]
                assignment.append((watcher, profile))

            say("\n-- rotation {} of {}".format(rotation, rotations))
            for watcher, profile in assignment:
                say("   {:<22} {:<12} {}".format(
                    watcher["node"]["host"], profile[0], profile[1]))
            if not any(p[0] == "open" for _w, p in assignment):
                say("   WARNING: no fullnode is left open in this rotation. The four "
                    "fullnodes are")
                say("            the fleet's bootstrap list, so a node restarting now "
                    "would find none.")

            # The quorum signing for the whole fleet, and every payer, funded
            # with the firewall still open - the lab's plumbing, never measured.
            per_machine = max(1, int(args.window / max(args.gap, 0.5)))
            ok, detail = prepare(who, "receiver", args.apply, others,
                                 round(per_machine / 4.0 + 10, 3),
                                 float(args.quorum_tokens),
                                 [parcel["holder"]] if parcel else ())
            if not ok:
                rows.append({"rotation": rotation, "published": 0,
                             "fullnodes": [{"host": w["node"]["host"],
                                            "profile": p[0], "recorded": None,
                                            "note": "the load could not be set up: "
                                                    + detail}
                                           for w, p in assignment]})
                say("   NOT RUN - {}".format(detail))
                continue

            use_parcel = None
            if parcel:
                okp, note = load_ops.ensure_parcel("receiver", who, parcel, 0)
                say("   parcel: {}".format(note))
                use_parcel = parcel if okp else None

            applied = []
            for watcher, profile in assignment:
                try:
                    apply_profile(watcher["machine"], profile, watcher["ports"],
                                  watcher["controller"], watcher["container"],
                                  watcher["peers"], watcher["peers"])
                    applied.append((watcher, profile))
                except Exception as exc:
                    say("   could not close ports on {}: {}".format(
                        watcher["node"]["host"], str(exc)[:160]))
                    open_up(watcher["machine"])

            samplers = []
            for watcher, _profile in applied:
                sampler = load_ops.Sampler(
                    [(watcher["machine"], watcher["node"]["slot"],
                      watcher["node"]["host"])])
                sampler.start()
                samplers.append((watcher, sampler))
            began = time.time()
            try:
                record, waiting = load_ops.run_under_load(
                    "receiver", who, others, use_parcel, args.window, args.gap,
                    roles_for, say=say, collect_tx=True)
            finally:
                pressure = {}
                for watcher, sampler in samplers:
                    pressure[watcher["node"]["host"]] = sampler.stop()

            # Read the counters BEFORE reopening: open_up puts the snapshot
            # back and the counting chain goes with it.
            paths = {}
            for watcher, _profile in applied:
                paths[watcher["node"]["host"]] = read_paths(
                    watcher["machine"], watcher["peers"], watcher["ports"],
                    watcher["controller"])
            for watcher, _profile in applied:
                open_up(watcher["machine"])

            tx_ids = (record["continuous"].pop("tx_ids", None) or [])
            later = load_ops.settle_pending(waiting)
            record["delivery_after_reopen"] = later
            published = len(tx_ids)
            say("   the window published {} transfer(s); asking each fullnode "
                "what it recorded".format(published))

            seen_rows = []
            for watcher, profile in assignment:
                host = watcher["node"]["host"]
                entry = {"host": host, "profile": profile[0],
                         "closed_to_everyone": list(profile[2]),
                         "closed_to_the_network": list(profile[3]),
                         "open_to_peers_only": list(profile[4])}
                if not any(w is watcher for w, _p in applied):
                    entry["recorded"] = None
                    entry["note"] = "its ports were never closed - see above"
                    seen_rows.append(entry)
                    continue
                try:
                    first, final, waited = load_ops.fullnode_catch_up(
                        host, tx_ids, wait=args.fullnode_wait, say=say)
                    entry["recorded_at_first_read"] = None if first < 0 else first
                    entry["recorded"] = final
                    entry["caught_up_after_s"] = waited
                    entry["missed"] = published - final
                except Exception as exc:
                    entry["recorded"] = None
                    entry["note"] = "its database could not be read: {}".format(
                        str(exc)[:160])
                entry["path"] = paths.get(host) or {}
                entry["arrived_on"] = sorted(
                    name for detail in entry["path"].values()
                    if isinstance(detail, dict) for name in detail
                    if not name.startswith(("replies", "everything", "fresh")))
                entry["pressure"] = pressure.get(host) or {}
                entry["kernel_kills"] = load_ops.oom_since(
                    watcher["machine"], began) if args.apply else []
                seen_rows.append(entry)
                say("      {:<22} {:<12} recorded {} of {}{}".format(
                    host, profile[0],
                    entry.get("recorded"), published,
                    "" if entry.get("recorded") == published else "  <-- short"))

            rows.append({"rotation": rotation, "published": published,
                         "load": record, "fullnodes": seen_rows})
    finally:
        for watcher in watchers:
            watcher["machine"].restore()
    return rows


def summarise_fullnodes(rows):
    """What each fullnode recorded, rung by rung. Facts, no verdict."""
    print()
    print("=" * 78)
    print("What each fullnode recorded while its ports were closed")
    print("=" * 78)
    print("   {:<10} {:<22} {:<12} {:>9} {:>9} {:>7} {}".format(
        "ROTATION", "FULLNODE", "PROFILE", "RECORDED", "PUBLISHED", "LAG s", "ARRIVED ON"))
    for row in rows:
        for seen in row["fullnodes"]:
            arrived = ", ".join(seen.get("arrived_on") or []) or "-"
            print("   {:<10} {:<22} {:<12} {:>9} {:>9} {:>7} {}".format(
                row["rotation"], seen["host"], seen["profile"],
                seen.get("recorded", "-"), row["published"],
                seen.get("caught_up_after_s", "-"), arrived[:40]))
    print()
    print("   RECORDED is rows in this fullnode's own fullnode_transactions or")
    print("   fullnode_invalid_transactions for the transactions THIS window made,")
    print("   read after the ports reopened (a tight rung closes its database too).")
    print("   Rejected counts as recorded: the fullnode saw it and ruled on it.")
    print("   PUBLISHED is how many transfers the fleet actually got through, so")
    print("   every fullnode in a rotation is judged against the same stream.")
    print("   LAG is how long after the window it took to record them all.")
    print("   A fullnode is normally some way behind - it validates with about")
    print("   NumCPU/2 workers and retries three times ~6s apart. Being behind is a")
    print("   reading; the question is whether a rung made it worse than the open one.")
    missed = [(r["rotation"], s["host"], s["profile"], r["published"] - s.get("recorded", 0))
              for r in rows for s in r["fullnodes"]
              if isinstance(s.get("recorded"), int) and s["recorded"] < r["published"]]
    if missed:
        print()
        print("   Transactions a fullnode never recorded:")
        for rotation, host, profile, gap in missed:
            print("      rotation {} {} ({}) missed {}".format(rotation, host, profile, gap))
    unread = [(r["rotation"], s["host"], s["profile"], s.get("note", ""))
              for r in rows for s in r["fullnodes"]
              if not isinstance(s.get("recorded"), int)]
    if unread:
        print()
        print("   Fullnodes whose record could not be read at all:")
        for rotation, host, profile, note in unread:
            print("      rotation {} {} ({}) - {}".format(rotation, host, profile, note))
    return {}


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
    p.add_argument("--scale", type=int, default=1, metavar="N",
                   help="transact with N machines at the same instant instead of "
                        "one, each of them NOT one of the four participants - so "
                        "connections that may never have existed have to be made "
                        "while the ports are shut.")
    p.add_argument("--load", action="store_true",
                   help="run each rung as a WINDOW of continuous transfers from "
                        "every machine at once, plus one bulk transfer carrying "
                        "--bulk-tokens part tokens, instead of a single 1 RBT "
                        "transfer. This is what finds a port that only matters "
                        "under load: a connection evicted from conntrack is no "
                        "longer ESTABLISHED, and a part token makes the quorum "
                        "fetch the parent's genesis from nodes that were never "
                        "peers.")
    p.add_argument("--window", type=int, default=420, metavar="SECONDS",
                   help="how long each rung and role is kept under load "
                        "(default 420 - eight windows is about an hour)")
    p.add_argument("--gap", type=float, default=3.0, metavar="SECONDS",
                   help="seconds each machine waits between its continuous "
                        "transfers (default 3)")
    p.add_argument("--bulk-tokens", type=int, default=1000, metavar="N",
                   help="part tokens in the one bulk transfer per window "
                        "(default 1000 = 100 RBT at 0.1 a token). 0 to skip it.")
    p.add_argument("--quorum-tokens", type=int, default=1500, metavar="N",
                   help="free RBT the signing quorum is topped up to before every "
                        "load window (default 1500). Counted in tokens, not value: "
                        "every pledge holds at least one token until the receiver "
                        "spends onward, so a quorum needs roughly one per transfer "
                        "it signs. Too low and a rung measures its empty wallet "
                        "instead of its ports.")
    p.add_argument("--parts-bank", default="", metavar="IP:PORT",
                   help="a node whose first DID already holds the part tokens "
                        "the parcel is built from. Without it one is looked for "
                        "among the participants and, failing that, shaped - "
                        "which costs hundreds of small transfers, once.")
    p.add_argument("--max-rbt", type=float, default=20000, metavar="RBT",
                   help="refuse to start if the run would draw more than this "
                        "from the faucet (default 20000)")
    p.add_argument("--fullnodes", action="store_true",
                   help="measure the FULLNODES instead of a pool node. Every "
                        "fullnode takes a different port state during the SAME "
                        "window of fleet traffic, so all four are read against one "
                        "stream, with one left open as the control and as the "
                        "fleet's bootstrap peer. Judged on what each recorded in "
                        "its own fullnode_transactions - a fullnode holds no DID "
                        "and signs nothing, so it has one job, not three roles. "
                        "Nothing is restarted and nothing is written to its "
                        "database. Implies --load.")
    p.add_argument("--rotations", type=int, default=1, metavar="N",
                   help="with --fullnodes, how many windows to run, rotating which "
                        "fullnode holds which port state (default 1). Four puts "
                        "every fullnode in every state, so a fullnode that is "
                        "simply slower cannot be mistaken for a rung's doing.")
    p.add_argument("--fullnode-wait", type=int, default=180, metavar="SECONDS",
                   help="with --fullnodes, how long to let a fullnode catch up "
                        "after a window before its record is counted (default 180). "
                        "A fullnode is normally behind - it validates with about "
                        "NumCPU/2 workers and retries three times ~6s apart.")
    p.add_argument("--restart-first", action="store_true",
                   help="restart the node under test before each rung, with that "
                        "rung's ports already closed, to measure what it needs to "
                        "JOIN rather than to keep working. Its shutdown can kill "
                        "the machine's other nodes' IPFS daemons "
                        "(core/shutdown_manager.go), so use it deliberately.")
    p.add_argument("--sudo-pass-file", default="", metavar="PATH",
                   help="read the machines' sudo password from this file, which only "
                        "you may be able to read (chmod 600, kept outside the repo). "
                        "Without it the password is asked for and never stored.")
    p.add_argument("--hosts", default=fleet_inventory.HOSTS_PATH, metavar="FILE")
    args = p.parse_args()

    # A fullnode is not driven by a client and does not sign, so the three
    # roles do not apply to it; the four of them share one window instead.
    if args.fullnodes:
        args.load = True
        if args.profiles == ",".join(p[0] for p in PROFILES):
            args.profiles = ",".join(FULLNODE_PROFILES)

    wanted = [n.strip() for n in args.profiles.split(",") if n.strip()]
    profiles = [p for p in PROFILES if not wanted or p[0] in wanted]
    if wanted:
        unknown = set(wanted) - set(p[0] for p in PROFILES)
        if unknown:
            sys.exit("ERROR: unknown profile(s): {}. Known: {}".format(
                ", ".join(sorted(unknown)), ", ".join(p[0] for p in PROFILES)))
    roles = [r.strip() for r in args.roles.split(",") if r.strip()]

    # Load needs machines to put the load on. One machine transacting is not
    # load, so --load without --scale picks ten.
    if args.load and args.scale < 2:
        args.scale = 10

    # What the run will draw from the faucet, before it starts. Every RBT a
    # test DID holds comes from the faucet DID by transfer, and a quorum holds
    # each pledge until the receiver spends onward - so the window's whole
    # value has to be funded, window after window.
    draw = 0.0
    if args.load:
        per_machine = max(1, int(args.window / max(args.gap, 0.5)))
        continuous = per_machine * args.scale * load_ops.PART_RBT
        bulk = load_ops.parcel_amount(args.bulk_tokens)
        # In the fullnode watch every fullnode takes a state in the SAME window,
        # so a rotation is one window - not one per rung.
        windows = args.rotations if args.fullnodes else len(profiles) * len(roles)
        # The quorum is topped up to a token count before every window, because
        # its pledges are held; the first window pays for most of it and the
        # rest replaces what stayed pledged.
        quorum_draw = args.quorum_tokens + 0.5 * args.quorum_tokens * (windows - 1)
        draw = (continuous + bulk) * windows + bulk * 2 + quorum_draw
        print("   a window is about {} transfers of {} RBT from each of {} machines"
              .format(per_machine, load_ops.PART_RBT, args.scale))
        print("   {} window(s) of {}s: about {:.0f} minutes of load, and up to about "
              "{:.0f} RBT drawn from the faucet".format(
                  windows, args.window, windows * args.window / 60.0, draw))
        if windows > 10:
            print("   NOTE: that is {} rung(s) x {} role(s). Only the tight rungs can "
                  "change the".format(len(profiles), len(roles)))
            print("         answer, and the sender role cannot be driven past api-shut: "
                  "for about")
            print("         an hour, use --profiles api-shut,swarm-only,swarm-peers,"
                  "all-shut --roles receiver,quorum")
        if draw > args.max_rbt:
            sys.exit("ERROR: that would draw about {:.0f} RBT, over the --max-rbt "
                     "limit of {:.0f}.\n       Shorten --window, widen --gap, lower "
                     "--scale, or raise --max-rbt.".format(draw, args.max_rbt))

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
    for name in ("under_test", "sender", "receiver", "quorum"):
        node = who[name]
        dids = dids_on(node["host"])
        who["dids"][node["host"]] = dids[0]
        print("   {:<11} {:<22} slot {}  DID {}".format(
            name, node["host"], node["slot"], dids[0][:16]))

    under_test = who["under_test"]
    ports = ports_of(under_test)
    print("\n   the node under test is {} - its own ports:".format(under_test["host"]))
    for group in GROUPS:
        print("      {:<9} {}".format(group, ", ".join(str(x) for x in ports[group])))

    password = read_password(args.sudo_pass_file) if args.apply else ""
    machine = Machine(under_test["machine"], args.apply, password)
    if args.apply:
        ok, why = machine.can_sudo()
        if not ok:
            sys.exit("ERROR: could not get root on {} - nothing was changed.\n"
                     "       {}".format(under_test["machine"], why))
        print("   sudo works on {} - the password is held for this run only".format(
            under_test["machine"]))
        run_lock.take("port_necessity.py", by="a terminal", node=under_test["host"])

    controller = machine.controller_ip() if args.apply else "<the controller>"
    container = machine.container_ip(under_test["container"]) if args.apply else "<the DB container>"
    print("\n   the controller reaches this machine as {}".format(controller))
    print("   its Postgres container {} is {}".format(
        under_test["container"], container or "not readable - the DB cannot be closed"))

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *a: (machine.restore(), sys.exit(130)))

    # The machines this node transacts with, for the rung that opens its swarm
    # port to them and to nobody else.
    peers = sorted(set(who[k]["machine"] for k in ("sender", "receiver", "quorum")))
    print("   it transacts with {}".format(", ".join(peers)))

    others = []
    if args.scale > 1:
        others = pick_counterparties(nodes_by_machine, who, args.scale)
        if len(others) < 2:
            sys.exit("ERROR: --scale {} needs machines other than the four "
                     "participants' and only {} had a node with a DID."
                     .format(args.scale, len(others)))
        if len(others) < args.scale:
            print("   NOTE: asked for {} machines at once, {} were available"
                  .format(args.scale, len(others)))
        print("\n   At scale: {} machine(s) transacting at the same instant, none of"
              .format(len(others)))
        print("   them one of the four above - so a connection to this node may never")
        print("   have existed and has to be made while the ports are shut:")
        print("      {}".format(", ".join(n["host"] for n, _ in others)))
    if args.restart_first:
        print("\n   --restart-first: the node is restarted with each rung's ports")
        print("   already closed, so it must make its peer connections from nothing.")

    # The bulk parcel: a wallet of nothing but 0.1 tokens, so ONE transfer of
    # 100 RBT carries a thousand of them. Built with the ports open, before the
    # ladder, and moved to the rung's payer between rungs - set-up, never part
    # of what a rung measures.
    parcel = None
    # Every stage of the parcel's set-up is recorded, not only printed: when the
    # bulk transfer does not happen, the reason has to be IN the report.
    parcel_setup = {"asked_for": args.bulk_tokens if args.load else 0,
                    "built": False, "stages": []}

    def setup_step(stage, ok, note):
        parcel_setup["stages"].append(
            {"stage": stage, "ok": bool(ok), "note": str(note)[:400]})

    if args.load and args.bulk_tokens and args.apply:
        # The bank must hold more than it hands over, and the holder more than
        # it sends: a wallet holding exactly what it pays cannot pay it
        # (R-05, parts.go sums the values as float64). So two margins.
        need = args.bulk_tokens + 2 * load_ops.PARCEL_SPARE
        print("\n   The bulk parcel: {} part tokens of {} = {} RBT in one transfer."
              .format(args.bulk_tokens, load_ops.GRAIN,
                      load_ops.parcel_amount(args.bulk_tokens)))
        candidates = [(who[k], who["dids"][who[k]["host"]])
                      for k in ("sender", "receiver", "under_test")]
        if args.parts_bank:
            named = next((n for ns in nodes_by_machine.values() for n in ns
                          if n["host"] == args.parts_bank), None)
            if not named:
                sys.exit("ERROR: --parts-bank {} is not a node in the layout."
                         .format(args.parts_bank))
            named_dids = dids_on(named["host"])
            if not named_dids:
                sys.exit("ERROR: --parts-bank {} has no DID.".format(args.parts_bank))
            candidates.insert(0, (named, named_dids[0]))

        # Nothing has a quorum yet - the ladder arms one per rung - so arm the
        # spare quorum for the shaping and the hand-over, and point every
        # wallet that will pay at it.
        try:
            arm_quorum(who, candidates, QUORUM_FLOOR + need * load_ops.GRAIN * 2)
            setup_step("arm the quorum for the parcel work", True,
                       "armed {}".format(who["quorum"]["host"]))
        except Exception as exc:
            setup_step("arm the quorum for the parcel work", False, str(exc)[:200])
            sys.exit("ERROR: could not arm a quorum for the parcel work: {}"
                     .format(str(exc)[:200]))

        bank, bank_did, held, note = load_ops.find_parts_bank(candidates, need)
        print("      {}".format(note))
        setup_step("look for a wallet already holding {} part tokens".format(need),
                   bool(bank), note)
        if not bank:
            bank, bank_did = candidates[0]
            sink = who["receiver"] if bank["host"] != who["receiver"]["host"] \
                else who["sender"]
            ok, note = load_ops.shape_parts_bank(
                bank, bank_did, sink, who["dids"][sink["host"]], need,
                who["dids"][who["quorum"]["host"]], say=print)
            print("      {}".format(note))
            setup_step("shape a parts bank on {}".format(bank["host"]), ok, note)
            if not ok:
                print("      NOTE: the parcel could not be built, so the windows will "
                      "run with their continuous load only.")
                bank = None
        if bank:
            # The holder is the spare sender, which is a participant - so on the
            # rung that opens the swarm port to the machines this node transacts
            # with, the parcel comes from an address that rung allows.
            holder, holder_did = who["sender"], who["dids"][who["sender"]["host"]]
            if holder["host"] == bank["host"]:
                holder_did = bank_did
            parcel = {"tokens": args.bulk_tokens, "holder": holder,
                      "did": holder_did, "bank": bank, "bank_did": bank_did}
            okp, note, _tx = load_ops.place_parcel(
                bank, bank_did, holder, holder_did,
                args.bulk_tokens + load_ops.PARCEL_SPARE,
                who["dids"][who["quorum"]["host"]])
            print("      {}".format(note))
            setup_step("hand the parcel to {}".format(holder["host"]), okp, note)
            if not okp:
                print("      NOTE: the windows will run with their continuous load only.")
                parcel = None
            else:
                parcel_setup["built"] = True
                parcel_setup["bank"] = bank["host"]
                parcel_setup["holder"] = holder["host"]
                print("      the parts bank is {} (DID {}); the parcel is held by {}"
                      .format(bank["host"], bank_did[:16], holder["host"]))

    # Every address whose traffic to this node is counted: the participants, the
    # machines transacting at scale, and the controller.
    watched = sorted(set(peers) | set(n["host"].split(":")[0] for n, _ in others)
                     | {controller})

    # The same in every rung, so they are shown once rather than eight times.
    print("\n   Counting rules, added in EVERY rung so the communication path can be")
    print("   read afterwards. They have no -j target, so they count the packets they")
    print("   match and fall through - nothing about the rung changes. {} address(es)"
          .format(len(watched)))
    if args.scale > 1:
        print("      (one block each for {}, shown in full in a dry run)"
              .format(", ".join(watched[:3]) + ", ..."))
    else:
        for line in counting_rules(ports, watched):
            print("      {}".format(line))

    # ---- the fullnode watch: four fullnodes, four port states, one window ----
    if args.fullnodes:
        fn_entries = [h for h in hosts if h["role"] == "fullnode"]
        if not fn_entries:
            sys.exit("ERROR: hosts.txt names no fullnode machine.")
        # Every address whose traffic to a fullnode is worth counting: the
        # machines publishing the transactions, the four participants, the
        # controller and the other fullnodes.
        fleet_addrs = sorted(set(peers)
                             | set(n["host"].split(":")[0] for n, _ in others)
                             | set(h["host"] for h in fn_entries)
                             | {controller})
        watchers = []
        for entry in fn_entries:
            nodes = fleet_inventory.nodes_of(entry, layout)
            if not nodes:
                continue
            node = nodes[0]
            if not alive(node["host"]):
                print("   NOTE: fullnode {} does not answer - left out of the watch"
                      .format(node["host"]))
                continue
            fn_machine = Machine(node["machine"], args.apply, password)
            if args.apply:
                ok, why = fn_machine.can_sudo()
                if not ok:
                    sys.exit("ERROR: could not get root on fullnode {} - nothing "
                             "was changed.\n       {}".format(node["machine"], why))
            watchers.append({
                "node": node, "machine": fn_machine, "ports": ports_of(node),
                "controller": (fn_machine.controller_ip() if args.apply
                               else "<the controller>"),
                "container": (fn_machine.container_ip(node["container"])
                              if args.apply else "<the DB container>"),
                "peers": [a for a in fleet_addrs if a != node["machine"]]})
        if not watchers:
            sys.exit("ERROR: no fullnode could be reached.")

        print("\n   The fullnode watch: {} fullnode(s), each in a different port "
              "state".format(len(watchers)))
        print("   during the SAME window, so all are read against one stream of")
        print("   traffic. One stays open as the control and as a bootstrap peer.")
        print("   The load is {} pool machine(s) paying {} - no fullnode takes part,"
              .format(len(others), under_test["host"]))
        print("   because a fullnode never does: it only records what is published.")
        for watcher in watchers:
            print("      {:<22} slot {}  ports swarm {} api {} db {}".format(
                watcher["node"]["host"], watcher["node"]["slot"],
                watcher["ports"]["swarm"][0], watcher["ports"]["api"][0],
                watcher["ports"]["db"][0]))
        if len(watchers) < len(profiles):
            print("   NOTE: {} state(s) for {} fullnode(s) - run --rotations {} to "
                  "cover them all".format(len(profiles), len(watchers),
                                          len(profiles)))

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *a: ([w["machine"].restore() for w in watchers],
                                           sys.exit(130)))

        fn_rows = watch_fullnodes(watchers, profiles, max(1, args.rotations),
                                  who, others, parcel, args, password)
        if args.apply:
            summarise_fullnodes(fn_rows)
            stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            out = os.path.join(REPO, "reports", "json",
                               "port-necessity-fullnodes_{}.json".format(stamp))
            with open(out, "w", encoding="utf-8") as fh:
                json.dump({"mode": "fullnodes",
                           "fullnodes": [w["node"]["host"] for w in watchers],
                           "ports": dict((w["node"]["host"], w["ports"])
                                         for w in watchers),
                           "load_machines": [n["host"] for n, _ in others],
                           "receiver": under_test["host"],
                           "controller": controller,
                           "load": {"window_s": args.window, "gap_s": args.gap,
                                    "machines_at_once": len(others),
                                    "bulk_tokens": args.bulk_tokens,
                                    "part_rbt": load_ops.PART_RBT,
                                    "rotations": max(1, args.rotations),
                                    "parcel_setup": parcel_setup,
                                    "faucet_draw_projected": round(draw)},
                           "rows": fn_rows},
                          fh, indent=2, sort_keys=True)
            print("\nReading written to {}".format(out))
        else:
            print("\nNothing was changed. Add --apply to run the watch for real.")
        return

    rows = []
    try:
        machine.snapshot()
        for profile in profiles:
            name, what, hard, lan, peer_groups, expected = profile
            print("\n-- {} : {}".format(name, what))
            for role in roles:
                sender_floor = quorum_floor = None
                if args.load:
                    # A window is counted in TOKENS, not RBT. Every pledge holds
                    # at least one token until the receiver spends onward
                    # (core/callback.go:14-19), so a quorum signing a sustained
                    # stream needs about one token per transfer - value says
                    # nothing. On 2026-12-29 the quorum was funded 430 RBT,
                    # signed 394 transfers across the first windows, and then
                    # refused 4,333 with "lockSelectedTokens: no tokens
                    # provided": the tight rungs measured its empty wallet, not
                    # its ports. prepare() runs with the ports still open, so
                    # the top-up reaches the node under test as well.
                    per_machine = max(1, int(args.window / max(args.gap, 0.5)))
                    sender_floor = round(per_machine / 4.0 + 10, 3)
                    quorum_floor = float(args.quorum_tokens)
                also_point = []
                if args.load and parcel:
                    also_point = [parcel["holder"], under_test]
                ok, detail = prepare(who, role, args.apply, others,
                                     sender_floor, quorum_floor, also_point)
                if not ok:
                    rows.append({"profile": name, "role": role,
                                 "expected": expected.get(role, "?"),
                                 "verdict": "not run", "detail": detail})
                    print("   {:<9} NOT RUN - {}".format(role, detail))
                    continue
                # What the signer has to pledge WITH, read while its database
                # is still reachable. A window that ends in "no tokens
                # provided" is read against this number, so an empty wallet is
                # never mistaken for a closed port.
                quorum_tokens_before = None
                if args.load and args.apply:
                    _, _, _q = roles_for(role, who)
                    try:
                        free = db.wallet_totals(_q["host"], who["dids"][_q["host"]])
                        quorum_tokens_before = int(free.get(db.FREE, (0.0, 0))[1])
                        print("      the signer {} holds {} free token(s) to pledge with"
                              .format(_q["host"], quorum_tokens_before))
                    except Exception as exc:
                        print("      the signer's wallet could not be read: {}"
                              .format(str(exc)[:120]))
                # The parcel goes to this rung's payer with the ports still
                # open, and any whole token the funding above left in that
                # wallet is moved off - selection would spend it first and the
                # "thousand token" transfer would quietly carry a hundred.
                parcel_note, use_parcel = "", None
                if args.load and parcel:
                    # As sender the node under test pays the window's continuous
                    # load out of the same wallet the parcel sits in.
                    spare_for_load = per_machine if role == "sender" else 0
                    okp, parcel_note = load_ops.ensure_parcel(
                        role, who, parcel, spare_for_load)
                    print("      parcel: {}".format(parcel_note))
                    use_parcel = parcel if okp else None
                    if not okp:
                        print("      the bulk transfer is skipped this window - the "
                              "continuous load still runs")
                lines = apply_profile(machine, profile, ports, controller,
                                      container, peers, watched)
                if not args.apply:
                    if role == roles[0]:
                        for line in lines:
                            print("      {}".format(line))
                    rows.append({"profile": name, "role": role,
                                 "expected": expected.get(role, "?"),
                                 "verdict": "not run", "detail": "dry run"})
                    continue
                # A real cold start: the ports are already shut, so the node has
                # to make its peer connections again from nothing.
                if args.restart_first:
                    cold, cold_why = cold_start(machine, under_test, role, hard, who)
                    if not cold:
                        open_up(machine)
                        rows.append({"profile": name, "role": role,
                                     "expected": expected.get(role, "?"),
                                     "verdict": "not run", "detail": cold_why})
                        print("   {:<9} NOT RUN - {}".format(role, cold_why))
                        continue
                record, began = None, time.time()
                if args.load:
                    # Watch the machines while the window runs: conntrack,
                    # because an evicted connection is the one way a closed
                    # port starts to matter, and Rubix's own memory, because a
                    # quorum signing for a thousand tokens can be killed for it
                    # (R-03) - which must never be read as a port finding.
                    _s, _r, _q = roles_for(role, who)
                    watch = [(machine, under_test["slot"], under_test["host"])]
                    if _q["machine"] != under_test["machine"]:
                        watch.append((Machine(_q["machine"], args.apply, password),
                                      _q["slot"], _q["host"]))
                    sampler = load_ops.Sampler(watch)
                    sampler.start()
                    try:
                        record, waiting = load_ops.run_under_load(
                            role, who, others, use_parcel, args.window, args.gap,
                            roles_for, say=print)
                    finally:
                        pressure = sampler.stop()
                    verdict, why = "observed", "; ".join(
                        load_ops.window_lines(record)[:2])
                elif others:
                    verdict, why, waiting = run_at_scale(role, who, others)
                    pressure = read_pressure(machine)
                else:
                    verdict, why, pending = run_transfer(role, who, args.apply)
                    waiting = [pending] if pending else []
                    pressure = read_pressure(machine)
                # Read who reached this node WHILE the ports were still closed.
                paths = read_paths(machine, watched, ports, controller)
                kills = load_ops.oom_since(machine, began) if args.load else []
                open_up(machine)
                if args.load:
                    settled = load_ops.settle_pending(waiting)
                    record["delivery_after_reopen"] = settled
                    record["oom_kills"] = kills
                elif waiting and others:
                    verdict, why = settle_scale(verdict, why, waiting, len(others))
                elif waiting:
                    verdict, why = settle_delivery(waiting[0])
                sender, receiver, quorum = roles_for(role, who)
                rows.append({"profile": name, "role": role,
                             "expected": expected.get(role, "?"),
                             "verdict": verdict, "detail": why,
                             "sender": sender["host"], "receiver": receiver["host"],
                             "quorum": quorum["host"], "path": paths,
                             "pressure": pressure, "at_once": len(others) or 1,
                             "parcel": parcel_note, "load": record,
                             "quorum_free_tokens_before": quorum_tokens_before})
                mark = "" if (args.load or verdict == expected.get(role)) else \
                    "  <-- differs"
                print("   {:<9} {:<17} {}{}".format(
                    role, verdict, "" if args.load else why, mark))
                if args.load:
                    for line in load_ops.window_lines(record):
                        print("      {}".format(line))
                    if record["delivery_after_reopen"]["read_after_reopen"]:
                        got = record["delivery_after_reopen"]
                        print("      {} transfer(s) could only be read once the ports "
                              "reopened: {} credited".format(
                                  got["read_after_reopen"], got["credited"]))
                    for line in kills:
                        print("      KERNEL KILL during this window: {}".format(line))
                if others:
                    print("      {} machine(s) at once; {} signs".format(
                        len(others), quorum["host"]))
                else:
                    print("      {} sends -> {} receives, {} signs".format(
                        sender["host"], receiver["host"], quorum["host"]))
                show_paths(paths, controller)
                if pressure and not args.load:
                    print("      the machine held {} tracked connections of a "
                          "{} limit, {} TCP sockets".format(
                              pressure["conntrack"], pressure["conntrack_max"],
                              pressure["tcp_sockets"]))
                elif pressure:
                    for label, got in sorted(pressure.get("by_node", {}).items()):
                        print("      {}: Rubix peaked at {} MB, {} tracked connections "
                              "of a {} limit, {} TCP sockets{}".format(
                                  label, got["rss_peak_mb"], got["conntrack_peak"],
                                  got["conntrack_max"], got["tcp_peak"],
                                  " - RUBIX WAS REPLACED mid-window (restart or kill)"
                                  if got["rubix_replaced"] else ""))
            # Closing the swarm port can make IPFS restart, and a node whose
            # IPFS restarted comes back with no p2p listener - deaf to every
            # peer, though its API still answers. Later rungs would then fail
            # for a reason that has nothing to do with ports.
            if args.apply and "swarm" in hard and not recovered(under_test["host"]):
                print("   STOPPING the ladder: the rungs after this one could not be "
                      "trusted.")
                break
    finally:
        machine.restore()
        if args.apply:
            run_lock.release()

    if not args.apply:
        tightest = {}
    elif args.load:
        tightest = summarise_load(rows, parcel_setup)
    else:
        tightest = summarise(rows)

    if args.apply:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        out = os.path.join(REPO, "reports", "json",
                           "port-necessity_{}.json".format(stamp))
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"node": under_test["host"], "machine": under_test["machine"],
                       "controller": controller, "ports": ports,
                       "participants": dict((k, who[k]["host"])
                                            for k in ("under_test", "sender", "receiver", "quorum")),
                       "load": ({"window_s": args.window, "gap_s": args.gap,
                                 "machines_at_once": len(others),
                                 "bulk_tokens": args.bulk_tokens,
                                 "part_rbt": load_ops.PART_RBT,
                                 "parts_bank": (parcel or {}).get("bank", {}).get("host", ""),
                                 "parcel_setup": parcel_setup,
                                 "faucet_draw_projected": round(draw)}
                                if args.load else None),
                       "rows": rows, "tightest_that_worked": tightest},
                      fh, indent=2, sort_keys=True)
        print("\nReading written to {}".format(out))
    else:
        print("\nNothing was changed. Add --apply to run the ladder for real.")


if __name__ == "__main__":
    main()

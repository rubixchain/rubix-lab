#!/usr/bin/env python3
"""
shutdown-fleet.py - stop every node, then power the lab machines off.

Two phases, in this order, because a node killed by a power cut is a node that
was mid-consensus when the lights went out:

  1. `systemctl stop rubixgoplatform@<slot>` for every node on the machine,
     all of a machine's nodes in one SSH session (the same reason
     restart-nodes.sh does it that way: one node's shutdown can fall through
     to `killall -9 ipfs` and take its neighbours' daemons with it,
     core/shutdown_manager.go:280-300 - harmless when the machine is about to
     be off, but there is no reason to stop them one at a time). Then each
     node's API port is polled until it stops answering, so "stopped" is a
     reading, not an assumption.
  2. `shutdown -h now` on the machine.

Phase 1 is passwordless: setup.sh installs a sudoers grant for exactly
start/stop/restart of each rubixgoplatform@<slot> and nothing else. Phase 2 is
NOT covered by that grant, deliberately, so it needs the sudo password - typed
once at the prompt, or read from a file you name with --sudo-pass-file. The
password goes to the remote `sudo -S` on standard input, never on a command
line where `ps` would show it to every user on both machines, and it is
scrubbed out of anything this script prints. There is no default path and no
environment variable: nothing is read unless you name it.

The password is checked on every machine BEFORE any of them is powered off, so
a wrong password costs you a message instead of half a fleet.

THE CONTROLLER IS NEVER TOUCHED. .120 is where this runs and the only way back
in; it is dropped from the list whatever you ask for. To power it off too, do
it last, at the machine itself:  sudo shutdown -h now

What this does NOT do:
  * `docker stop` on the rubix-db-<N> containers. They run with
    `--restart always` and the OS stops them cleanly on its way down; stopping
    them by hand only invites the trap preflight-check.sh warns about, a
    machine that comes back with nodes and no database.
  * touch machines commented out of hosts.txt. They are listed at the end -
    they keep running until someone powers them off at the keyboard.

Coming back is physical: nothing here configures Wake-on-LAN, so each desktop
needs its power button pressed. The script prints the steps for afterwards.

    python3 shutdown-fleet.py                      # print the plan, change nothing
    python3 shutdown-fleet.py --apply              # stop nodes, then power off (asks for sudo)
    python3 shutdown-fleet.py --apply --sudo-pass-file ~/.rubix-lab-sudo
    python3 shutdown-fleet.py --apply --nodes-only # stop the nodes, leave Ubuntu running
    python3 shutdown-fleet.py --apply --pool-only  # pool machines only
    python3 shutdown-fleet.py --apply --host 192.168.1.130
"""

import argparse
import getpass
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "test-plan", "full-test"))

import fleet as fleet_inventory          # noqa: E402

try:                                     # only used to refuse while a run is on
    import run_lock                      # noqa: E402
except Exception:                        # pragma: no cover - lock check is a courtesy
    run_lock = None

SSH_USER = "rubix"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new"]

# Phase 1 waits this long for a node's API port to go quiet, and phase 2 this
# long for the machine itself to stop answering on 22. A node stops in about a
# second; a desktop takes 10-40s to reach power-off.
NODE_QUIET_WAIT = 30
MACHINE_DOWN_WAIT = 150
POLL = 3

# Every node on a machine, stopped in one session. `sudo -n` fails loudly
# rather than waiting for a password it has no terminal to read: that means
# the sudoers grant is missing on this machine (re-run setup.sh there).
REMOTE_STOP = r"""
rc=0
for s in "$@"; do
  if ! sudo -n systemctl stop "rubixgoplatform@$s" 2>&1; then
    echo "could not stop rubixgoplatform@$s (sudo grant missing? re-run setup.sh there)"
    rc=1
  fi
done
exit $rc
"""


def read_password(path):
    """The sudo password, from the file you point at or from a prompt.

    A file is only accepted if nobody else can read it: a password that opens
    root on every lab machine is worth more than anything it is used for here,
    so a group- or world-readable file is refused rather than quietly used.
    The same checks as controller/test-plan/security/port_necessity.py, which
    is the other script that needs root on the fleet."""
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


def ssh(ip, command, password="", args=(), script="", timeout=90):
    """One command on one machine. Returns (ok, output).

    With a password the whole command runs inside ONE `sudo -S -p '' sh -c`,
    reading the password from standard input. Without one it runs as the rubix
    user and anything needing root inside it uses the passwordless grant."""
    data = None
    if password:
        command = "sudo -S -p '' sh -c " + shlex.quote(command)
        data = password + "\n"
    elif script:
        data = script
    remote = [command] + [str(a) for a in args]
    try:
        p = subprocess.run(["ssh"] + SSH_OPTS + ["{}@{}".format(SSH_USER, ip), " ".join(remote)],
                           capture_output=True, text=True, timeout=timeout, input=data)
    except subprocess.TimeoutExpired:
        return False, "timed out after {}s".format(timeout)
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if password and password in out:
        out = out.replace(password, "<password>")
    return p.returncode == 0, out


def port_open(ip, port, timeout=2):
    """True if something accepts a TCP connection there."""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, int(port))) == 0
    finally:
        s.close()


def wait_until(check, seconds, poll=POLL):
    """Poll check() until it is true or the time runs out. Returns the result."""
    deadline = time.time() + seconds
    while True:
        if check():
            return True
        if time.time() >= deadline:
            return False
        time.sleep(poll)


def commented_out(path):
    """IPs commented out of hosts.txt, with the reason written beside them.
    They are not in any tool's fleet, so they stay on - worth naming, since
    some of them are still running nodes (.135's nine, for one)."""
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"\s*#\s*(\d+\.\d+\.\d+\.\d+)\s*(?:#\s*(.*))?$", line.rstrip())
                if m:
                    out.append((m.group(1), (m.group(2) or "").strip()))
    except OSError:
        pass
    return out


def plan(args):
    """The machines to shut down, each with its nodes - controller excluded."""
    hosts = fleet_inventory.load_hosts(args.hosts)
    layout = fleet_inventory.load_layout(args.layout)
    chosen = fleet_inventory.select(hosts, include_fixed=not args.pool_only,
                                    host=args.host or None)
    machines, skipped = [], []
    for h in chosen:
        if h["role"] == "controller":
            skipped.append(h["host"])
            continue
        machines.append({
            "ip": h["host"],
            "role": h["role"] or "pool",
            "slots": [n["slot"] for n in fleet_inventory.nodes_of(h, layout)],
            "ports": [n["api_port"] for n in fleet_inventory.nodes_of(h, layout)],
        })
    return machines, skipped


def stop_nodes(m):
    """Phase 1 on one machine: stop its nodes, then read the API ports."""
    ip, slots, ports = m["ip"], m["slots"], m["ports"]
    # Asked before SSH rather than read out of ssh's error text: a machine that
    # is already off, one that was never on the network (.107 and .141 since
    # 2026-12-22) and one with no sshd all look the same here, and none of them
    # is this script's problem. .135 answers its nodes but not 22, so it reads
    # as unreachable and keeps running until someone is at the keyboard.
    if not port_open(ip, 22):
        return "unreachable", "no answer on 22"
    if not slots:
        return "ok", "runs no node"
    ok, out = ssh(ip, "bash -s --", args=slots, script=REMOTE_STOP, timeout=120)
    quiet = wait_until(lambda: not any(port_open(ip, p) for p in ports), NODE_QUIET_WAIT)
    still = [str(s) for s, p in zip(slots, ports) if port_open(ip, p)]
    if not quiet:
        return "attention", "node(s) {} still answering".format(", ".join(still))
    if not ok:
        return "attention", out or "systemctl stop reported an error"
    return "ok", "{} node(s) stopped".format(len(slots))


def check_sudo(m, password):
    """Does the password open root here? Asked before anything is powered off."""
    ip = m["ip"]
    if not port_open(ip, 22):
        return "unreachable", "no answer on 22"
    ok, out = ssh(ip, "true", password=password, timeout=45)
    if ok:
        return "ok", ""
    if "Sorry, try again" in out or "incorrect password" in out:
        return "bad-password", "sudo refused the password"
    return "attention", out.splitlines()[-1] if out else "sudo failed"


def power_off(m, password):
    """Phase 2 on one machine. The exit code is not evidence: `shutdown -h now`
    schedules the power-off and systemd then closes sshd under us, so the
    connection drops either way. The reading is whether 22 stops answering."""
    ip = m["ip"]
    ssh(ip, "shutdown -h now", password=password, timeout=45)
    if wait_until(lambda: not port_open(ip, 22), MACHINE_DOWN_WAIT):
        return "ok", "powered off"
    return "attention", "still answering on 22 after {}s".format(MACHINE_DOWN_WAIT)


def run_phase(title, machines, fn, jobs):
    """One phase over every machine at once. Prints a line per machine, in
    hosts.txt order, once they are all done."""
    print("\n{}".format(title))
    print("-" * len(title))
    with ThreadPoolExecutor(max_workers=jobs or max(1, len(machines))) as pool:
        results = list(pool.map(fn, machines))
    marks = {"ok": "  ok  ", "attention": " !!!  ", "unreachable": "  --  ",
             "bad-password": " !!!  "}
    for m, (state, note) in zip(machines, results):
        print("{}{:<16} {:<13} {}".format(marks.get(state, "  ?   "), m["ip"], m["role"], note))
    return dict(zip([m["ip"] for m in machines], results))


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true",
                   help="really stop the nodes and power the machines off")
    p.add_argument("--nodes-only", action="store_true",
                   help="stop the nodes and stop there - no power-off, no sudo password")
    p.add_argument("--pool-only", action="store_true",
                   help="pool machines only (leave the fullnodes, faucet pair and explorer up)")
    p.add_argument("--host", default="", metavar="ADDRESS", help="just this machine")
    p.add_argument("--sudo-pass-file", default="", metavar="PATH",
                   help="read the sudo password from this file (chmod 600, outside the repo)")
    p.add_argument("--jobs", type=int, default=0, metavar="N",
                   help="machines at a time (default: all)")
    p.add_argument("--force", action="store_true",
                   help="go ahead even while a test run holds the fleet")
    p.add_argument("--hosts", default=fleet_inventory.HOSTS_PATH, metavar="FILE")
    p.add_argument("--layout", default=fleet_inventory.LAYOUT_PATH, metavar="FILE")
    args = p.parse_args()

    machines, no_controller = plan(args)
    if args.host and not machines:
        sys.exit("ERROR: {} is the controller. This script never powers it off - it is\n"
                 "       where it runs. Do that one last, at the machine itself:\n"
                 "         sudo shutdown -h now".format(args.host))
    if not machines:
        sys.exit("No machines selected.")

    nodes = sum(len(m["slots"]) for m in machines)
    what = "stop {} node(s) on {} machine(s)".format(nodes, len(machines))
    if not args.nodes_only:
        what += ", then power those machines off"
    print("Plan: {}.".format(what))
    for m in machines:
        print("  {:<16} {:<13} {}".format(
            m["ip"], m["role"],
            "nodes " + ",".join(str(s) for s in m["slots"]) if m["slots"] else "no node"))
    for ip in no_controller:
        print("  {:<16} {:<13} left running - this is where the script runs".format(ip, "controller"))
    if not args.host:
        for ip, why in commented_out(args.hosts):
            print("  {:<16} {:<13} not in hosts.txt{}".format(
                ip, "-", " ({})".format(why) if why else ""))

    if run_lock is not None and not args.force:
        held = run_lock.holder()
        if held:
            sys.exit("\nERROR: a test run has the fleet: {} (pid {}, started {}).\n"
                     "       Stop it first, or pass --force to shut down under it."
                     .format(held.get("process", "?"), held.get("pid", "?"),
                             held.get("started", "?")))

    if not args.apply:
        print("\nNothing was changed. Add --apply to do it.")
        return 0

    password = "" if args.nodes_only else read_password(args.sudo_pass_file)

    stopped = run_phase("Phase 1 - stopping nodes", machines, stop_nodes, args.jobs)
    if args.nodes_only:
        bad = [ip for ip, (s, _) in stopped.items() if s == "attention"]
        print("\nNodes stopped. The machines are still up; bring the nodes back with:")
        print("  ./restart-nodes.sh --force --include-fixed")
        if bad:
            print("Needs a look: {}".format(", ".join(bad)))
        return 1 if bad else 0

    # Machines that never answered are not powered off and not counted against
    # the run: they were already down (.107 and .141 have been off the network
    # since 2026-12-22) or they are unreachable, which is its own problem.
    live = [m for m in machines if stopped[m["ip"]][0] != "unreachable"]
    gone = [m["ip"] for m in machines if stopped[m["ip"]][0] == "unreachable"]
    if not live:
        print("\nNo machine could be reached. Nothing was powered off.")
        return 1

    sudo = run_phase("Phase 2 - checking the sudo password", live, lambda m: check_sudo(m, password),
                     args.jobs)
    refused = [ip for ip, (s, _) in sudo.items() if s == "bad-password"]
    if refused:
        where = ("any of the {} machines".format(len(live)) if len(refused) == len(live)
                 else ", ".join(refused))
        sys.exit("\nERROR: the password did not open root on {}.\n"
                 "       Nothing has been powered off. Fix the password and run it again -\n"
                 "       the nodes are stopped, so a second run costs nothing.".format(where))
    ready = [m for m in live if sudo[m["ip"]][0] == "ok"]
    not_ready = [ip for ip, (s, _) in sudo.items() if s not in ("ok", "bad-password")]

    off = run_phase("Phase 3 - powering off", ready, lambda m: power_off(m, password), args.jobs)

    done = [ip for ip, (s, _) in off.items() if s == "ok"]
    stuck = [ip for ip, (s, _) in off.items() if s != "ok"]
    print("\nPowered off: {} of {} machine(s).".format(len(done), len(machines)))
    if gone:
        print("Already down / unreachable, left alone: {}".format(", ".join(gone)))
    if not_ready:
        print("Could not get root, left running: {}".format(", ".join(not_ready)))
    if stuck:
        print("STILL UP - check at the machine: {}".format(", ".join(stuck)))

    print("\nBringing the fleet back (all of it is by hand - nothing here sets up Wake-on-LAN):")
    print("  1. Press the power button on each desktop.")
    print("  2. ./preflight-check.sh --include-fixed     # Docker up, units enabled, nodes answering")
    print("  3. ./restart-nodes.sh --include-fixed       # only the nodes that did not come back")
    print("  4. ./p2p-check.sh --include-fixed           # each node still holds its IPFS listener")
    print("  5. python3 faucet-setup.py                  # quorum setup lives in memory and is")
    print("                                              # lost with the power - this re-arms it")
    print("  6. start the explorer on .123 by hand - it only listens live on rubix_txn and")
    print("     never catches up, so it has to be running before anything it should show.")
    return 1 if (stuck or not_ready) else 0


if __name__ == "__main__":
    sys.exit(main())

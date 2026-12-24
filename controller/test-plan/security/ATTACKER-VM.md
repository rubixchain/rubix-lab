# The attacker VM

A virtual machine on the lab network, used to see what an ordinary host can
reach of a running Rubix node. It holds no SSH key, no credentials and nothing
of the lab's, which is the point: it stands for someone who has plugged a laptop
into an office switch, and nothing about it is trusted by the fleet.

It is **read-only**. The scripts it runs change no firewall, no router setting
and no node. Nothing is installed on the lab machines.

---

## 1. Where it runs

On **any lab machine** (user, 2026-12-24) - .108, .144, whichever is free. The
hypervisor runs on the lab machine; the testing is done only from inside the VM,
never from the machine's own shell. Nothing of yours joins the office network,
and the host machine lends the VM none of its standing: the VM has its own
address, its own MAC and none of the host's keys.

Keeping it anonymous is section 3.

## 2. The one setting that matters: BRIDGED

The virtual network adapter must be **bridged** to the physical network, so the
VM takes its own address from office DHCP and appears on the network in its own
right.

| Hypervisor | Where |
|---|---|
| VirtualBox | Settings → Network → Adapter 1 → Attached to: **Bridged Adapter**, Name: the wired interface |
| VMware Workstation/Player | Settings → Network Adapter → **Bridged** (not "NAT"), Replicate physical connection state: on |
| KVM / virt-manager | NIC → Network source: **Bridge device** (`br0`), or a macvtap in Bridge mode |
| Hyper-V | Virtual Switch Manager → an **External** switch bound to the physical NIC |

**Why it matters.** Every hypervisor defaults to NAT. Behind NAT the VM's probes
still *reach* the nodes, but they arrive carrying the **host machine's** address,
so the nodes never see the VM. Anything judged by source address - every rule
`port_necessity.py` writes - then judges the host instead, and SSDP multicast
does not cross a NAT, so the router query finds nothing. Host-only reaches no
node at all.

`node_attacker.py` checks this itself and says which mode it is in before it
reports anything.

## 3. "From an outside anonymous IP" - what that can and cannot mean here

**It cannot arrive carrying an outside address.** TCP needs a return path: a node
replies to whatever source address it was given, via its own default gateway. Give
it a foreign address and the reply goes nowhere, the handshake never completes,
and every port reads closed - the probe would measure the missing route, not the
node. Faking the source address does not get round this; it makes the same
problem, and tests nothing.

**It does not need to.** A Rubix node applies no source-address check of any
kind today - there is no allowlist in the node, so it cannot tell a lab machine
from a stranger. An unknown host on the network is therefore the same test as an
outside one, and once Stage 2's rules exist (which permit the controller alone)
this VM's address is dropped exactly as an internet source would be.

**So make it an unknown host, and keep it unknown:**

| | |
|---|---|
| Address | a static `192.168.1.200`-`.250`, outside the fleet's range - or DHCP. Either way **not in `hosts.txt`** |
| MAC | let the hypervisor generate a fresh one (VirtualBox: the refresh button beside the MAC; it is not a known device then) |
| Hostname | something neutral - not "rubix", not the lab's naming |
| Keys | none. No SSH key, no `rubixpass`, no DID password beyond what the probe needs |
| Fleet files | no `hosts.txt`, no repo checkout, one copied-in script and nothing else |

**For traffic that genuinely arrives through the router**, the one realistic
variant is to put the VM on a different segment - office guest Wi-Fi, or a
separate VLAN if there is one - so the office router, not a switch, carries its
traffic to the lab subnet. Guest networks are usually isolated, so a node
answering from there is a finding in itself. Everything else about the run is
unchanged.

**And for the internet question**, nothing inside the building can answer it:
read the router's forwarding table (section 7), and confirm with
`internet_probe.py` from a laptop off the office network.

## 4. Inside the VM

Any Linux with `python3` (Ubuntu Server is plenty; a desktop is not needed).
The scripts are single files and use only the standard library - no pip, no
network access of their own.

Check the address first:

    ip -4 -br addr        # expect one 192.168.1.x on the wired interface
    ping -c 2 192.168.1.108

If the address is `10.0.2.x` or `192.168.56.x`, the adapter is still NAT or
host-only - go back to step 2.

## 5. Get the script in, without giving the VM any standing

Copy it **in**, from the controller or over a shared folder. Do not add an SSH
key to the VM and do not put it in `hosts.txt`: an attacker that the fleet
trusts measures nothing.

From the controller (replace the address with the VM's):

    scp ~/Desktop/rubix/rubix-lab/controller/test-plan/security/node_attacker.py <user>@192.168.1.57:~/

Or copy the file in by hand - it is one file and needs nothing beside it.

## 6. Run it

    python3 ~/node_attacker.py --targets 192.168.1.108,192.168.1.110,192.168.1.105,192.168.1.101

Those four are a pool machine, a second pool machine, the faucet and a fullnode:
the roles expose different things. Options:

    --all-ports      sweep all 65,535 instead of the nodes' own (slower)
    --router-only    skip the probing, just read the router's forwarding table
    --out FILE       write the reading as JSON

It refuses any target outside `192.168.1.0/24`. The office network carries other
people's systems, and this kit probes the lab's own nodes only.

## 7. Reading the result

**What this machine reaches** - every node port that answered, with one safe
read each. A port listed as reachable that no peer needs is what Stage 2
(`port_necessity.py`) then closes.

**What the router exposes** - the public address and the complete port-forwarding
table, read from the office gateway itself. This is the part that answers "is any
of this reachable from the internet", and it needs no outside machine. It only
reads the table; it never adds a mapping. If the router has UPnP switched off it
says so, which is good news in itself - IPFS asks the router for a mapping unless
`Swarm.DisableNatPortMap` is set, so a UPnP-enabled router lets a node open a
path to itself with nobody deciding to.

**The public address, probed from inside** - off unless you pass `--probe-public`,
and even then its only valid reading is loop-back detection. A machine inside the
office cannot test internet exposure: the router either hairpins the probe, so
everything looks open, or drops it, so nothing does. Believe the forwarding
table. The only certain confirmation is `internet_probe.py` from a laptop off the
office network, and an outside scan of a company address should be agreed with
whoever runs the network first.

## 8. Afterwards

Delete the script from the VM, or keep the VM powered off between runs. It needs
no cleanup on the lab machines, because nothing was put there.

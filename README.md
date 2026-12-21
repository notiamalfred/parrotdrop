# parrotdrop

Send files and web links from **ParrotOS** (or any Linux) to an
**iPhone, iPad or Mac** over **real AirDrop** — the same protocol Apple
devices use, not a look-alike local web page.

```console
$ parrotdrop send --to "Jane's iPhone" holiday.jpg
Bringing up the AirDrop radio (awdl0)…
Radio up on awdl0. This card runs in exclusive mode: Wi-Fi and internet are off until this command finishes.
looking for "Jane's iPhone" for 30 s…
accepted
2457600 / 2457600 bytes
Delivered 1 file(s), 2.3 MiB, to Jane's iPhone in 21.4s.
Giving the radio back…
Wi-Fi is back.
```

> **parrotdrop is a front end for [Owly](https://github.com/t4t5/owly).**
> AirDrop runs over AWDL, a proprietary peer-to-peer Wi-Fi link. Owly is the
> MIT-licensed userspace AWDL/AirDrop implementation that does the hard
> part; parrotdrop adds hardware checks, receiver discovery, picking,
> safe radio teardown and Wi-Fi recovery. Without a supported Wi-Fi card,
> no software can do real AirDrop — see [Alternatives](#if-your-card-is-not-supported).

---

## This machine

Checked on 2026-11-28 with `owly doctor`:

| | |
|---|---|
| OS | Parrot Security 7.4 "echo", kernel `7.1.13+parrot7-amd64` |
| Wi-Fi | Intel Raptor Lake PCH CNVi WiFi, driver `iwlwifi`, PCI ID `8086:51f1` |
| Owly's verdict | **tested**, **exclusive** mode, channel 6 |
| Bluetooth | Intel AX211 Bluetooth (`hci0`), active — used to wake the iPhone |

Owly's hardware table lists `8086:51f1` (AX211) as tested on a ThinkPad X1,
Ubuntu 26.04 / kernel 7.0. Your exact kernel differs, so the first real
send is the final test.

**Exclusive mode:** this Intel card cannot inject AWDL frames while it is
connected to your Wi-Fi. Owly therefore takes the radio, **Wi-Fi and
internet go down while AirDrop is active**, and they come back when the
command finishes. Do not run it over SSH unless you pass `--force`.

---

## Install

### 1. Owly + parrotdrop (recommended)

```console
cd ~/Downloads/parrotdrop
sudo ./install.sh
```

That:

- downloads Owly **0.4.3** from its official GitHub release, verifies the
  SHA-256, and installs it with `apt`;
- starts `owlyd`, the D-Bus-activated radio service;
- installs `parrotdrop` to `/usr/local/bin`.

If Owly is already installed (0.4.0+), install only the wrapper:

```console
./install.sh --user      # -> ~/.local/bin/parrotdrop
```

To install from a local package (e.g. the one already downloaded here):

```console
sudo ./install.sh --deb ~/Downloads/owly-release-0.4.3/owly_0.4.3-1_amd64.deb
```

Then check — **this does not take the radio or Wi-Fi down**:

```console
parrotdrop doctor
```

Expected on this machine: `status tested`, `mode exclusive`, channel 6,
and `owlyd` reachable.

### 2. Prepare the iPhone

1. Unlock it.
2. **Settings → General → AirDrop → Everyone for 10 minutes.**
   (Contacts Only needs an Apple-issued AirDrop identity on the Linux side,
   which this project does not obtain; use Everyone.)
3. Leave Wi-Fi and Bluetooth on, and keep the phone within a few metres.

`Contacts Only` and `Receiving Off` will not show up, by design.

---

## Usage

```console
parrotdrop doctor
parrotdrop browse --wait 30
parrotdrop send --to "Jane's iPhone" photo.jpg video.mov
parrotdrop send --to "Jane's iPhone" --url https://example.com
parrotdrop send --url https://example.com --url https://example.org --first
parrotdrop send photo.jpg                 # browse, then choose from a menu
parrotdrop send --first photo.jpg         # first receiver that answers
parrotdrop send --dry-run photo.jpg       # show the plan; take no radio
parrotdrop receive --dir ~/Downloads      # receive from Apple devices
```

Useful options:

| Option | Used by | Meaning |
|---|---|---|
| `--url URL` | send | send a web link instead of files (`http`/`https`, repeatable, cannot be mixed with files) |
| `--to NAME` | send | receiver name exactly as `parrotdrop browse` printed it (case-sensitive); skips the picker |
| `--first` | send | send to the first receiver that answers, without picking |
| `--dry-run` | send | print the plan without taking the radio |
| `--wait N` | browse, send | discovery window in seconds (default 30; try 60 if the phone is asleep) |
| `--no-ble` | browse, send | don't ask Bluetooth to wake sleeping Apple receivers |
| `--name NAME` | browse, send, receive | name shown on the iPhone (default: host name, currently `parrot`) |
| `--radio-timeout N` | browse, send, receive | how long to wait for `awdl0` (default 90) |
| `--radio-for N` | browse, send, receive | safety lease; give the radio back after N seconds even if this process hangs (defaults: send 1800, browse 900, receive 3600; `0` = until stopped) |
| `-v, --verbose` | browse, send, receive | print exact `owly` commands and its diagnostics |
| `--force` | browse, send, receive | continue if exclusive mode would drop an SSH session |

Web links use AirDrop's URL payload: pass one or more `--url` options
(only `http` and `https` are accepted). The iPhone receives them as link
items it can open in Safari. A transfer is either files **or** links — the
two cannot be mixed in one request.

Exit codes: `0` delivered, `1` declined, `2` send failed, `3` no receiver,
`4` environment/radio problem, `130` interrupted.

Folders are not supported by AirDrop; compress one first:

```console
zip -r project.zip project/
parrotdrop send --to "Jane's iPhone" project.zip
```

### Receiving (optional)

Receiving needs one firewall rule, scoped to the temporary `awdl0`
interface (sending needs no firewall change):

```console
sudo ufw allow in on awdl0 proto tcp to any port 8771
parrotdrop receive --dir ~/Downloads
```

Without `--accept`, each request is shown in the terminal and asks for
confirmation. Stop with Ctrl-C; the radio and Wi-Fi are given back.

---

## What "exclusive mode" means

On every Intel card tested by Owly, including the AX211:

```
parrotdrop send …  ──►  Wi-Fi/internet OFF  ──►  AirDrop transfer  ──►  Wi-Fi back
```

This is a hardware/driver limitation: the card cannot be associated to
your access point and speak AWDL at the same time. The connection is
restored automatically by `owly radio up` (using NetworkManager) when the
lease ends.

parrotdrop makes teardown robust in three ways:

1. normal `finally` handling on success, error, Ctrl-C and SIGTERM;
2. `PR_SET_PDEATHSIG`: if parrotdrop is killed, the `owly radio up` child
   gets SIGTERM, so Owly releases the radio and restores Wi-Fi;
3. a lease timeout (`--radio-for`, default 30 minutes for sends) so a
   wedged process cannot hold the radio forever.

If Wi-Fi does not return, parrotdrop prints the exact `nmcli` command to
reconnect. As a last resort: `sudo systemctl restart NetworkManager`.

Do not run a send from an SSH session on the Wi-Fi interface: taking the
radio down drops your connection. parrotdrop refuses unless you pass
`--force`.

---

## Troubleshooting

**The iPhone never appears**

- AirDrop must be **Everyone for 10 minutes**; unlock the phone.
- Keep the phone close; Bluetooth must be on (Owly advertises over BLE to
  wake it; an iPhone that is deeply asleep may take ~15 s).
- Open the iPhone's share sheet once, then retry.
- Retry with `parrotdrop send --wait 60 …`.
- Owly's known issue: if the computer stops appearing, **restart the
  iPhone**.
- `parrotdrop doctor` and `owly doctor` show card/mode issues.

**`owlyd can't be reached`**

```console
sudo systemctl enable --now owlyd
```

`owlyd` is normally started on demand by D-Bus, but starting it explicitly
makes `owly doctor` report through it.

**`parrotdrop` says owly is not installed**

Run `sudo ./install.sh`, or install only the wrapper with
`./install.sh --user` after installing Owly.

**Transfers are slow**

On Intel cards AWDL is confined to 2.4 GHz channel 6, where it gets only
one or two of the iPhone's sixteen slots. Owly's figure for an AX201 is
**10–17 s for a 2.4 MB photo**; large videos can take minutes. Wi-Fi being
off is expected during this time.

**Wi-Fi is still off**

Give it 30 s (parrotdrop waits and reports). Then:

```console
nmcli connection up uuid <UUID> ifname <device>   # printed by parrotdrop
owly radio peers                                  # exit 0 means up
```

If `awdl0` is stuck, reboot; Owly's crash journal in `/run/owly` is
designed to restore Wi-Fi on the next `owlyd` start.

**It worked before an iOS update, now it doesn't**

AirDrop's protocol is proprietary and may change. Update Owly first
(`sudo apt install --reinstall ./owly_…deb` or the newer release from
<https://github.com/t4t5/owly/releases>), then re-test with
`owly test-card`.

**The card is not supported**

Run `owly doctor`, then check Owly's
[Supported hardware](https://github.com/t4t5/owly#supported-hardware)
table. Cards with ad-hoc/monitor injection support are candidates; VMs,
`ath11k`/`ath12k` Qualcomm cards and many Broadcom laptop cards are not.

### If your card is not supported

Real AirDrop is impossible without AWDL-capable hardware. Alternatives
that use their own protocol and an iOS app (no AirDrop compatibility):
[LocalSend](https://localsend.org) and
[FlyingCarpet](https://github.com/spieglt/FlyingCarpet).

---

## How it works

```
parrotdrop
  ├─ owly doctor --json          check card, mode, blockers (no radio taken)
  ├─ owly radio up --for N       owlyd leases the card, creates awdl0
  │                              (exclusive mode: Wi-Fi goes down here)
  ├─ owly browse --seconds N     mDNS + AWDL /Discover, BLE wake (optional)
  ├─ owly send --to NAME …       AirDrop's Discover/Ask/Upload over TLS on awdl0
  │    FILES or --url URL        the iPhone shows "parrot wants to send…"
  └─ SIGINT to owly radio up     owlyd tears AWDL down, NetworkManager
                                 reconnects your Wi-Fi
```

The AirDrop protocol implementation (AWDL framing, mDNS, BLE adverts,
TLS, `/Discover`, upload) is entirely Owly's. parrotdrop never sends file
bytes itself; it orchestrates the radio lease and makes failure cleanup
predictable.

The install is pinned to Owly 0.4.3 (SHA-256
`bbad6251ed796b3815c40babb7f556b85c213d09ca910bf33d2d16b5b21fd2ab`).
Owly is third-party software: review it at
<https://github.com/t4t5/owly> before installing.

---

## Security notes

- Transfers are direct, device-to-device over Wi-Fi; nothing goes to a
  cloud service.
- The AirDrop radio is visible only while a command runs (plus the
  `--radio-for` failsafe if the process is killed).
- The iPhone still asks its user to accept each transfer; parrotdrop does
  not bypass that.
- Owly's BLE advertisement is anonymous (random tag), as Apple's are.
- Installation needs root; the long-running AirDrop sender/receiver runs
  as your user. `owlyd` runs with only `CAP_NET_ADMIN` and `CAP_NET_RAW`.
- No Apple ID, iCloud account or extracted Apple credentials are required
  to send to receivers set to **Everyone**.

---

## Uninstall

```console
./uninstall.sh                 # per-user wrapper, if present
sudo ./uninstall.sh            # system wrapper
sudo ./uninstall.sh --remove-owly   # also remove Owly and stop owlyd
```

Your received/identity files live under `~/.local/state/owly` and
`~/.omdrop` (if you also used Omdrop); remove them manually if desired.

---

## Development

Pure Python 3.11+ standard library (no pip dependencies). Run the tests:

```console
/usr/bin/python3 -m unittest discover -s tests -v
```

Lint the shell scripts with `shellcheck install.sh uninstall.sh` if
available. To test against an extracted Owly binary without installing:

```console
PARROTDROP_OWLY=/path/to/owly ./parrotdrop.py doctor
```

The main script is intentionally a single file so it can be copied to
`~/.local/bin/parrotdrop`.

---

## Credits

- [Owly](https://github.com/t4t5/owly) by T4T5 — AWDL, AirDrop, BLE and
  radio backends (MIT).
- The earlier [OpenDrop](https://github.com/seemoo-lab/opendrop),
  [OWL](https://github.com/seemoo-lab/owl) and
  [Omdrop](https://github.com/netmojo-systems/omdrop-plugin) projects,
  whose reverse engineering made this possible.
- Apple's AirDrop and AWDL are proprietary; this is an independent,
  unaffiliated interoperability project.

**License:** MIT (see `LICENSE`). "AirDrop" is a trademark of Apple Inc.
parrotdrop is not affiliated with or endorsed by Apple.

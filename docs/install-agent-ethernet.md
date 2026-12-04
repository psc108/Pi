# Installing the agent on a headless Pi (Ethernet + SSH only)

This guide covers a Raspberry Pi that has no screen, keyboard or Wi-Fi. You reach
it only over an Ethernet cable and SSH. It works whether or not that Ethernet
network has internet access.

The examples use these values. Replace them with your own.

| Placeholder | Example | Meaning |
|---|---|---|
| `pi` | `pi` | the login user you create on the Pi |
| `pi-01` | `pi-01` | the Pi's hostname, which is also its node name on the hub |
| `192.168.1.50` | | the Pi's IP address |
| `192.168.1.10` | | the hub's IP address |

Run commands marked **workstation$** on your own computer. Run commands marked
**pi$** in the SSH session on the Pi.

---

## 1. Prepare the SD card (skip if the Pi already runs and accepts SSH)

1. Open **Raspberry Pi Imager** and choose your device (e.g. *Raspberry Pi 4*). For
   the OS, choose *Raspberry Pi OS Lite (64-bit)*.
2. Under **Edit settings / OS customisation**:
   - *General*: set the hostname (`pi-01`) and a username and password. Leave
     *Configure wireless LAN* **unticked**. Set the locale and time zone.
   - *Services*: tick **Enable SSH**. Prefer *Allow public-key authentication
     only* and paste your public key (`~/.ssh/id_ed25519.pub`).
3. Write the card, put it in the Pi, connect the Ethernet cable and power on.
   The first boot takes 1–2 minutes because it resizes the filesystem and applies
   your settings.

The 64-bit image is recommended. Use it unless you need 32-bit, because the
offline wheelhouse is easier to build for 64-bit (see step 5B).

## 2. Find the Pi on the network

**A. The Pi is on a router or switch with DHCP (the usual case)**

```bash
workstation$ ping pi-01.local          # mDNS; works on Linux, macOS, Windows 10+

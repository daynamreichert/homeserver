# Wi‑Fi Adapter Performance Review (Conversation 8c04e8bc‑734a‑49e7‑bbc8‑6c2acbdcbb82)

**Conversation summary**: The user asked to *“improve wifi performance.”* The assistant gathered hardware details, inspected power‑save settings, and suggested a set of tweaks.

---

## Hardware detected
```text
1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN mode DEFAULT group default qlen 1000
    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00
2: wlo1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP mode DORMANT group default qlen 1000
    link/ether 04:f0:ee:3f:f1:10 brd ff:ff:ff:ff:ff:ff
    altname wlp0s20f3
    altname wlx04f0ee3ff110
3: br-c3407e58c9ea: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP mode DEFAULT group default 
    link/ether 8e:2b:0b:ec:b8:88 brd ff:ff:ff:ff:ff:ff
4: docker0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state DOWN mode DEFAULT group default 
    link/ether b2:18:80:c4:0a:e7 brd ff:ff:ff:ff:ff:ff
5: br-ac54b73f81fd: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state DOWN mode DEFAULT group default 
    link/ether 32:8d:17:51:03:0f brd ff:ff:ff:ff:ff:ff
14: vethc28238a@if2: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue master br-c3407e58c9ea state UP mode DEFAULT group default 
    link/ether 4a:8e:9c:0f:d4:ac brd ff:ff:ff:ff:ff:ff link-netnsid 0
0000:00:14.3 Network controller [0280]: Intel Corporation Arrow Lake CNVi WiFi [8086:7740]
	DeviceName: WLAN
	Subsystem: Intel Corporation Device [8086:00e4]
	Kernel driver in use: iwlwifi
```

## Findings & Recommendations
1. **Power‑save is enabled**
   - `Power save: on` (default). Disabling it reduces latency.
   - Command to disable:
   ```bash
   sudo iw dev wlo1 set power_save off
   # or persist via NetworkManager
   sudo mkdir -p /etc/NetworkManager/conf.d
   echo -e "[connection]\nwifi.powersave = 2" | sudo tee /etc/NetworkManager/conf.d/default-wifi-powersave-off.conf
   sudo systemctl restart NetworkManager
   ```
2. **Module parameters** – No special options required for `iwlwifi` or `iwlmvm`.
   - Verified with `modinfo -p iwlwifi && modinfo -p iwlmvm`.
3. **Optional: Switch to `iwd` backend** (more modern, can improve connection speed).
   - After installing `iwd`, the interface name changes to **`wlan0`**, not `wlo1`.
   - Example workflow:
   ```bash
   sudo apt install -y iwd
   sudo systemctl enable --now iwd.service
   # Tell NetworkManager to use iwd
   echo -e "[device]\nwifi.backend=iwd" | sudo tee /etc/NetworkManager/conf.d/wifi_backend.conf
   sudo systemctl restart NetworkManager
   # Verify the new name
   iwctl device list   # should show "Name: wlan0"
   # Use the correct name in all iwctl commands
   iwctl station wlan0 show
   iwctl station wlan0 get-networks
   iwctl station wlan0 connect <SSID>
   ```
4. **Band preference (5 GHz)** – If the AP supports dual‑band, force 5 GHz for lower latency:
   ```bash
   sudo iw dev wlo1 set freq 5180
   # or via NetworkManager
   nmcli connection modify <conn> 802-11-wireless.band a
   nmcli connection up <conn>
   ```
5. **Verify after changes** – Re‑run the diagnostics:
   ```bash
   iw dev wlo1 link   # should show a stable link with bitrate
   iw dev wlo1 station dump
   ```

---

## Full transcript reference
The raw conversation can be inspected at:
- [/home/dayna-reichert/.gemini/antigravity-cli/brain/8c04e8bc-734a-49e7-bbc8-6c2acbdcbb82/.system_generated/logs/transcript_full.jsonl](/home/dayna-reichert/.gemini/antigravity-cli/brain/8c04e8bc-734a-49e7-bbc8-6c2acbdcbb82/.system_generated/logs/transcript_full.jsonl)

---

### Next steps
* Apply the desired tweaks (power‑save, band lock, or migrate to `iwd`).
* Re‑check signal quality with `iwconfig` or `nmcli dev wifi`.
* If you experience instability after switching to `iwd`, you can revert by disabling the iwd service and restoring the original NetworkManager config.

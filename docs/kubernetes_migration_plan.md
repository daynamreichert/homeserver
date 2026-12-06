# Kubernetes Migration Plan

**Purpose**: Step-by-step plan to transition the Docker Compose stacks in this repository to a multi-node **k3s** Kubernetes cluster, running lightweight/always-on services on a **Raspberry Pi** (`server` node) and heavy AI/compute workloads like **Ollama** on a **more powerful machine** (`agent` node).

---

## 1. Target Cluster Architecture

| Node | k3s Role | Labels / Taints | Workloads |
|------|----------|-----------------|-----------|
| **Raspberry Pi** (4 GB+ RAM, SSD, Ethernet) | `k3s server` (control plane) | `role=rpi` | `pihole`, `dhcp-helper`, `nginx` (or Traefik), `prowlarr`, `radarr`, `delugevpn`, `plex`, `n8n` web/DB, `imich` web/DB/redis |
| **Powerful Machine** (x86_64 + GPU/iGPU) | `k3s agent` (worker) | `role=llm`<br>Taint: `dedicated=llm:NoSchedule` | `ollama`, (optionally `immich-machine-learning`, `n8n` `sandbox-runner-1`) |

* **Networking**:
  * **MetalLB (L2 mode)** assigns dedicated LAN IPs to `LoadBalancer` services (`pihole` DNS on port `53`, `nginx` on `80`/`443`).
  * **CoreDNS** replaces Docker's `proxy-net` and `backend` (`172.31.0.100`) networks (`<service>.<namespace>.svc.cluster.local`).
* **Storage**:
  * Local `hostPath` / `local-path` PVs for node-pinned services, or **NFS** (`ReadWriteMany`) if pods sharing data (`delugevpn`, `radarr`, `plex`) need to move across nodes.

---

## 2. Pre-Migration Preparation

1. **Host Prerequisites**:
   * Assign static LAN IPs (or DHCP reservations) and unique hostnames to both machines.
   * Ensure firewall rules allow inter-node k3s traffic: `6443/tcp` (API), `10250/tcp` (kubelet), `8472/udp` (Flannel VXLAN).
   * On the Raspberry Pi:
     * Boot from a **USB SSD or NVMe HAT** (avoid SD card wear from k3s control-plane writes).
     * Enable memory cgroups if needed by appending `cgroup_memory=1 cgroup_enable=memory` to `/boot/firmware/cmdline.txt` (or `/boot/cmdline.txt`) and rebooting.
2. **Verify Multi-Arch Images**:
   * Check `arm64` manifest support for images scheduled on the Pi (especially `binhex/arch-delugevpn:latest` and `homeall/dhcphelper:latest` via `docker manifest inspect`). Pin any `amd64`-only image to the x86 node using `kubernetes.io/arch: amd64`.
3. **Backup Existing Data**:
   * Snapshot or copy all persistent directories before migrating (`pihole/etc-pihole`, `nginx/data`, `n8n/n8n_data`, `imich` Postgres/upload paths, `ollama/ollama_data`, `plex/database`, `prowlarr/config`, `radarr/config`, `delugevpn/config`).

---

## 3. Phase 1: Cluster Bootstrap

1. **Install k3s Server on the Raspberry Pi**:
   * Disable `servicelb` (for MetalLB) and optionally `traefik` (if keeping Nginx Proxy Manager):
     ```bash
     curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="server --disable=servicelb --disable=traefik" sh -
     ```
   * Retrieve the join token:
     ```bash
     sudo cat /var/lib/rancher/k3s/server/node-token
     ```

2. **Install MetalLB**:
   ```bash
   sudo k3s kubectl apply -f https://raw.githubusercontent.com/metallb/metallb/v0.14.9/config/manifests/metallb-native.yaml
   ```
   Configure an `IPAddressPool` and `L2Advertisement` with an unused LAN IP range (outside your router's DHCP pool).

3. **Join the Powerful Machine as an Agent**:
   ```bash
   curl -sfL https://get.k3s.io | \
     K3S_URL=https://<PI_LAN_IP>:6443 \
     K3S_TOKEN=<NODE_TOKEN> \
     sh -
   ```
   *(Install host GPU drivers / `nvidia-container-toolkit` or Intel/AMD drivers on this node if using hardware acceleration for Ollama.)*

4. **Label and Taint Nodes**:
   ```bash
   sudo k3s kubectl label node <pi-hostname> role=rpi
   sudo k3s kubectl label node <powerful-hostname> role=llm
   sudo k3s kubectl taint nodes <powerful-hostname> dedicated=llm:NoSchedule
   ```

---

## 4. Phase 2: Secrets & Storage

1. **Convert `.env` files to Kubernetes Secrets**:
   * Create Secrets in the target namespace(s) for `imich`, `n8n`, `plex` (`PLEX_CLAIM`), `delugevpn` (`VPN_USER`/`VPN_PASS`), etc.:
     ```bash
     kubectl create secret generic <service>-env --from-env-file=<service>/.env
     ```
2. **Prepare Volumes**:
   * Use `strategy: { type: Recreate }` on `Deployment`s backed by `ReadWriteOnce` PVCs (`pihole`, `prowlarr`, `radarr`, `n8n`, `ollama`, `imich` Postgres).
   * Ensure shared directories (`/home/dayna/Documents/homeserver/downloads` and `.../plex/media/movies`) are either on the same node (`role=rpi`) or exported via NFS for `delugevpn`, `radarr`, and `plex`.

---

## 5. Phase 3: Service-by-Service Migration

*(Stop each Docker Compose stack with `docker compose down` right before deploying its Kubernetes manifests to prevent port and file-lock conflicts.)*

### A. Core Networking (`pihole`, `dhcp-helper`, `nginx`)
* **Pi-hole** (`pihole/docker-compose.yml`):
  * Pin to `role=rpi`.
  * Expose ports `53/TCP`, `53/UDP`, `80/TCP` (or `1080`), `443/TCP` (or `10443`) via a MetalLB `LoadBalancer` `Service` with a fixed `loadBalancerIP` (e.g., `192.168.1.200`).
  * Retain `NET_ADMIN`, `SYS_TIME`, and `SYS_NICE` in `securityContext.capabilities.add`.
* **DHCP Helper** (`dhcp-helper/docker-compose.yml`):
  * Set `hostNetwork: true` and `securityContext.capabilities.add: ["NET_ADMIN"]`.
  * Update `IP` env var from `172.31.0.100` to Pi-hole's new MetalLB IP or Kubernetes `Service` ClusterIP.
* **Nginx Proxy Manager** (`nginx/docker-compose.yml`):
  * Expose ports `80`, `443`, `81` via a MetalLB `LoadBalancer` `Service` (e.g., `192.168.1.201`).
  * Update proxy host upstreams to Kubernetes DNS names (e.g., `ollama.default.svc.cluster.local:11434`, `n8n.default.svc.cluster.local:5678`).

### B. AI / Compute (`ollama`)
* **Ollama** (`ollama/docker-compose.yml`):
  * Pin to `role=llm` with `nodeSelector` and add the `dedicated=llm:NoSchedule` `toleration`.
  * Expose port `11434` via a `ClusterIP` `Service` (and/or `LoadBalancer` if accessed directly on the LAN).
  * If using iGPU/GPU acceleration (`OLLAMA_DEVICE`, `OLLAMA_IGPU_ENABLE`), configure the appropriate Kubernetes device plugin or mount `/dev/dri` via `hostPath` with `privileged: true`.

### C. Media Stack (`delugevpn`, `prowlarr`, `radarr`, `plex`)
* Pin `delugevpn`, `radarr`, and `plex` to the same node holding the media/downloads storage (unless using NFS).
* **DelugeVPN** (`delugevpn/docker-compose.yml`): Add `NET_ADMIN` capability and mount `/dev/net/tun` via `hostPath` if `VPN_ENABLED=yes`.
* **Plex** (`plex/docker-compose.yml`): Set `hostNetwork: true` for local network discovery, or expose port `32400` via `LoadBalancer`.
* **Prowlarr & Radarr** (`prowlarr/docker-compose.yml`, `radarr/docker-compose.yml`): Standard `Deployment` + `ClusterIP`/`LoadBalancer` `Service` (`9696`, `7878`).

### D. Automation & Photos (`n8n`, `imich`)
* **n8n** (`n8n/docker-compose.yml`):
  * Convert `n8n-permission` into an `initContainer` on the `n8n` Pod.
  * Group `sandbox-certs` (as an `initContainer`), `sandbox-api`, and `sandbox-runner-1` in a shared Pod with an `emptyDir` or PVC for `/tls`, and set `securityContext.privileged: true` on `sandbox-runner-1` (DinD).
  * Deploy `runners` and `searxng` as separate `Deployment`s + `ClusterIP` `Service`s.
* **Immich** (`imich/docker-compose.yml`):
  * Deploy via the official Immich Helm chart or convert the 4 services (`immich-server`, `immich-machine-learning`, `redis` Valkey, `database` Postgres).
  * Mount an `emptyDir` (`medium: Memory`, `sizeLimit: 128Mi`) at `/dev/shm` on the Postgres container to match `shm_size: 128mb`.
  * Optionally pin `immich-machine-learning` to `role=llm` with a matching toleration.

---

## 6. Phase 4: Verification & Cutover

1. Check cluster and workload status:
   ```bash
   sudo k3s kubectl get nodes -o wide
   sudo k3s kubectl get pods,svc,pvc -A
   ```
2. Confirm:
   * MetalLB assigned LAN IPs to `pihole` and `nginx`.
   * DNS resolution works through Pi-hole and `dhcp-helper` forwards DHCP broadcasts.
   * `ollama` schedules exclusively on `role=llm` and is reachable from `n8n` / `nginx` on the Pi.
   * `radarr` / `delugevpn` / `plex` can read and write to shared media/download paths.
3. Keep the existing `docker-compose.yml` files intact as a fallback until the cluster runs stably for several days.

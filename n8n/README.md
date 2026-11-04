# n8n Stack

Self-hosted n8n deployment with external task runners, isolated code execution sandbox, SearXNG search integration, and Ollama connectivity.

---

## Services Overview

| Service | Container Name | Internal URL / Port | Description |
| :--- | :--- | :--- | :--- |
| **n8n** | `n8n-n8n-1` | `http://n8n:5678` | Main n8n workflow automation platform |
| **runners** | `n8n-runners-1` | `http://n8n:5679` (broker) | External task runner executing JS/Python Code nodes |
| **sandbox-api** | `n8n-sandbox-api-1` | `http://sandbox-api:8080` | Control plane for AI code execution sandboxes |
| **sandbox-runner-1** | `n8n-sandbox-runner-1-1` | `:9091` / `:8080` (internal mTLS) | Docker-in-Docker runner provisioning sandbox containers |
| **sandbox-certs** | `n8n-sandbox-certs-1` | N/A | One-shot init container generating mTLS certs in `./sandbox-tls` |
| **searxng** | `n8n-searxng-1` | `http://searxng:8080` | Privacy-focused metasearch engine for n8n AI web search |
| **n8n-permission** | `n8n-n8n-permission-1` | N/A | One-shot init container fixing ownership (`1000:1000`) on `./n8n_data` |

---

## Ollama Integration

When connecting n8n to Ollama (via the OpenAI-compatible node or Ollama credential):

* **Base URL:**
  ```text
  http://ollama:11434/v1
  ```
* **Network Requirement:** Both the `n8n` container and the `ollama` container must be attached to the shared `proxy-net` Docker network.

---

## SearXNG Integration

* **Internal URL:** `http://searxng:8080`
* **Configuration:** Defined in `searxng-settings.yml` with `formats: [html, json]` enabled so n8n AI Agent tool nodes can query the JSON API.

---

## Networking

* **`default` (`n8n_default`):** Private bridge network for inter-container communication between n8n, runners, sandbox API, and SearXNG.
* **`proxy-net` (External):** Shared reverse proxy network connecting n8n and Ollama to Nginx Proxy Manager.

---

## Management Commands

Start the stack:
```bash
docker compose up -d
```

Stop the stack:
```bash
docker compose down
```

View logs:
```bash
# All services
docker compose logs -f

# Specific service (e.g., n8n, runners, searxng)
docker compose logs -f n8n
```

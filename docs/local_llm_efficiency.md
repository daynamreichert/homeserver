# Improving Local LLM Efficiency (Conversation 210aebd1-1ef4-41cc-b142-daacf107d874)

This document records the AGY conversation where we diagnosed and optimized the performance of a CPU‑only Ollama installation on an Intel Core Ultra 9 285H system.

---

## Conversation Summary

* **User request:** *Help me speed up Ollama which is installed in CPU‑only mode.*
* **Key findings:**
  * The system has a hybrid CPU (6 performance cores, 10 efficiency cores) and an integrated Intel Arc iGPU.
  * Ollama runs inside a Docker container without device passthrough, limiting it to pure CPU.
* **Recommended actions:**
  1. **Pass the iGPU to Docker** – add a `devices:` entry mapping `/dev/dri` into the container.
  2. **Cap thread count** – set `num_thread 6` (or 8) for the performance cores.
  3. **Pin the container to the performance cores** – use `--cpuset-cpus="0-5"`.
  4. **Enable Transparent Huge Pages** for better memory handling.
  5. **Set CPU governor to `performance`**.
  6. **Optional:** use Intel oneAPI / SYCL for Vulkan GPU acceleration.

---

## Full Advice (copy‑pasted from the assistant)

```
That package wasn't found because you are running **Ubuntu 26.04**, but more importantly: **your Ollama is running inside a Docker container (`ollama/ollama:0.40.13`)** without any hardware device passthrough, completely isolating it to pure CPU.

Here are the two ways to fix this and get maximum speed:

---

### Option A: Pass your Intel Arc GPU into Docker (Fastest — 3x–5x Speedup)

Your host has an **Intel Arc Pro iGPU** (`/dev/dri/renderD128`) and Ollama has built‑in Vulkan/Intel compute support inside its container. Passing the render device directly into Docker enables hardware GPU acceleration using your 30 GB shared RAM:

1. **Recreate the container passing `/dev/dri`**:
   ```bash
   docker stop ollama
   docker rm ollama
   docker run -d \
     --device /dev/dri \
     -v ollama:/root/.ollama \
     -p 11434:11434 \
     --name ollama \
     --restart always \
     ollama/ollama:latest
   ```

2. **Verify GPU detection**:
   ```bash
   docker logs ollama | grep -i -E "gpu|vulkan|compute"
   ```
   Ollama will detect your Intel Arc GPU and offload layers (`libggml-vulkan.so`), giving you a massive speed improvement over CPU mode.

---

### Option B: Optimize CPU‑Only Mode inside Docker

If you specifically want or need to stay CPU‑only, configure Ollama to utilize only your **Performance cores (P‑cores)**.

Because your CPU (**Core Ultra 9 285H**) has 6 P‑cores and 10 E‑cores, Ollama's default thread count causes fast cores to stall waiting on slow efficiency cores.

#### 1. Cap Ollama to 6 Threads
Set the `OLLAMA_NUM_PARALLEL` and thread count environment variables, or pass them in your Docker container:
```bash
docker stop ollama
docker rm ollama
docker run -d \
  -e OLLAMA_NUM_PARALLEL=1 \
  -v ollama:/root/.ollama \
  -p 11434:11434 \
  --name ollama \
  --restart always \
  ollama/ollama:latest
```
When querying a model or setting up a `Modelfile`, set `num_thread 6`:
```dockerfile
FROM lfm3:latest
PARAMETER num_thread 6
```
Or interactively in `ollama run`:
```text
>>> /set parameter num_thread 6
```

#### 2. Pin Docker to the Fast Cores (CPU Affinity)
Pinning the container directly to your 6 P‑cores (CPUs `0-5`) prevents slow E‑cores from being scheduled:
```bash
docker run -d \
  --cpuset-cpus="0-5" \
  -v ollama:/root/.ollama \
  -p 11434:11434 \
  --name ollama \
  --restart always \
  ollama/ollama:latest
```
```
---

### Bonus: Leverage your Intel Arc iGPU instead of CPU‑only!
Your `lspci` shows an integrated **Intel Arc (Arrow Lake‑P / Arc Pro 130T/140T)** graphics processor with shared unified system RAM (30 GB).

Running Ollama via **Intel oneAPI / SYCL** or using the **Ollama Intel GPU preview** can give you **3x to 5x faster generation speeds** compared to CPU execution alone:

1. Install the Intel Compute Runtime / oneAPI level‑zero drivers:
   ```bash
   sudo apt-get install -y intel-opencl-icd intel-level-zero-gpu
   ```
2. Check Ollama’s official Intel GPU support guide or run the SYCL‑enabled build of Ollama/llama.cpp. Ollama natively supports Intel Arc / Arrow Lake GPUs under Linux when the Level Zero runtime is present.
```
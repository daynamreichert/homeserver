# Local LLM Capacity on the Raspberry Pi 5 (16 GB)

**Host:** Raspberry Pi 5 Model B Rev 1.1 — Broadcom BCM2712, 4× Arm Cortex-A76 (1 thread/core, up to 2.4 GHz), 16 GB LPDDR4X (~15 GiB usable), 512 MB swap on microSD, no dedicated GPU/NPU (VideoCore VII / V3D is not usable by Ollama for LLM compute).

At the time of assessment ~13 GB RAM was available (Docker stack + Elasticsearch using ~3 GB), and the root filesystem had ~13 GB free on microSD.

## Bottom line

This machine is a **CPU-only small-model host**. It can comfortably run **1B–4B quantized models** interactively and **7B–8B Q4 models** at slow but usable speeds. **12B–14B Q4** models fit only with short context and are impractical for chat (batch/offline use at ~1–2 tok/s). Models above ~14B (including most 30B MoE and all 32B+ dense models) do not fit well in 16 GB and should stay on a GPU-capable node.

## Practical tiers

Token rates are approximate expectation ranges for 4-bit llama.cpp/Ollama CPU inference on a Pi 5 at stock clocks; context length and thermal throttling will move them.

| Tier | Example models (Q4_K_M) | Model size | Approx. speed | Verdict |
|------|--------------------------|-----------:|---------------|---------|
| Tiny | Qwen2.5 0.5B, Llama 3.2 1B, Qwen2.5 1.5B | 0.4–1.1 GB | ~20–40 tok/s | Fast; good for classification, extraction, simple automation |
| Small | Gemma 2 2B, Llama 3.2 3B, Qwen2.5 3B, Phi-3.5-mini 3.8B | 1.5–2.5 GB | ~6–15 tok/s | Best interactive quality/speed balance |
| Medium | Llama 3.1 8B, Qwen2.5 7B, Mistral 7B, Gemma 2 9B | 4.5–5.5 GB | ~2–4 tok/s | Fits comfortably; slow chat, fine for background/batch tasks |
| Large (tight) | Qwen2.5 14B, Phi-4 14B, Mistral NeMo 12B | 7.5–9 GB | ~1–2 tok/s | Fits only with small context and little else running |
| Too big | Qwen3-30B-A3B (Q4 ~18 GB), 32B+ dense, 70B | ≥18 GB | — | Does not fit; use swap only at severe speed/quality cost |

## Context and memory notes

- The Ollama compose file currently sets `OLLAMA_CONTEXT_LENGTH=65000`. With `OLLAMA_KV_CACHE_TYPE=q8_0`, an 8B-class model still needs roughly **4 GB of KV cache at 65k tokens**, on top of ~5 GB of weights. That fits in 16 GB but leaves little headroom; a 12–14B model will not fit at that context.
- For hosted chat on this Pi, use **4k–16k context** (e.g. 4096 or 8192), keep `OLLAMA_KV_CACHE_TYPE=q8_0`, and run one request at a time (`OLLAMA_NUM_PARALLEL=1`).
- Disk is a constraint: the microSD root volume has ~13 GB free, so only one 7B–8B model or a few 1B–4B models fit alongside the OS/Docker data. An external SSD is advisable for a larger model library and to avoid SD-card swap wear.
- The VideoCore VII / V3D render device (`/dev/dri/renderD128`) is not supported for Ollama LLM acceleration, so plan on pure CPU inference with all 4 cores.

## Recommended starting points

1. **Fast, responsive local assistant:** Qwen2.5 3B or Llama 3.2 3B at Q4_K_M, 4k–8k context.
2. **Best quality that still fits comfortably:** Llama 3.1 8B or Qwen2.5 7B at Q4_K_M, 4k–8k context, accepting ~2–4 tok/s.
3. **Heavy reasoning / coding:** run on a GPU-equipped machine (`role=llm` worker described in `docs/kubernetes_migration_plan.md`), not on the Pi.

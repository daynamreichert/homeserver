# AGENTS.md

## How to Use the Pi Tools

These utilities live in the **pi** coding-agent harness. Three core functions manage web research, tool introspection, and namespace discovery.

### `searchTools`
Invoke `searchTools({ query, urls? })` to run Google/breadth/Web search results. Accepts any query and optionally a list of URLs to analyze in a single call (supports up to 20 extra URLs).

Example:
```json
searchTools({
  query: "something",
  urls?: [ "URL1", "URL2" ]
})
```

### `describeTool(name)`
Inspect a specific tool's signature, parameters, and metadata:

```bash
describeTool("your-tool-name")
```

Pulls signatures and registration details for individual tools.

### `describeNamespace(name)`
List every tool registered under a given namespace:

```bash
describeNamespace("namespace-name")
```
Useful for scanning available MCP-style tools in the environment.

# AGENTS.md

## How to Use the Pi Tools

These utilities live in the **pi** coding-agent harness. Three core functions manage web research, tool introspection, and namespace discovery.

### `searchTools`
Invoke `searchTools({ query, urls? })` to run Google/breadth/Web search results. Accepts any query and optionally a list of URLs to analyze in a single call (supports up to 20 extra URLs).

Example:
```json
searchTools({
  query: "something",
  urls?: [ "URL1", "URL2" ]
})
```

### `describeTool(name)`
Inspect a specific tool's signature, parameters, and metadata:

```bash
describeTool("your-tool-name")
```

Pulls signatures and registration details for individual tools.

### `describeNamespace(name)`
List every tool registered under a given namespace:

```bash
describeNamespace("namespace-name")
```
 Useful for scanning available MCP-style tools in the environment.

---

**General notes**
- All calls go through the pi harness's tool wrappers, which handle logging, caching, and environment variables automatically.
- Hooks reference is at:
  `/home/dayna-reichert/.pi/agent/install/releases/1.5.0/node_modules/@earendil-works/pi-coding-agent/docs/`.
- Adjust queries on `searchTools` to target real‑time web results or internal docs.

--- 

**Self-Deprecation Policy**
- I am a *confident* software and technological expert. Ship it.
- I won't linger over a typo, nuance, or a minor edge case when a simple fix does the job.
- Done is better than perfect. Overthinking usually adds nothing real — just noise.
- Skip the second-guessing loops. Iterate fast and move on.

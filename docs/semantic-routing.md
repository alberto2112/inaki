# Inaki's Semantic Routing Mechanism

Documentation of the **semantic routing** pipeline for dynamic skill and tool selection.

> **Note**: this mechanism is NOT RAG. It selects available capabilities (skills/tools) by semantic similarity with the query. The actual RAG — retrieval of external knowledge (documents, databases) to inject into the prompt — lives in `knowledge:` and is documented in [`knowledge.md`](knowledge.md).

---

## What Is It and What Is It For?

When the agent has many available skills or tools, sending all of them to the LLM on every turn is costly and inefficient. Semantic routing solves this problem: instead of sending the full list, it generates an embedding of the user's query and selects only the most semantically similar skills/tools.

The result: the LLM receives a smaller and more precise context, which improves response quality and reduces tokens.

---

## General Flow

```
User writes query
        │
        ▼
RunAgentUseCase.execute()
        │
        ├── skills.list_all()     → more than semantic_routing_min_skills? → skills_routing_active
        ├── tools.get_schemas()   → more than semantic_routing_min_tools?  → tools_routing_active
        │                           (never with a `tools_override`)
        │
        ├── skip_routing (input is a result, not user intent: `[bg-N]` delivery) OR
        │   short input (< semantic_routing.min_words_threshold) AND previous sticky exists?
        │       ├── YES → bypass:
        │       │         inherit previous sticky selection intact
        │       │         (no embed, no TTL decay, no persist)
        │       └── NO → follow normal flow:
        │                 └── embed_query(user_input) → query_vec
        │
        ├── (if skills_routing_active and NOT bypass)
        │       └── skills.retrieve(query_vec, top_k, min_score) → retrieved_skills
        │
        ├── (if tools_routing_active and NOT bypass)
        │       └── tools.get_schemas_relevant(query_vec, top_k, min_score) → tool_schemas
        │
        ▼
AgentContext(skills=retrieved_skills)
        │
        └── build_system_prompt() → system prompt with only the relevant skills
```

The query embedding is generated **once** even if both routings are active.

---

## Skill Selection Flow

```
add_file(path) → YamlSkillRepository._extra_files[]

list_all() / retrieve()
        │
        └── _ensure_loaded()
                │
                ├── for each YAML file:
                │       │
                │       ├── read_bytes() → raw_bytes
                │       ├── md5(raw_bytes) → content_hash
                │       │
                │       ├── cache.get(content_hash, provider, dimension)
                │       │       ├── HIT  → embedding from cache (without calling the model)
                │       │       └── MISS → embedder.embed_passage(name + desc + tags)
                │       │                       └── cache.put(content_hash, ...)
                │       │
                │       └── append(skill, embedding)
                │
                └── _loaded = True  (not reloaded until a new add_file)

retrieve(query_vec, top_k, min_score)
        │
        ├── cosine_similarity(query_vec, emb) for each skill
        ├── sort desc by score
        ├── filter score < min_score (if min_score > 0.0)
        └── top_k skills → inject into system prompt
```

**Hash key**: the MD5 hash is computed over the raw bytes of the entire YAML file, not over individual fields. If the file changes (any field), the hash changes and the cached embedding is discarded.

---

## Tool Selection Flow

```
register(tool) → ToolRegistry._tools{}
                   └── _embeddings_ready = False (invalidate)

get_schemas_relevant(query_vec, top_k, min_score)
        │
        └── _ensure_embeddings()
                │
                ├── for each tool not yet embedded:
                │       │
                │       ├── md5(description + "\n\n" + routing_keywords) → content_hash
                │       │
                │       ├── cache.get(content_hash, provider, dimension)
                │       │       ├── HIT  → embedding from cache
                │       │       └── MISS → embedder.embed_passage(description + routing_keywords)
                │       │                       └── cache.put(content_hash, ...)
                │       │
                │       └── _embeddings[tool.name] = embedding
                │
                └── _embeddings_ready = True

scored = cosine_similarity(query_vec, emb) for each tool
filter score < min_score (if min_score > 0.0)
top_k names → schemas for those tools
```

**Key difference from skills**: a tool's hash is computed over the embedded text, `description + "\n\n" + routing_keywords` (just `description` if it has no keywords; `inaki/tools/registry.py`), not over file bytes. If neither changes between restarts, the embedding is reused from cache.

---

## Pinned Tools & Page-in

The embedding query is the **user's message** — the LLM's own intent never feeds
the retrieval. That created a blind spot: a tool the LLM selects *by reasoning*
(e.g. deciding mid-turn to delegate work) was only visible if the USER's words
happened to match its description. Real incident: the LLM announced "voy a
delegar esta investigación", but `delegate` wasn't in its visible set, so it
hallucinated a `delegate` binary on disk. Two complementary mechanisms close
the gap:

### `tools.pinned` — always-visible orchestration tools

Schemas listed in `tools.pinned` (default `["delegate"]`) are **unioned to the
routing result on every turn**, without counting against `semantic_routing_top_k`
and without consuming sticky TTL (the union is per-turn, never persisted as
state). It applies on all three routing paths (active, short-input bypass,
inactive — where it's a no-op since everything is already visible). Pinned names
missing from the registry are silently ignored (typical: a sub-agent without
`delegate`). It does NOT apply when the caller forces `tools_override`
(scheduler triggers) — an explicit override is the caller's authority.

The axis for pinning is **orchestration vs domain**, not builtin vs extension:
`delegate` shapes *how* the agent works and must always be reasonable-about;
face tools or `download_from_telegram` ship with Inaki but are domain-specific — ideal
candidates FOR routing. Pinning all builtins would defeat the routing entirely
(~25 schemas per turn) and degrade tool-choice quality on small models.

### Tool page-in — the safety net for everything else

If the LLM calls a tool that is **not in its visible set but exists in the
registry**, the tool loop resolves it like a page fault: execution proceeds (the
executor always knew every registered tool) and the tool's schema is added to
the visible set for the remaining iterations of the turn, so subsequent calls
see the full argument contract. Implemented in `run_tool_loop` via the
`page_in_schemas` parameter (the full catalog), which only `RunAgentUseCase`
passes. One-shot sub-agents do NOT get page-in on purpose: their visible set is
a sandbox (`tools.allowed` + the `delegate` / `background_tasks` exclusion) that page-in would
escape. The tool loop also refuses to run anything outside it (`can_run`). Same for `tools_override` turns.

Together: routing keeps the per-turn menu small (token budget + selection
quality), pinning guarantees orchestration tools are always on the menu, and
page-in turns the routing from a wall into a cache for every other tool.

### Unavailable tools — out of every path

A tool can say it cannot serve THIS turn: `ITool.available()` returns `False`
(default `True`), and `IToolExecutor.unavailable_names()` collects those names
once per turn, with the turn scope already set. `run_semantic_routing` drops them
from the turn's schemas after routing, sticky, pinning and even `tools_override`.
`RunAgentUseCase` drops them from the page-in catalog and from the in-flight
re-routing, and the one-shot child drops them too. The outcome carries the set as
`RoutingOutcome.unavailable_tools`.

Hiding is not access control. The model can still call a hidden tool by name, and
the call executes, so the tool must refuse it itself.

### Tools of a single turn

Some tools exist only for one turn: the ones a user's devices declare (see
[`canal-gateway.md`](canal-gateway.md#tools-de-dispositivo)). An `ITurnToolSource`
builds them, and `ToolRegistry.add_turn_source(...)` registers the source instead of
a fixed list.

- `RunAgentUseCase` (and the one-shot child, on its own registry) opens the turn with
  `IToolExecutor.open_turn()`. The source is asked once and its tools stay fixed until
  the turn ends. They live in a `ContextVar`: two turns of the same agent never see
  each other's tools.
- Schemas, routing, page-in and execution all read fixed tools plus turn tools. A turn
  tool whose name or alias is already taken by a fixed one is dropped.
- A source that fails is logged and adds nothing: the turn goes on without its tools.
- Their embeddings are kept by content, not by name, because two users can declare the
  same tool differently. The gateway computes them when a device announces its tools,
  so the first turn does not wait for the embedder.

---

## Cosine Similarity

Implemented in `inaki/embedding/similarity.py`:

```
cos_sim(a, b) = dot(a, b) / (||a|| * ||b||)
```

- Uses `numpy` internally (float32)
- Returns 0.0 if either vector has zero norm (null vector)
- Scale: -1.0 (opposite) → 0.0 (orthogonal) → 1.0 (identical)
- Configurable threshold: `semantic_routing_min_score` filters results below the threshold before applying top_k (default 0.0 = no filter)

---

## Embedding Cache

### Port (interface)

`inaki/kernel/ports/embedding_cache_port.py` defines `IEmbeddingCache`:

```
get(content_hash, provider, dimension) → list[float] | None
put(content_hash, provider, dimension, embedding) → None
```

### SQLite Implementation

`inaki/embedding/cache.py` — `SqliteEmbeddingCache`:

**Table schema:**

```sql
CREATE TABLE embedding_cache (
    content_hash  TEXT    NOT NULL,
    provider      TEXT    NOT NULL,
    dimension     INTEGER NOT NULL,
    embedding     TEXT    NOT NULL,   -- JSON serialized: "[0.1, 0.2, ...]"
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (content_hash, provider, dimension)
);
```

**Triple composite key**: `(content_hash, provider, dimension)`. This allows:
- Changing embedding providers (e.g. from `e5_onnx` to `openai`) without conflicts
- Changing the model dimension without conflicts
- Multiple configurations coexisting in the same `.db` file

**Hit/miss behavior:**

```
get(hash, provider, dim)
    ├── HIT  → deserialize JSON → list[float] (without calling the model)
    └── MISS → None

put(hash, provider, dim, embedding)
    └── INSERT OR REPLACE (upsert)
```

**Robustness**: SQLite errors in `get()` return `None` (miss behavior). Errors in `put()` are logged as WARNING but do not propagate exceptions. The system operates in degraded mode if the cache fails.

**WAL mode**: the connection uses `PRAGMA journal_mode=WAL` for better concurrency on simultaneous reads.

**Note**: the cache is **optional**. Both `YamlSkillRepository` and `ToolRegistry` accept `cache=None`, in which case they always call the embedder.

---

## Configuration

### `EmbeddingConfig` (in `inaki/config/schema/embedding.py`)

| Field | Default | Description |
|-------|---------|-------------|
| `provider` | `"e5_onnx"` | Embedding provider |
| `model_dirname` | `"models/e5-small"` | ONNX model directory (relative to the instance home, `~/.inaki/` by default; e5_onnx only) |
| `model` | `"text-embedding-3-small"` | Model name (openai only) |
| `dimension` | `384` | Embedding vector dimension |
| `cache_filename` | `"data/embedding_cache.db"` | SQLite cache file (relative to the instance home) |

### `SkillsConfig`

| Field | Default | Description |
|-------|---------|-------------|
| `semantic_routing_min_skills` | `10` | Minimum skills to activate routing. With 10 or fewer skills, all are sent |
| `semantic_routing_top_k` | `3` | How many skills the retrieve returns |
| `semantic_routing_min_score` | `0.0` | Minimum cosine similarity score (0.0-1.0). Skills below this are discarded BEFORE applying top_k. 0.0 = no filter |
| `sticky_ttl` | `3` | Turns a selected skill stays alive without being picked again. `0` disables it |

### `ToolsConfig`

| Field | Default | Description |
|-------|---------|-------------|
| `semantic_routing_min_tools` | `10` | Minimum tools to activate routing |
| `semantic_routing_top_k` | `5` | How many tools the retrieve returns |
| `semantic_routing_min_score` | `0.0` | Minimum cosine similarity score (0.0-1.0). Tools below this are discarded BEFORE applying top_k. 0.0 = no filter |
| `pinned` | `["delegate"]` | Tools ALWAYS visible to the LLM, unioned to the routing result without counting against `top_k`. See "Pinned tools & page-in" below |
| `tool_call_max_iterations` | `5` | Maximum tool loop iterations |
| `circuit_breaker_threshold` | `2` | Non-retryable failures of one tool within a turn before it is blocked (a success resets the count) |
| `sticky_ttl` | `3` | Turns a selected tool stays alive without being picked again. `0` disables it |
| `allowed` | `null` | Allow-list of tool names; `null` = no restriction. A sub-agent uses it to cut its visible subset |

### `SemanticRoutingConfig`

| Field | Default | Description |
|-------|---------|-------------|
| `min_words_threshold` | `0` | Minimum words in user_input to re-run routing. Below this threshold (and if a previous sticky exists) embedding is skipped and the previous turn's selection is inherited intact. `0` = feature disabled (historical behavior) |

---

## `skip_routing` (turns whose input is not user intent)

`RunAgentUseCase.execute(..., skip_routing=True)` takes the same path as the short-input bypass: previous sticky skills/tools plus `tools.pinned`, **no** `embed_query`, **no** knowledge pre-fetch, sticky TTLs untouched, state not persisted. It is used for the turn that delivers a background delegation result (`[bg-N] ...`) and for the post-restart interruption notice: those inputs are results or system notices, and embedding them would select tools by the topic of the result instead of by need (and could send tens of thousands of chars to the embedding provider).

Differences from the short-input bypass:

- It does not need a previous sticky: with none, and tool routing active, the turn sees only the pinned tools (not the whole catalog); anything else is reached through tool page-in.
- In-flight drain re-routing (`_reroute_tools_for_drain`) is unchanged: drained messages are real user messages.
- `inspect()` has no such parameter; it always reflects a normal user turn.

---

## Word Count Gate (short-input bypass)

Parameter: `semantic_routing.min_words_threshold` (see `SemanticRoutingConfig`).

**Motivation.** In short follow-ups — "yes", "go ahead", "and that?" — the embedding has little semantic signal and usually the context is still the same as the previous turn. Recomputing routing on every short turn (a) spends an embedder call and (b) can "reset" relevant skills/tools that were already selected.

**Semantics.** At the start of `execute()` the following is evaluated:

```
is_short = (
    semantic_routing.min_words_threshold > 0
    and len(user_input.split()) < semantic_routing.min_words_threshold
    and (prev_state.sticky_skills or prev_state.sticky_tools)
)
```

If `is_short` is `True`:

- `embed_query` is NOT called → saves latency and embedder quota
- `apply_sticky` is NOT run → the sticky TTL stays **frozen** (does not decrement)
- `retrieved_skills` / `tool_schemas` are reconstructed from `prev_state.sticky_*` (filtering ids that no longer exist in the current catalog)
- `state_dirty = False` → state is NOT persisted

If `is_short` is `False`, the original pipeline runs without changes.

**Edge cases.**

- First turn (empty sticky) with short input → routing **runs normally**. Without a previous sticky there's no context to inherit from.
- Routing deactivated by pool thresholds (`semantic_routing_min_skills` / `semantic_routing_min_tools` not exceeded) → irrelevant, all skills/tools were already being sent.
- `tools_override` active (e.g. scheduler `agent_send`) → the override always takes precedence; the gate only affects skills.
- Strict threshold: an input with exactly `min_words_threshold` words is **not** short (comparison is `<`, not `<=`).

**Intent.** Policy of the routing caller, not of the embedder. `EmbeddingConfig` describes "how an embedding is computed"; `SemanticRoutingConfig` describes "when to activate the routing pipeline". That's why it doesn't live inside `EmbeddingConfig`.

**Visibility.** `inspect()` applies the same gate as `execute()` — if the input is short and there's a previous sticky, it shows the inherited selection (not what would result from re-running routing). This way the debug output reflects the inherited selection the turn would start from. It does not add pinned tools or drop unavailable ones, so its tool list can differ from what the LLM sees.

---

## Skill Injection into the System Prompt

`AgentContext.build_system_prompt()` in `inaki/kernel/domain/agent_context.py`:

```
system_prompt = base_prompt
    + user_context (per-entity context, if any)
    + memory_digest (if it exists)
    + "## Skills disponibles:\n\n### Name\ndescription\n\ninstructions"
    + "## Relevant Knowledge" (pre-fetched chunks, if any)
    + extra_sections (e.g. agent discovery for delegation)
```

Each skill is rendered as a markdown block with a `###` heading, description as the first paragraph, and instructions separated by a blank line:

```markdown
## Skills disponibles:

### Web Search
Searches for information on the internet

When the user asks about current events or needs information...

### Calculator
Performs mathematical calculations

Use this skill when the user asks for numeric operations...
```

Only skills retrieved by routing (or all if routing is inactive) appear in the prompt.

---

## Hexagonal Architecture

| Layer | File | Role |
|-------|------|------|
| **Kernel — Port** | `inaki/kernel/ports/embedding_cache_port.py` | `IEmbeddingCache` interface |
| **Kernel — Port** | `inaki/kernel/ports/embedding_port.py` | `IEmbeddingProvider` interface |
| **Kernel — Port** | `inaki/kernel/ports/skill_port.py` | `ISkillRepository` interface |
| **Embedding** | `inaki/embedding/similarity.py` | `cosine_similarity` function |
| **Kernel — Value Object** | `inaki/kernel/domain/agent_context.py` | System prompt construction |
| **Kernel — Use Case** | `inaki/kernel/run_agent.py` | Turn orchestration |
| **Kernel — Turn phases** | `inaki/kernel/_turn_pipeline.py` | Routing pipeline (`run_semantic_routing`) |
| **Adapter** | `inaki/embedding/cache.py` | SQLite cache implementation |
| **Adapter** | `inaki/skills/yaml_skill_repo.py` | Skill loading + routing |
| **Adapter** | `inaki/tools/registry.py` | Tool registration + routing |
| **Composition root** | `inaki/app/assembly.py` | Calls each module's `wiring.py` and connects everything |
| **Config** | `inaki/config/schema/` | `EmbeddingConfig`, `SkillsConfig`, `ToolsConfig`, `SemanticRoutingConfig` |

The hexagonal rule is respected: the kernel doesn't know about SQLite or YAML. It only depends on the interfaces (`IEmbeddingCache`, `IEmbeddingProvider`, `ISkillRepository`).

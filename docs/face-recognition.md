# Face Recognition — Technical Guide

Pipeline for processing photos: face detection, matching against the registry, scene description, and visual annotation.

## General Architecture

The diagram follows the Telegram path. The gateway channel runs the same
`ProcessPhotoUseCase` for photos sent from the app (`inaki/channels/gateway/media.py`).

```
Telegram photo
     │
     ▼
handle_photo (inaki/channels/telegram/media.py)
     │  identity gate (self._gate.admit)
     │  album branch (media_group_id → debounce + @album turn, no face/scene)
     │
     ▼
extract_photo_payload → JPEG bytes (highest resolution)
     │  saved to <workspace>/telegram/<file_unique_id>.jpg
     │
     ▼
record_photo_message("@photo at <path> ...") → history_id (row in history.db)
     │
     ▼
ProcessPhotoUseCase.execute(image_bytes, history_id, ...)
     │
     ├── IVisionPort.detect_and_embed → list[FaceDetection]
     │        InsightFaceVisionAdapter (lazy-load)
     │
     ├── IFaceRegistryPort.find_matches → FaceMatch per face
     │        SqliteFaceRegistryAdapter (faces.db / sqlite-vec)
     │
     ├── ISceneDescriberPort.describe_image → scene text
     │        AnthropicSceneDescriberAdapter | OpenAI | Groq | DeepSeek
     │
     ├── IPhotoAnnotator.draw_numbered → annotated PNG/JPEG bytes
     │        PillowPhotoAnnotator
     │
     └── IMessageFaceMetadataRepo.save → message_face_metadata
              SqliteMessageFaceMetadataRepo (history.db)
     │
     ▼
ProcessPhotoResult(text_context, annotated_image, should_skip_run_agent)
     │
     ▼
update_message_content(history_id, "@photo ... + @analysis: <text_context>")
     │
     ▼
RunAgentUseCase.execute(user_input=None)   ← history-derived turn (normal LLM pipeline)
```

## Databases

| DB | Path | Contents |
|----|------|----------|
| `faces.db` | `~/.inaki/data/faces.db` | Persons + embeddings (sqlite-vec `FLOAT[512]`) |
| `history.db` | `~/.inaki/data/history.db` | History + `message_face_metadata` side-table |

The two DBs are independent: deleting `faces.db` removes only the face registry; the message history remains intact.

### faces.db Schema

```sql
CREATE TABLE schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- key = 'embedding_dim', value = '512'

CREATE TABLE persons (
    id               TEXT    PRIMARY KEY,
    nombre           TEXT,
    apellido         TEXT,
    fecha_nacimiento TEXT,
    relacion         TEXT,
    notes            TEXT,
    categoria        TEXT    DEFAULT NULL,   -- NULL=normal, 'ignorada'=permanent skip
    embeddings_count INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
CREATE INDEX idx_persons_categoria ON persons(categoria);

CREATE TABLE person_embeddings (
    id                TEXT    PRIMARY KEY,
    person_id         TEXT    NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    source_history_id INTEGER,
    source_face_ref   TEXT,
    created_at        TEXT    NOT NULL
);
CREATE INDEX idx_pemb_person ON person_embeddings(person_id);

CREATE VIRTUAL TABLE person_embeddings_vec USING vec0(
    embedding_id TEXT PRIMARY KEY,
    embedding    FLOAT[512]   -- the dimension comes from the configured model
);
```

### message_face_metadata Schema (in history.db)

```sql
CREATE TABLE message_face_metadata (
    history_id      INTEGER PRIMARY KEY,   -- no FK to history; upsert by history_id
    agent_id        TEXT    NOT NULL,
    channel         TEXT    NOT NULL DEFAULT '',
    chat_id         TEXT    NOT NULL DEFAULT '',
    faces_json      TEXT    NOT NULL,      -- JSON: serialized FaceMatch list
    embeddings_blob BLOB    NOT NULL,
    created_at      TEXT    NOT NULL
);
CREATE INDEX idx_mfm_thread ON message_face_metadata(agent_id, channel, chat_id, history_id DESC);
```

`faces_json` serializes the face matches of the message (each with its `face_ref`, match and candidates); the embeddings go in `embeddings_blob`.

**face_ref format**: `"{history_id}#{face_idx}"` — globally unique key to refer to a specific face in a message. Tools receive it as an argument for subsequent enrollment operations.

## InsightFace Lazy-Load

The model (size depends on `faces.model`: ~200 MB for the default `buffalo_sc`, ~1 GB for `buffalo_l`) **is not loaded at daemon startup**. It is loaded the first time a photo is received. Implemented with a lazy singleton in the adapter's `_get_app()`:

```python
def _get_app(self) -> FaceAnalysis:
    if self._app is None:
        self._app = FaceAnalysis(name=self._model_name, providers=["CPUExecutionProvider"])
        self._app.prepare(ctx_id=0, det_size=(640, 640))
    return self._app
```

The first analysis takes ~5-10 seconds on Pi 5. Subsequent ones are instantaneous.

## Embedding Dimension Validation

On each operation, `SqliteFaceRegistryAdapter` checks that `schema_meta.embedding_dim` matches the dimension it was built with (fixed at 512). If they don't match, it raises `EmbeddingDimensionMismatchError` with a descriptive message.

**If you change `faces.model`**: the stored embeddings belong to the previous model and are no longer comparable. The dimension check does not detect this, so delete the database yourself:

```bash
sudo systemctl stop inaki
rm ~/.inaki/data/faces.db
sudo systemctl start inaki   # faces.db is recreated on first use
# re-enroll all persons via register_face / add_photo_to_person
```

## Person Categories

The `categoria` column (`TEXT`) in `persons` is extensible without migrations:

| Value | Meaning |
|-------|---------|
| `NULL` | Normal person — appears in matching |
| `'ignorada'` | Registered via `skip_face` — silently filtered out by `ProcessPhotoUseCase` |

A new value needs no schema change: it only has to be written and handled by the code.

## Available Face Tools

All tools are registered on the agent when `photos.enabled=true` and the `faces` extra is installed.

| Tool | Description |
|------|-------------|
| `register_face` | Registers a new face as a person (face_ref → person_id) |
| `add_photo_to_person` | Adds a photo embedding to an existing person |
| `update_person_metadata` | Updates a person's first and last name, birth date, relationship and notes |
| `list_known_persons` | Lists all persons in the registry |
| `forget_person` | Deletes a person and all their embeddings |
| `skip_face` | Marks a face to be permanently ignored |
| `merge_persons` | Merges two persons into one (deduplicates) |
| `find_duplicate_persons` | Detects pairs of persons with similar embeddings |

## Nightly Deduplication Job

If `photos.dedup.enabled=true`, the built-in task `face_dedup_nightly` (id=2) is seeded in the scheduler. By default it runs at 3am (`"0 3 * * *"`). The job sends the first agent with photos enabled the task:

> "Ejecutá la herramienta find_duplicate_persons y reportá los pares de personas duplicadas que encontrés, si hay alguno."

Configurable via `photos.dedup.schedule` and `photos.dedup.similarity_threshold`.

## Minimal Configuration

```yaml
# ~/.inaki/config/global.yaml  (mode 600 — never commit it, it holds credentials)
photos:
  enabled: true
  scene:
    provider: anthropic
    model: claude-haiku-4-5-20251001
    api_key: "sk-ant-..."
```

### Per-agent scene

`photos.scene` is the default for every agent; each agent's `config.yaml` (`agents/main/<id>/`) can override it
field by field (for example, its own `prompt_template` so it describes photos in its own
voice). It is the **only** part of `photos` an agent can override: `faces` (one model in
RAM, one shared `faces.db`), `dedup` and `enabled` belong to the harness, and declaring
them in an agent aborts the load naming the field.

```yaml
# ~/.inaki/agents/main/cronista/config.yaml
photos:
  scene:
    prompt_template: "Describí la foto con tono de crónica…"
```

See the full configuration reference in [`config-reference.md`](config-reference.md).

## Bootstrap from Scratch

```bash
# 1. Stop the daemon
sudo systemctl stop inaki

# 2. Install the optional `faces` extra (insightface), e.g. from the repo venv:
.venv/bin/pip install -e ".[faces]"

# 3. Add the photos: block in global.yaml (api_key included)
# 4. Restart — faces.db is created automatically on first use
sudo systemctl start inaki

# 5. Send a photo via Telegram
# 6. The agent will detect the face and offer to register it (in private chat)
# 7. Reply with the name to enroll: register_face
```

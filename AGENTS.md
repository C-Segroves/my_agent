# Multi-agent Ollama pipeline

This project uses a **single Ollama** HTTP endpoint (`ollama.base_url` in `backend/config.yaml`, overridable with `OLLAMA_BASE_URL`). Model names for the UI come from Ollama `GET /api/tags` via the backend `GET /models` route.

## Agents

1. **Router** — Classifies the user message into exactly one of: `tool`, `code`, `plan`, `conversation`. Prompt: `backend/prompts/router.md`.
2. **Specialist** — One of four prompts (`tool.md`, `code.md`, `plan.md`, `conversation.md`) combined with the user message. The specialist model is chosen per intent in the UI.

## Data model

- **`chat_turns`** — One row per user send: `conversation_id`, `user_message`, `final_intent`, `final_response`.
- **`agent_trace`** — Ordered steps for that turn (`seq`): router output and specialist output, with optional `thinking_text` and full Ollama payload in `raw_response` (JSONB).

Legacy tables (`conversations`, `context_log`, `model_config`) may still exist for older flows; the new chat path uses `chat_turns` + `agent_trace` only.

## Run

```bash
cd backend
# ensure config.yaml has db + ollama.base_url
python app.py
```

Open `http://127.0.0.1:5000/`. Pick models for Router, Tool, Code, Plan, and Conversation from the same Ollama model list.

## API (UI contract)

- `GET /models` — `{ "models": [{ "name": "..." }], "base_url": "..." }` from Ollama `/api/tags`.
- `POST /chat` — JSON body: `message`, optional `conversation_id`, and required `router_model`, `tool_model`, `code_model`, `plan_model`, `conversation_model` (each an Ollama model name). Response: `final_intent`, `final_response`, `trace` (router step then specialist step, each with `raw_response`).

## Schema

Apply new tables with the `chat_turns` / `agent_trace` section in `setup.sql`, or rely on `init_db()` in `app.py` which creates them if missing.

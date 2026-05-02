# my_agent

Flask backend that runs a **multi-step Ollama chat pipeline** (router intent plus specialist prompts), with optional **PostgreSQL** storage, **RAG** ingestion, and **Gitea** repo/file ingestion. The UI is served as static assets under `frontend/`.

See **[AGENTS.md](AGENTS.md)** for agent behavior, data model, and API shape.

## Requirements

- **Python** 3.10+
- **PostgreSQL** (connection settings in config; password can come from `RAG_DB_PASSWORD` / `DB_PASSWORD` via env)
- **Ollama** reachable over HTTP (defaults and overrides in config / Settings)
- Optional: **Gitea** base URL and token for repo ingest (`GITEA_BASE_URL`, `GITEA_TOKEN`, or Settings)

## Setup

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Create **`backend/config.yaml`** (this file is gitignored; do not commit secrets). At minimum define `db` (host, database, user, password, port) and `ollama.base_url` unless you rely entirely on **`runtime_settings.json`** (written from the Settings UI) and environment variables.

Optional:

- **`backend/.env`** — local env vars (gitignored)
- **`backend/runtime_settings.json`** — Ollama server list, Gitea fields, timeouts (gitignored)

## Run

From **`backend/`**:

```bash
python app.py
```

This starts **uvicorn** with reload on **port 5000**. Open **http://127.0.0.1:5000/**.

Alternative (explicit ASGI):

```bash
uvicorn asgi:application --host 0.0.0.0 --port 5000 --reload
```

## Repository layout

| Path | Role |
|------|------|
| `backend/` | Flask app, prompts, RAG and Gitea clients |
| `frontend/` | Static UI (`index.html` and related assets) |
| `AGENTS.md` | Agent pipeline and API notes |

## License

See [LICENSE](LICENSE).

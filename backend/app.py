from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
import yaml
from flask import Flask, request, jsonify, send_file, make_response
from flask_cors import CORS
from git import Repo, InvalidGitRepositoryError
from dotenv import load_dotenv
from psycopg2.extras import Json

from ollama_client import ollama_generate, ollama_tagged_model_sublists
from gitea_client import (
    download_repo_tarball_bytes,
    extract_tar_gz_to_dir,
    fetch_file_raw,
    list_repo_text_files,
    list_user_repos,
)
from document_processor import (
    ingest_document_generic,
    ingest_folder_generic,
)
from endpoint_pool import get_global_dispatcher

app = Flask(__name__)
CORS(app)

_BACKEND_DIR = Path(__file__).resolve().parent
_RUNTIME_SETTINGS_PATH = _BACKEND_DIR / "runtime_settings.json"
_INTENTS = frozenset({"tool", "code", "plan", "conversation"})

DEFAULT_TIMEOUTS: dict[str, float] = {
    "ollama_router_timeout_seconds": 30.0,
    "ollama_specialist_timeout_seconds": 360.0,
    "ollama_ingest_summary_timeout_seconds": 120.0,
    "ollama_followup_timeout_seconds": 180.0,
    "python_exec_max_seconds": 120.0,
    "python_run_block_default_seconds": 60.0,
    "python_modal_default_seconds": 60.0,
}


def _merged_timeouts(rt: dict) -> dict[str, float]:
    out = dict(DEFAULT_TIMEOUTS)
    raw = rt.get("timeouts")
    if isinstance(raw, dict):
        for k in DEFAULT_TIMEOUTS:
            if k not in raw:
                continue
            try:
                v = float(raw[k])
                out[k] = max(1.0, min(v, 86400.0))
            except (TypeError, ValueError):
                pass
    return out


def app_timeouts() -> dict[str, float]:
    return CONFIG.get("timeouts") or dict(DEFAULT_TIMEOUTS)


def _load_runtime_settings_flat() -> dict:
    if not _RUNTIME_SETTINGS_PATH.is_file():
        return {}
    try:
        with open(_RUNTIME_SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_runtime_settings_flat(updates: dict) -> None:
    cur = _load_runtime_settings_flat()
    for k, v in updates.items():
        if v is None or (isinstance(v, str) and not v.strip()):
            cur.pop(k, None)
        else:
            cur[k] = v.strip() if isinstance(v, str) else v
    _RUNTIME_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _RUNTIME_SETTINGS_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=2)
    tmp.replace(_RUNTIME_SETTINGS_PATH)


def _mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 6:
        return "********"
    return "********" + token[-4:]


_GIT_SSH_IDENTITY_PATH = _BACKEND_DIR / "exec_sandbox" / ".git_ssh_identity"


def _materialize_git_ssh_identity(rt: dict) -> None:
    """Write SSH private key from runtime_settings for Git SSH clones (GIT_SSH_COMMAND)."""
    raw = rt.get("git_ssh_private_key")
    if not isinstance(raw, str) or not raw.strip():
        os.environ.pop("GIT_SSH_COMMAND", None)
        try:
            if _GIT_SSH_IDENTITY_PATH.is_file():
                _GIT_SSH_IDENTITY_PATH.unlink()
        except OSError:
            pass
        return
    _GIT_SSH_IDENTITY_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = raw.strip()
    if not text.endswith("\n"):
        text += "\n"
    _GIT_SSH_IDENTITY_PATH.write_text(text, encoding="utf-8")
    try:
        os.chmod(_GIT_SSH_IDENTITY_PATH, 0o600)
    except OSError:
        pass
    ssh_bin = shutil.which("ssh") or "ssh"
    ipath = str(_GIT_SSH_IDENTITY_PATH.resolve())
    os.environ["GIT_SSH_COMMAND"] = (
        f"{shlex.quote(ssh_bin)} -i {shlex.quote(ipath)} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    )


def _apply_runtime_db_overrides(cfg: dict, rt: dict) -> None:
    """Merge DB fields from runtime_settings (after yaml + env). Non-empty values override."""
    if str(rt.get("db_host") or "").strip():
        cfg["db"]["host"] = str(rt["db_host"]).strip()
    if str(rt.get("db_database") or "").strip():
        cfg["db"]["database"] = str(rt["db_database"]).strip()
    if str(rt.get("db_user") or "").strip():
        cfg["db"]["user"] = str(rt["db_user"]).strip()
    if str(rt.get("db_password") or "").strip():
        cfg["db"]["password"] = str(rt["db_password"]).strip()
    if rt.get("db_port") is not None and str(rt.get("db_port")).strip():
        try:
            cfg["db"]["port"] = int(rt["db_port"])
        except (TypeError, ValueError):
            pass


def load_config():
    load_dotenv()
    config_path = _BACKEND_DIR / "config.yaml"
    if not config_path.is_file():
        raise FileNotFoundError(f"config.yaml not found at {config_path}")

    with open(config_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    cfg.setdefault("db", {})
    cfg["db"]["host"] = os.getenv("RAG_DB_HOST", cfg["db"].get("host"))
    cfg["db"]["database"] = os.getenv("RAG_DB_DATABASE", cfg["db"].get("database"))
    cfg["db"]["user"] = os.getenv("RAG_DB_USER", cfg["db"].get("user"))
    cfg["db"]["password"] = os.getenv("RAG_DB_PASSWORD", cfg["db"].get("password"))
    _port_raw = os.getenv("RAG_DB_PORT", cfg["db"].get("port", 5432))
    try:
        cfg["db"]["port"] = int(_port_raw)
    except (TypeError, ValueError):
        cfg["db"]["port"] = 5432

    rt = _load_runtime_settings_flat()
    _apply_runtime_db_overrides(cfg, rt)
    if os.getenv("RAG_DB_HOST", "").strip():
        cfg["db"]["host"] = os.getenv("RAG_DB_HOST", "").strip()
    if os.getenv("RAG_DB_DATABASE", "").strip():
        cfg["db"]["database"] = os.getenv("RAG_DB_DATABASE", "").strip()
    if os.getenv("RAG_DB_USER", "").strip():
        cfg["db"]["user"] = os.getenv("RAG_DB_USER", "").strip()
    if os.getenv("RAG_DB_PASSWORD", "").strip():
        cfg["db"]["password"] = os.getenv("RAG_DB_PASSWORD", "").strip()
    if os.getenv("RAG_DB_PORT", "").strip():
        try:
            cfg["db"]["port"] = int(os.getenv("RAG_DB_PORT", "").strip())
        except ValueError:
            pass

    required = ["host", "database", "user", "password"]
    missing = [key for key in required if not cfg["db"].get(key)]
    if missing:
        raise ValueError(f"Missing required database config: {missing}.")

    cfg.setdefault("ollama", {})
    yaml_ollama = cfg.get("ollama") if isinstance(cfg.get("ollama"), dict) else {}
    yaml_default_base = str(yaml_ollama.get("base_url") or "http://127.0.0.1:11434").strip().rstrip("/")
    _gdef = {"base_url": "", "token": ""}
    _yg = cfg.get("gitea")
    if isinstance(_yg, dict):
        cfg["gitea"] = {**_gdef, **_yg}
    else:
        cfg["gitea"] = dict(_gdef)

    # Persisted UI / local overrides (backend/runtime_settings.json); rt already loaded above
    ollama_servers: list[str] = []
    raw_os = rt.get("ollama_servers")
    if isinstance(raw_os, list) and raw_os:
        ollama_servers = [str(u).strip().rstrip("/") for u in raw_os if str(u).strip()]
    if not ollama_servers and str(rt.get("ollama_base_url") or "").strip():
        ollama_servers = [str(rt["ollama_base_url"]).strip().rstrip("/")]
    if not ollama_servers:
        ollama_servers = [yaml_default_base]
    seen: set[str] = set()
    deduped: list[str] = []
    for u in ollama_servers:
        if u not in seen:
            seen.add(u)
            deduped.append(u)
    ollama_servers = deduped

    if "gitea_base_url" in rt:
        cfg["gitea"]["base_url"] = str(rt.get("gitea_base_url") or "").strip().rstrip("/")
    if "gitea_token" in rt:
        cfg["gitea"]["token"] = str(rt.get("gitea_token") or "")

    # Non-empty env vars only (so blank entries in .env do not clobber saved runtime_settings)
    _oe = os.environ.get("OLLAMA_BASE_URL")
    if _oe and str(_oe).strip():
        ollama_servers = [str(_oe).strip().rstrip("/")]

    cfg["ollama"]["servers"] = ollama_servers
    cfg["ollama"]["base_url"] = ollama_servers[0]
    _ge = os.environ.get("GITEA_BASE_URL")
    if _ge and str(_ge).strip():
        cfg["gitea"]["base_url"] = str(_ge).strip().rstrip("/")
    _gt = os.environ.get("GITEA_TOKEN")
    if _gt and str(_gt).strip():
        cfg["gitea"]["token"] = str(_gt).strip()

    cfg.setdefault("rag", {})
    cfg["rag"].setdefault("max_context_tokens", 2048)
    cfg["rag"].setdefault("default_ingest_model", "llama3.2:3b")
    cfg["rag"].setdefault("git_temp_dir", str(_BACKEND_DIR / "rag_git_repos"))

    cfg["timeouts"] = _merged_timeouts(rt)
    _materialize_git_ssh_identity(rt)

    return cfg


CONFIG = load_config()


def reload_config() -> None:
    global CONFIG
    CONFIG = load_config()

# Prompts loaded from backend/prompts/*.md
PROMPTS: dict[str, str] = {}


def load_prompts() -> None:
    global PROMPTS
    for name in ("router", "tool", "code", "plan", "conversation", "execution_followup"):
        p = _BACKEND_DIR / "prompts" / f"{name}.md"
        PROMPTS[name] = p.read_text(encoding="utf-8").strip() if p.is_file() else ""


load_prompts()


def ollama_base() -> str:
    """Primary Ollama HTTP base URL (first configured server)."""
    return str(CONFIG["ollama"]["base_url"]).rstrip("/")


def ollama_servers_list() -> list[str]:
    raw = CONFIG.get("ollama") or {}
    s = raw.get("servers")
    if isinstance(s, list) and s:
        return [str(u).strip().rstrip("/") for u in s if str(u).strip()]
    return [ollama_base()]


def _ollama_host_port_label(base_url: str) -> str:
    u = urlparse((base_url or "").strip())
    host = u.hostname or ""
    if not host:
        tail = (base_url or "").strip()
        for prefix in ("https://", "http://"):
            if tail.lower().startswith(prefix):
                tail = tail[len(prefix) :]
        return tail.split("/")[0] or "?"
    port = u.port
    if port is None and u.scheme in ("http", "https", ""):
        port = 11434
    if port:
        return f"{host}:{port}"
    return host


def split_ollama_model_choice(choice: str) -> tuple[str, str]:
    """
    UI sends '<base_url>\\t<model_name>' per role. Legacy plain model names use the first server.
    """
    s = (choice or "").strip()
    if not s:
        return ollama_base(), ""
    if "\t" in s:
        base, _, model = s.partition("\t")
        base = base.strip().rstrip("/")
        model = model.strip()
        if base and model:
            return base, model
    return ollama_base(), s


def get_db_connection():
    return psycopg2.connect(**CONFIG["db"])


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_turns (
            id SERIAL PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            user_message TEXT NOT NULL,
            final_intent TEXT,
            final_response TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_turns_conversation ON chat_turns(conversation_id);"
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_trace (
            id SERIAL PRIMARY KEY,
            turn_id INTEGER NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            agent_kind TEXT NOT NULL,
            model_name TEXT,
            output_text TEXT,
            thinking_text TEXT,
            raw_response JSONB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_trace_turn ON agent_trace(turn_id);"
    )
    conn.commit()
    cursor.close()
    conn.close()


def parse_router_intent(router_text: str) -> str:
    if not (router_text or "").strip():
        return "conversation"
    line = router_text.strip().splitlines()[0].strip().lower()
    line = re.sub(r"[`'\"]+", "", line)
    token = re.split(r"[^\w-]+", line)[0] if line else ""
    if token in _INTENTS:
        return token
    for intent in ("tool", "code", "plan", "conversation"):
        if re.search(rf"\b{re.escape(intent)}\b", router_text.lower()):
            return intent
    return "conversation"


def build_specialist_prompt(intent: str, user_message: str, rag_context: str) -> str:
    system = PROMPTS.get(intent) or PROMPTS.get("conversation", "")
    parts = []
    if system:
        parts.append(system)
    if rag_context:
        parts.append("---\nContext:\n" + rag_context)
    parts.append("---\nUser message:\n" + user_message)
    return "\n\n".join(parts)


def trace_row_for_api(
    agent_kind: str,
    model_name: str,
    output_text: str,
    thinking_text: str | None,
    raw: dict,
) -> dict:
    return {
        "agent_kind": agent_kind,
        "model_name": model_name,
        "output_text": output_text or "",
        "thinking_text": thinking_text,
        "raw_response": raw,
    }


def _normalize_triple_single_fences(text: str) -> str:
    out: list[str] = []
    for line in (text or "").splitlines():
        t = line.strip()
        m = re.match(r"^'''\s*(\w+)\s*$", t)
        if m:
            out.append("```" + m.group(1))
        elif re.match(r"^'''\s*$", t):
            out.append("```")
        else:
            out.append(line)
    return "\n".join(out)


_FENCE_PYTHON = re.compile(
    r"```\s*(?:python|py3?)\s*\n(.*?)```",
    re.IGNORECASE | re.DOTALL,
)


def extract_python_fence_blocks(markdown_text: str) -> list[str]:
    """Extract ```python / ```py fenced bodies from raw markdown (not HTML)."""
    text = _normalize_triple_single_fences(markdown_text or "")
    return [m.group(1).strip("\n") for m in _FENCE_PYTHON.finditer(text)]


def summarize_code_blocks_for_api(blocks: list[str]) -> list[dict]:
    out = []
    for i, code in enumerate(blocks):
        prev = (code[:200] + "…") if len(code) > 200 else code
        out.append({"index": i, "preview": prev, "line_count": code.count("\n") + (1 if code else 0)})
    return out


_EXEC_MAX_CODE_CHARS = 100_000


def _executable_matches_venv(venv_root: str, pyexe: str) -> bool:
    vr = os.path.normcase(os.path.abspath(venv_root))
    pe = os.path.normcase(os.path.abspath(pyexe))
    if pe.startswith(vr + os.sep):
        return True
    for tail in (
        os.path.join("Scripts", "python.exe"),
        os.path.join("Scripts", "pythonw.exe"),
        os.path.join("bin", "python"),
        os.path.join("bin", "python3"),
    ):
        if pe == os.path.normcase(os.path.join(vr, tail)):
            return True
    return False


def _subprocess_exec_env() -> dict[str, str]:
    """
    Child env for running user Python: avoid mismatched VIRTUAL_ENV / PYTHONHOME
    (common cause of 'Failed to import the site module' on Windows).
    """
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if v is None:
            continue
        if k.upper() == "PYTHONHOME":
            continue
        env[k] = str(v)
    env.pop("__PYVENV_LAUNCHER__", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    pyexe = os.path.abspath(sys.executable)
    exe_dir = os.path.dirname(pyexe)
    if exe_dir:
        old_path = env.get("PATH", "")
        env["PATH"] = exe_dir + os.pathsep + old_path if old_path else exe_dir

    ve = env.get("VIRTUAL_ENV")
    if ve and not _executable_matches_venv(ve, pyexe):
        env.pop("VIRTUAL_ENV", None)

    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    if in_venv:
        env["VIRTUAL_ENV"] = sys.prefix

    return env


def _run_python_code(code: str, timeout: float) -> dict:
    """Run code in subprocess; returns dict with exit_code, stdout, stderr, error (optional)."""
    if not isinstance(code, str) or not code.strip():
        return {"exit_code": -1, "stdout": "", "stderr": "empty code", "error": "empty"}
    if "\x00" in code or len(code) > _EXEC_MAX_CODE_CHARS:
        return {"exit_code": -1, "stdout": "", "stderr": "invalid code", "error": "size_or_null"}

    sandbox = _BACKEND_DIR / "exec_sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    script_path = sandbox / f"run_{uuid.uuid4().hex}.py"
    try:
        script_path.write_text(code, encoding="utf-8", newline="\n")
        run_kw: dict = dict(
            cwd=str(sandbox),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_subprocess_exec_env(),
        )
        if sys.platform == "win32":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            run_kw["startupinfo"] = si
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            **run_kw,
        )
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
        }
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else (e.stdout.decode() if isinstance(e.stdout, bytes) else "") or ""
        err = e.stderr if isinstance(e.stderr, str) else (e.stderr.decode() if isinstance(e.stderr, bytes) else "") or ""
        return {
            "exit_code": -1,
            "stdout": out,
            "stderr": err + f"\n[timeout after {timeout}s]",
            "error": "timeout",
        }
    except Exception as e:
        return {"exit_code": -1, "stdout": "", "stderr": str(e), "error": str(e)}
    finally:
        try:
            if script_path.is_file():
                script_path.unlink()
        except OSError:
            pass


# ====================== RAG (Ollama ingest only) ======================
def retrieve_relevant_docs(query: str, limit: int = 3) -> str:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT content_summary
        FROM rag_documents
        ORDER BY ingested_at DESC
        LIMIT %s
        """,
        (limit,),
    )
    rows = cursor.fetchall()
    cursor.close()
    conn.close()
    if rows:
        return "Relevant project context:\n" + "\n---\n".join([r[0] for r in rows])
    return ""


def generate_summary_with_llm(content: str, model_choice: str) -> str:
    prompt = f"Summarize this file/project in 2-4 sentences:\n\n{content[:8000]}"
    base, model = split_ollama_model_choice(model_choice)
    if not model:
        model = str(CONFIG["rag"].get("default_ingest_model") or "llama3.2:3b")
    try:
        out = ollama_generate(
            base,
            model,
            prompt,
            timeout=float(app_timeouts().get("ollama_ingest_summary_timeout_seconds", 120.0)),
            num_predict=300,
            temperature=0.5,
        )
        return out["response"] or "(empty summary)"
    except Exception as e:
        return f"Summary error: {e}"


def ingest_directory(
    dir_path: str,
    model_name: str | None = None,
    *,
    rag_source_type: str = "directory",
    rag_source_path: str | None = None,
):
    mname = model_name or CONFIG["rag"]["default_ingest_model"]
    src_root = rag_source_path or dir_path
    for root, _, files in os.walk(dir_path):
        for file in files:
            if file.endswith((".py", ".js", ".ts", ".md", ".txt", ".html", ".css", ".sql")):
                full_path = os.path.join(root, file)
                try:
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()[:12000]
                    summary = generate_summary_with_llm(content, mname)
                    rel = os.path.relpath(full_path, dir_path)
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    cursor.execute(
                        """
                        INSERT INTO rag_documents (source_type, source_path, file_path, content_summary, full_content, metadata)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (
                            rag_source_type,
                            src_root,
                            rel.replace("\\", "/"),
                            summary,
                            content[:5000],
                            json.dumps({"size": len(content), "abs_path": full_path}),
                        ),
                    )
                    conn.commit()
                    cursor.close()
                    conn.close()
                except Exception:
                    pass


def ingest_git_repo(repo_url: str, repo_name: str, model_name: str | None = None):
    git_temp = Path(CONFIG["rag"]["git_temp_dir"])
    git_temp.mkdir(parents=True, exist_ok=True)
    clone_path = git_temp / repo_name
    try:
        if clone_path.exists():
            Repo(clone_path).remotes.origin.pull()
        else:
            Repo.clone_from(repo_url, clone_path)
        ingest_directory(str(clone_path), model_name)
    except InvalidGitRepositoryError:
        ingest_directory(repo_url, model_name)


def ingest_gitea_repo_archive(
    full_name: str, ref: str, model_name: str | None = None
) -> dict:
    base = (CONFIG.get("gitea") or {}).get("base_url") or ""
    tok = (CONFIG.get("gitea") or {}).get("token") or ""
    if not base or not tok:
        raise ValueError("Configure Gitea URL and token in Settings")
    tgz = download_repo_tarball_bytes(base, tok, full_name, ref)
    root = Path(CONFIG["rag"]["git_temp_dir"])
    root.mkdir(parents=True, exist_ok=True)
    extract_id = uuid.uuid4().hex[:12]
    dest = root / f"gitea_{full_name.replace('/', '_')}_{extract_id}"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    extract_tar_gz_to_dir(tgz, dest)
    children = [p for p in dest.iterdir()]
    walk_root = dest
    if len(children) == 1 and children[0].is_dir():
        walk_root = children[0]
    label = f"gitea:{full_name}@{ref}"
    
    folder_content = {}
    for root_dir, _, files in os.walk(walk_root):
        for file in files:
            if file.endswith((".py", ".js", ".ts", ".md", ".txt", ".html", ".css", ".sql")):
                full_path = os.path.join(root_dir, file)
                try:
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                    rel_path = os.path.relpath(full_path, walk_root).replace("\\", "/")
                    folder_content[rel_path] = content
                except Exception:
                    pass
    
    dispatcher = get_global_dispatcher()
    vec_endpoints = dispatcher.get_pool_endpoints("vectorization")
    sum_endpoints = dispatcher.get_pool_endpoints("summarization")
    
    if not vec_endpoints:
        vec_endpoints = [ollama_base()]
    if not sum_endpoints:
        sum_endpoints = [ollama_base()]
    
    vectorization_endpoint = vec_endpoints[0] if vec_endpoints else ollama_base()
    summarization_endpoint = sum_endpoints[0] if sum_endpoints else ollama_base()
    
    mname = model_name or CONFIG["rag"]["default_ingest_model"]
    
    conn = get_db_connection()
    try:
        ingest_folder_generic(
            folder_content,
            "gitea_repo",
            label,
            vectorization_endpoint,
            summarization_endpoint,
            mname,
            conn,
        )
        conn.close()
    except Exception as e:
        conn.close()
        raise
    
    return {"repo": full_name, "ref": ref, "extracted_to": str(walk_root)}


def ingest_gitea_single_file(
    full_name: str, filepath: str, ref: str, model_name: str | None = None
) -> dict:
    base = (CONFIG.get("gitea") or {}).get("base_url") or ""
    tok = (CONFIG.get("gitea") or {}).get("token") or ""
    if not base or not tok:
        raise ValueError("Configure Gitea URL and token in Settings")
    _, raw = fetch_file_raw(base, tok, full_name, filepath, ref)
    text = raw.decode("utf-8", errors="ignore")
    label = f"gitea:{full_name}@{ref}"
    
    dispatcher = get_global_dispatcher()
    vec_endpoints = dispatcher.get_pool_endpoints("vectorization")
    sum_endpoints = dispatcher.get_pool_endpoints("summarization")
    
    if not vec_endpoints:
        vec_endpoints = [ollama_base()]
    if not sum_endpoints:
        sum_endpoints = [ollama_base()]
    
    vectorization_endpoint = vec_endpoints[0] if vec_endpoints else ollama_base()
    summarization_endpoint = sum_endpoints[0] if sum_endpoints else ollama_base()
    
    mname = model_name or CONFIG["rag"]["default_ingest_model"]
    
    conn = get_db_connection()
    try:
        metadata = {"size": len(text)}
        ingest_document_generic(
            text,
            "gitea_file",
            label,
            filepath.replace("\\", "/"),
            metadata,
            vectorization_endpoint,
            summarization_endpoint,
            mname,
            conn,
        )
        conn.close()
    except Exception as e:
        conn.close()
        raise
    
    return {"repo": full_name, "ref": ref, "path": filepath}


# ====================== ROUTES ======================
@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json() or {}
    user_message = (data.get("message") or "").strip()
    if not user_message:
        return jsonify({"error": "Empty message"}), 400

    conversation_id = data.get("conversation_id") or hashlib.md5(
        str(datetime.now()).encode()
    ).hexdigest()

    fields = {
        "router": "router_model",
        "tool": "tool_model",
        "code": "code_model",
        "plan": "plan_model",
        "conversation": "conversation_model",
    }
    models: dict[str, str] = {}
    for key, json_key in fields.items():
        v = (data.get(json_key) or "").strip()
        if not v:
            return jsonify({"error": f"Missing or empty {json_key}"}), 400
        models[key] = v

    router_prompt = (PROMPTS.get("router") or "Reply with one word: tool, code, plan, or conversation.") + "\n\n" + user_message

    conn = None
    cursor = None
    trace_out: list[dict] = []
    intent = "conversation"
    final_response = ""

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO chat_turns (conversation_id, user_message, final_intent, final_response)
            VALUES (%s, %s, NULL, NULL)
            RETURNING id
            """,
            (conversation_id, user_message),
        )
        turn_id = cursor.fetchone()[0]

        try:
            rb, rmodel = split_ollama_model_choice(models["router"])
            router_result = ollama_generate(
                rb,
                rmodel,
                router_prompt,
                timeout=float(app_timeouts().get("ollama_router_timeout_seconds", 30.0)),
                num_predict=48,
                temperature=0.0,
            )
            router_raw = router_result["raw"]
            router_text = router_result["response"] or ""
            router_thinking = router_result["thinking"]
        except Exception as e:
            router_raw = {"error": str(e)}
            router_text = f"router_error: {e}"
            router_thinking = None

        intent = parse_router_intent(router_text)
        cursor.execute(
            """
            INSERT INTO agent_trace (turn_id, seq, agent_kind, model_name, output_text, thinking_text, raw_response)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                turn_id,
                1,
                "router",
                models["router"],
                router_text,
                router_thinking,
                Json(router_raw),
            ),
        )
        trace_out.append(
            trace_row_for_api(
                "router",
                models["router"],
                router_text,
                router_thinking,
                router_raw,
            )
        )

        rag_context = retrieve_relevant_docs(user_message)
        specialist_prompt = build_specialist_prompt(intent, user_message, rag_context)
        specialist_model = models[intent]

        try:
            sb, smodel = split_ollama_model_choice(specialist_model)
            spec_result = ollama_generate(
                sb,
                smodel,
                specialist_prompt,
                timeout=float(app_timeouts().get("ollama_specialist_timeout_seconds", 360.0)),
                num_predict=2048,
                temperature=0.7,
            )
            spec_raw = spec_result["raw"]
            final_response = spec_result["response"] or ""
            spec_thinking = spec_result["thinking"]
        except Exception as e:
            spec_raw = {"error": str(e)}
            final_response = f"Error: {e}"
            spec_thinking = None

        cursor.execute(
            """
            INSERT INTO agent_trace (turn_id, seq, agent_kind, model_name, output_text, thinking_text, raw_response)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                turn_id,
                2,
                intent,
                specialist_model,
                final_response,
                spec_thinking,
                Json(spec_raw),
            ),
        )
        trace_out.append(
            trace_row_for_api(
                intent,
                specialist_model,
                final_response,
                spec_thinking,
                spec_raw,
            )
        )

        cursor.execute(
            """
            UPDATE chat_turns SET final_intent = %s, final_response = %s WHERE id = %s
            """,
            (intent, final_response, turn_id),
        )
        conn.commit()
        py_blocks = extract_python_fence_blocks(final_response)
        code_blocks_meta = summarize_code_blocks_for_api(py_blocks)
        return jsonify(
            {
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "final_intent": intent,
                "final_response": final_response,
                "trace": trace_out,
                "code_blocks": code_blocks_meta,
            }
        )
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        app.logger.exception("POST /chat failed")
        return jsonify({"error": str(e) or type(e).__name__}), 500
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.route("/models", methods=["GET"])
def get_models():
    try:
        reload_config()
        servers = ollama_servers_list()
        combined: list[dict] = []
        errors: list[str] = []
        for base in servers:
            try:
                all_names, names = ollama_tagged_model_sublists(base)
                host_label = _ollama_host_port_label(base)
                for n in names:
                    combined.append(
                        {
                            "id": f"{base}\t{n}",
                            "label": f"{host_label}@{n}",
                            "base_url": base,
                            "name": n,
                        }
                    )
                if not names and all_names:
                    errors.append(
                        f"{host_label}: only embedding-style models found "
                        "(hidden from list); pull a chat model on this host."
                    )
            except Exception as e:
                errors.append(f"{_ollama_host_port_label(base)}: {e}")
        payload: dict = {
            "models": combined,
            "servers": servers,
            "base_url": servers[0] if servers else "",
        }
        if errors:
            payload["errors"] = errors
        if not combined and servers:
            payload["warning"] = (
                "No chat-suitable models were returned from any server "
                "(embedding-only names are filtered, or every host failed). "
                "Check URLs and that Ollama is running."
            )
        return jsonify(payload)
    except Exception as e:
        return jsonify({"error": str(e), "models": [], "base_url": ollama_base()}), 502


@app.route("/chat/python-block", methods=["GET"])
def get_chat_python_block():
    """Return one ```python fenced body from a stored assistant turn (for confirm UI)."""
    turn_id = request.args.get("turn_id", type=int)
    idx = request.args.get("index", type=int)
    conv = (request.args.get("conversation_id") or "").strip()
    if turn_id is None or idx is None:
        return jsonify({"error": "turn_id and index query params required"}), 400
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT conversation_id, final_response FROM chat_turns WHERE id = %s",
        (turn_id,),
    )
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    if not row:
        return jsonify({"error": "turn not found"}), 404
    if conv and row[0] != conv:
        return jsonify({"error": "conversation_id does not match this turn"}), 403
    blocks = extract_python_fence_blocks(row[1] or "")
    if idx < 0 or idx >= len(blocks):
        return jsonify({"error": "block index out of range", "block_count": len(blocks)}), 400
    return jsonify({"code": blocks[idx], "index": idx, "turn_id": turn_id})


@app.route("/chat/run-block", methods=["POST"])
def chat_run_python_block():
    """
    After user confirms: run one fenced Python block from a chat turn, then call Ollama
    with stdout/stderr so the model can produce a follow-up reply.
    """
    data = request.get_json() or {}
    turn_id = data.get("turn_id")
    idx = data.get("block_index")
    conv = (data.get("conversation_id") or "").strip()
    model = (data.get("conversation_model") or "").strip()
    if turn_id is None or idx is None:
        return jsonify({"error": "turn_id and block_index required"}), 400
    if not model:
        return jsonify({"error": "conversation_model required"}), 400
    try:
        turn_id = int(turn_id)
        idx = int(idx)
    except (TypeError, ValueError):
        return jsonify({"error": "turn_id and block_index must be integers"}), 400

    tc = app_timeouts()
    try:
        timeout = float(data.get("timeout_seconds") or tc.get("python_run_block_default_seconds", 60.0))
    except (TypeError, ValueError):
        timeout = float(tc.get("python_run_block_default_seconds", 60.0))
    cap = float(tc.get("python_exec_max_seconds", 120.0))
    timeout = max(5.0, min(timeout, cap))

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT conversation_id, user_message, final_response FROM chat_turns WHERE id = %s",
        (turn_id,),
    )
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        return jsonify({"error": "turn not found"}), 404
    db_conv, user_message, final_response = row[0], row[1] or "", row[2] or ""
    if conv and db_conv != conv:
        cursor.close()
        conn.close()
        return jsonify({"error": "conversation_id does not match this turn"}), 403

    blocks = extract_python_fence_blocks(final_response)
    if idx < 0 or idx >= len(blocks):
        cursor.close()
        conn.close()
        return jsonify({"error": "block index out of range", "block_count": len(blocks)}), 400
    code = blocks[idx]

    exec_result = _run_python_code(code, timeout)
    ec = exec_result.get("exit_code", -1)
    stdout = exec_result.get("stdout") or ""
    stderr = exec_result.get("stderr") or ""

    excerpt = (final_response or "")[:12000]
    follow_intro = PROMPTS.get("execution_followup") or (
        "Summarize the Python execution results for the user in clear markdown."
    )
    follow_prompt = (
        f"{follow_intro}\n\n"
        f"Original user message:\n{user_message}\n\n"
        f"--- Prior assistant reply (markdown excerpt) ---\n{excerpt}\n\n"
        f"--- Executed block index {idx} ---\n"
        f"exit_code: {ec}\n\nstdout:\n{stdout}\n\nstderr:\n{stderr}\n"
    )

    fb, fmodel = split_ollama_model_choice(model)
    try:
        fu = ollama_generate(
            fb,
            fmodel,
            follow_prompt,
            timeout=float(app_timeouts().get("ollama_followup_timeout_seconds", 180.0)),
            num_predict=2048,
            temperature=0.45,
        )
        follow_raw = fu["raw"]
        follow_text = fu["response"] or ""
        follow_thinking = fu["thinking"]
    except Exception as e:
        follow_raw = {"error": str(e)}
        follow_text = f"(follow-up model error: {e})"
        follow_thinking = None

    cursor.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM agent_trace WHERE turn_id = %s",
        (turn_id,),
    )
    next_seq = cursor.fetchone()[0] + 1

    exec_summary = f"exit_code={ec}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
    if len(exec_summary) > 48000:
        exec_summary = exec_summary[:48000] + "\n…(truncated)"

    cursor.execute(
        """
        INSERT INTO agent_trace (turn_id, seq, agent_kind, model_name, output_text, thinking_text, raw_response)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            turn_id,
            next_seq,
            "python_exec",
            "python",
            exec_summary,
            None,
            Json(
                {
                    "exit_code": ec,
                    "stdout": stdout,
                    "stderr": stderr,
                    "block_index": idx,
                    "error": exec_result.get("error"),
                }
            ),
        ),
    )
    cursor.execute(
        """
        INSERT INTO agent_trace (turn_id, seq, agent_kind, model_name, output_text, thinking_text, raw_response)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            turn_id,
            next_seq + 1,
            "execution_followup",
            model,
            follow_text,
            follow_thinking,
            Json(follow_raw),
        ),
    )
    conn.commit()
    cursor.close()
    conn.close()

    trace_append = [
        trace_row_for_api(
            "python_exec",
            "python",
            exec_summary,
            None,
            {
                "exit_code": ec,
                "stdout": stdout,
                "stderr": stderr,
                "block_index": idx,
            },
        ),
        trace_row_for_api(
            "execution_followup",
            model,
            follow_text,
            follow_thinking,
            follow_raw,
        ),
    ]

    return jsonify(
        {
            "execution": {
                "exit_code": ec,
                "stdout": stdout,
                "stderr": stderr,
                "block_index": idx,
                "error": exec_result.get("error"),
            },
            "followup_reply": follow_text,
            "trace_append": trace_append,
        }
    )


@app.route("/execute", methods=["POST"])
def execute_python():
    """
    Run user-approved Python in a subprocess (same interpreter as this server).
    Intended for local dev only; code runs with server process privileges.
    """
    data = request.get_json() or {}
    code = data.get("code")
    if not isinstance(code, str) or not code.strip():
        return jsonify({"error": "code must be a non-empty string"}), 400
    if "\x00" in code:
        return jsonify({"error": "code contains null bytes"}), 400
    if len(code) > _EXEC_MAX_CODE_CHARS:
        return jsonify({"error": f"code exceeds {_EXEC_MAX_CODE_CHARS} characters"}), 400

    tc = app_timeouts()
    try:
        timeout = float(data.get("timeout_seconds") or tc.get("python_modal_default_seconds", 60.0))
    except (TypeError, ValueError):
        timeout = float(tc.get("python_modal_default_seconds", 60.0))
    cap = float(tc.get("python_exec_max_seconds", 120.0))
    timeout = max(5.0, min(timeout, cap))

    result = _run_python_code(code, timeout)
    return jsonify(result)


@app.route("/settings", methods=["GET", "POST"])
def settings_api():
    if request.method == "GET":
        reload_config()
        gt = CONFIG.get("gitea") or {}
        tok = gt.get("token") or ""
        db = CONFIG.get("db") or {}
        db_pw = str(db.get("password") or "")
        rt0 = _load_runtime_settings_flat()
        ssh_raw = rt0.get("git_ssh_private_key")
        ssh_ok = isinstance(ssh_raw, str) and bool(ssh_raw.strip())
        try:
            db_port_out = int(db.get("port", 5432))
        except (TypeError, ValueError):
            db_port_out = 5432
        return jsonify(
            {
                "ollama_servers": ollama_servers_list(),
                "ollama_base_url": ollama_base(),
                "gitea_base_url": gt.get("base_url") or "",
                "gitea_token_configured": bool(tok),
                "gitea_token_masked": _mask_token(tok),
                "timeouts": app_timeouts(),
                "db_host": db.get("host") or "",
                "db_database": db.get("database") or "",
                "db_user": db.get("user") or "",
                "db_port": db_port_out,
                "db_password_configured": bool(db_pw),
                "db_password_masked": _mask_token(db_pw) if db_pw else "",
                "git_ssh_key_configured": ssh_ok,
            }
        )
    data = request.get_json() or {}
    updates: dict = {}
    if "ollama_servers" in data:
        raw = data.get("ollama_servers")
        if not isinstance(raw, list):
            return jsonify({"error": "ollama_servers must be a list of URL strings"}), 400
        servers = [str(x).strip().rstrip("/") for x in raw if str(x).strip()]
        if not servers:
            return jsonify({"error": "At least one Ollama server URL is required"}), 400
        updates["ollama_servers"] = servers
        updates["ollama_base_url"] = None
    elif "ollama_base_url" in data:
        s = (data.get("ollama_base_url") or "").strip().rstrip("/")
        if not s:
            return jsonify({"error": "At least one Ollama server URL is required"}), 400
        updates["ollama_servers"] = [s]
        updates["ollama_base_url"] = None
    if "gitea_base_url" in data:
        updates["gitea_base_url"] = (data.get("gitea_base_url") or "").strip()
    if "gitea_token" in data:
        updates["gitea_token"] = data.get("gitea_token") if isinstance(data.get("gitea_token"), str) else ""
    for _dbf in ("db_host", "db_database", "db_user"):
        if _dbf in data:
            _dv = data.get(_dbf)
            if isinstance(_dv, str) and _dv.strip():
                updates[_dbf] = _dv.strip()
            else:
                updates[_dbf] = None
    if "db_port" in data:
        _pv = data.get("db_port")
        if _pv is None or (isinstance(_pv, str) and not str(_pv).strip()):
            updates["db_port"] = None
        else:
            try:
                updates["db_port"] = int(_pv)
            except (TypeError, ValueError):
                return jsonify({"error": "db_port must be an integer"}), 400
    if "db_password" in data:
        _pw = data.get("db_password")
        if isinstance(_pw, str) and _pw.strip():
            updates["db_password"] = _pw.strip()
        else:
            updates["db_password"] = None
    if "git_ssh_private_key" in data:
        _gk = data.get("git_ssh_private_key")
        if isinstance(_gk, str) and _gk.strip():
            updates["git_ssh_private_key"] = _gk.strip()
        else:
            updates["git_ssh_private_key"] = None
    if "timeouts" in data:
        raw_t = data.get("timeouts")
        if not isinstance(raw_t, dict):
            return jsonify({"error": "timeouts must be an object"}), 400
        merged = dict(_merged_timeouts(_load_runtime_settings_flat()))
        for k in DEFAULT_TIMEOUTS:
            if k not in raw_t:
                continue
            try:
                merged[k] = max(1.0, min(float(raw_t[k]), 86400.0))
            except (TypeError, ValueError):
                return jsonify({"error": f"Invalid numeric value for timeouts.{k}"}), 400
        updates["timeouts"] = merged
    if not updates:
        return jsonify({"error": "no fields to save"}), 400
    _save_runtime_settings_flat(updates)
    reload_config()
    return jsonify({"status": "ok"})


@app.route("/gitea/repos", methods=["GET"])
def gitea_repos_list():
    b = (CONFIG.get("gitea") or {}).get("base_url") or ""
    t = (CONFIG.get("gitea") or {}).get("token") or ""
    if not b or not t:
        return jsonify({"error": "Gitea URL and token not configured", "repos": []}), 400
    try:
        return jsonify({"repos": list_user_repos(b, t)})
    except Exception as e:
        return jsonify({"error": str(e), "repos": []}), 502


@app.route("/gitea/tree", methods=["GET"])
def gitea_tree():
    repo = (request.args.get("repo") or "").strip()
    ref = (request.args.get("ref") or "main").strip()
    if not repo:
        return jsonify({"error": "repo query param required (owner/name)"}), 400
    b = (CONFIG.get("gitea") or {}).get("base_url") or ""
    t = (CONFIG.get("gitea") or {}).get("token") or ""
    if not b or not t:
        return jsonify({"error": "Gitea not configured", "files": []}), 400
    try:
        return jsonify({"files": list_repo_text_files(b, t, repo, ref)})
    except Exception as e:
        return jsonify({"error": str(e), "files": []}), 502


@app.route("/gitea/ingest", methods=["POST"])
def gitea_ingest():
    data = request.get_json() or {}
    repo = (data.get("repo") or "").strip()
    ref = (data.get("ref") or "main").strip()
    path = (data.get("path") or "").strip()
    mode = (data.get("mode") or "repo").strip().lower()
    model_name = (data.get("model_name") or "").strip() or None
    if not repo:
        return jsonify({"error": "repo (full_name owner/name) required"}), 400
    try:
        if mode == "file":
            if not path:
                return jsonify({"error": "path required for file ingest"}), 400
            out = ingest_gitea_single_file(repo, path, ref, model_name)
            return jsonify({"status": "ok", **out})
        out = ingest_gitea_repo_archive(repo, ref, model_name)
        return jsonify({"status": "ok", **out})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/ingest", methods=["POST"])
def ingest():
    data = request.get_json() or {}
    source_type = data.get("type")
    path = data.get("path")
    name = data.get("name", "project")
    model_name = (data.get("model_name") or "").strip() or None

    if not path:
        return jsonify({"error": "path is required"}), 400
    try:
        if source_type == "git":
            ingest_git_repo(path, name, model_name)
        else:
            ingest_directory(path, model_name)
        return jsonify({"status": "success", "message": f"Ingested {source_type}: {path}"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/endpoint-pools", methods=["GET", "POST"])
def endpoint_pools():
    dispatcher = get_global_dispatcher()
    
    if request.method == "GET":
        return jsonify({
            "vectorization": dispatcher.get_pool_endpoints("vectorization"),
            "summarization": dispatcher.get_pool_endpoints("summarization"),
        })
    
    data = request.get_json() or {}
    pool_type = data.get("pool_type")
    endpoints = data.get("endpoints")
    
    if not pool_type or pool_type not in ["vectorization", "summarization"]:
        return jsonify({"error": "pool_type must be 'vectorization' or 'summarization'"}), 400
    
    if not isinstance(endpoints, list):
        return jsonify({"error": "endpoints must be a list of URLs"}), 400
    
    clean_endpoints = [str(e).strip().rstrip("/") for e in endpoints if str(e).strip()]
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute(
            "DELETE FROM endpoint_pools WHERE pool_type = %s",
            (pool_type,)
        )
        
        for endpoint_url in clean_endpoints:
            cursor.execute(
                """
                INSERT INTO endpoint_pools (endpoint_url, pool_type)
                VALUES (%s, %s)
                """,
                (endpoint_url, pool_type)
            )
        
        conn.commit()
        cursor.close()
        conn.close()
        
        dispatcher.set_pool_endpoints(pool_type, clean_endpoints)
        
        return jsonify({
            "status": "ok",
            "pool_type": pool_type,
            "endpoints": clean_endpoints,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/endpoint-pools/load", methods=["POST"])
def load_endpoint_pools():
    dispatcher = get_global_dispatcher()
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute(
            "SELECT endpoint_url, pool_type FROM endpoint_pools ORDER BY id"
        )
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        
        vec_endpoints = []
        sum_endpoints = []
        
        for endpoint_url, pool_type in rows:
            if pool_type == "vectorization":
                vec_endpoints.append(endpoint_url)
            elif pool_type == "summarization":
                sum_endpoints.append(endpoint_url)
        
        if vec_endpoints:
            dispatcher.set_pool_endpoints("vectorization", vec_endpoints)
        if sum_endpoints:
            dispatcher.set_pool_endpoints("summarization", sum_endpoints)
        
        return jsonify({
            "status": "ok",
            "vectorization": vec_endpoints,
            "summarization": sum_endpoints,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/")
def serve_frontend():
    base_dir = Path(__file__).parent.parent.absolute()
    frontend_path = base_dir / "frontend" / "index.html"
    if frontend_path.is_file():
        resp = make_response(
            send_file(frontend_path, mimetype="text/html; charset=utf-8")
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        return resp
    return (
        f"<h1>Frontend Error</h1><p>Missing: {frontend_path}</p>",
        500,
    )


if __name__ == "__main__":
    init_db()
    import uvicorn

    print("Open http://127.0.0.1:5000/  (config.yaml next to app.py in backend/)")
    uvicorn.run("asgi:application", host="0.0.0.0", port=5000, reload=True)

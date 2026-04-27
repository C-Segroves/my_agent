from __future__ import annotations

import base64
import io
import tarfile
from pathlib import Path
from urllib.parse import quote

import requests

_TEXT_EXT = (
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".md",
    ".txt",
    ".html",
    ".css",
    ".sql",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".sh",
    ".ps1",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
)


def _headers(token: str) -> dict[str, str]:
    h = {"Accept": "application/json"}
    if token:
        h["Authorization"] = f"token {token}"
    return h


def _repo_parts(full_name: str) -> tuple[str, str]:
    full_name = (full_name or "").strip().strip("/")
    if "/" not in full_name:
        raise ValueError("repo must be owner/name (full_name)")
    owner, repo = full_name.split("/", 1)
    if not owner or not repo:
        raise ValueError("invalid full_name")
    return owner, repo


def list_user_repos(base_url: str, token: str) -> list[dict]:
    base = base_url.rstrip("/")
    if not base:
        raise ValueError("Gitea base URL is empty")
    out: list[dict] = []
    page = 1
    while page <= 40:
        r = requests.get(
            f"{base}/api/v1/user/repos",
            headers=_headers(token),
            params={"page": page, "limit": 50},
            timeout=45,
        )
        r.raise_for_status()
        batch = r.json()
        if not isinstance(batch, list) or not batch:
            break
        for it in batch:
            owner = (it.get("owner") or {}).get("login") or ""
            name = it.get("name") or ""
            fn = it.get("full_name") or (f"{owner}/{name}" if owner and name else "")
            if not fn:
                continue
            out.append(
                {
                    "full_name": fn,
                    "name": name,
                    "default_branch": it.get("default_branch") or "main",
                    "private": bool(it.get("private")),
                }
            )
        if len(batch) < 50:
            break
        page += 1
    return out


def resolve_ref_to_sha(base_url: str, token: str, owner: str, repo: str, ref: str) -> str | None:
    base = base_url.rstrip("/")
    ref_q = quote(ref, safe="")
    for url in (
        f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/branches/{ref_q}",
        f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/refs/heads/{ref_q}",
    ):
        r = requests.get(url, headers=_headers(token), timeout=30)
        if not r.ok:
            continue
        data = r.json()
        if "commit" in data:
            sha = (data.get("commit") or {}).get("id")
            if sha:
                return sha
        sha = (data.get("object") or {}).get("sha")
        if sha:
            return sha
    return None


def list_repo_text_files(
    base_url: str, token: str, full_name: str, ref: str, max_files: int = 500
) -> list[str]:
    owner, repo = _repo_parts(full_name)
    base = base_url.rstrip("/")
    sha = resolve_ref_to_sha(base_url, token, owner, repo, ref)
    if not sha:
        raise ValueError(f"Could not resolve ref {ref!r} to a commit SHA")
    r = requests.get(
        f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/trees/{sha}",
        headers=_headers(token),
        params={"recursive": "true"},
        timeout=90,
    )
    r.raise_for_status()
    tree = r.json().get("tree") or []
    paths: list[str] = []
    for ent in tree:
        if ent.get("type") != "blob":
            continue
        path = ent.get("path") or ""
        if any(path.lower().endswith(ext) for ext in _TEXT_EXT):
            paths.append(path)
    paths.sort()
    return paths[:max_files]


def fetch_file_raw(base_url: str, token: str, full_name: str, filepath: str, ref: str) -> tuple[str, bytes]:
    owner, repo = _repo_parts(full_name)
    base = base_url.rstrip("/")
    enc = "/".join(quote(seg, safe="") for seg in filepath.strip("/").split("/"))
    url = f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{enc}"
    r = requests.get(url, headers=_headers(token), params={"ref": ref}, timeout=60)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        raise ValueError("path is a directory, not a file")
    if data.get("type") != "file":
        raise ValueError("not a file")
    enc_content = data.get("content") or ""
    encoding = (data.get("encoding") or "base64").lower()
    if encoding != "base64":
        raise ValueError(f"unsupported encoding {encoding}")
    raw = base64.b64decode(enc_content.replace("\n", ""))
    return data.get("name") or Path(filepath).name, raw


def download_repo_tarball_bytes(base_url: str, token: str, full_name: str, ref: str) -> bytes:
    owner, repo = _repo_parts(full_name)
    base = base_url.rstrip("/")
    ref_q = quote(ref, safe="")
    url = f"{base}/api/v1/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/archive/{ref_q}.tar.gz"
    r = requests.get(url, headers=_headers(token), timeout=180)
    r.raise_for_status()
    return r.content


def extract_tar_gz_to_dir(tgz_bytes: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    bio = io.BytesIO(tgz_bytes)
    with tarfile.open(fileobj=bio, mode="r:gz") as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)

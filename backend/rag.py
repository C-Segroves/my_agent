import os
from git import Repo
import requests
from database import get_model_config  # your helper

def ingest_directory(path: str, model_name: str = "default_ollama"):
    # Walk files, summarize with LLM, insert into rag_documents
    model_cfg = get_model_config(model_name)
    for root, _, files in os.walk(path):
        for file in files:
            if file.endswith(('.py', '.md', '.txt', '.js', '.html')):  # filter as needed
                full_path = os.path.join(root, file)
                try:
                    with open(full_path, 'r', encoding='utf-8') as f:
                        content = f.read()[:10000]  # truncate large files
                    summary = generate_summary_with_llm(content, model_cfg)  # reuse/adapt your generate_summary
                    # INSERT into rag_documents ...
                except:
                    pass

def ingest_git_repo(gitea_url: str, local_name: str, model_name: str = "default_ollama"):
    clone_path = os.path.join(CONFIG['rag']['git_temp_dir'], local_name)
    if os.path.exists(clone_path):
        Repo(clone_path).remotes.origin.pull()
    else:
        Repo.clone_from(gitea_url, clone_path)  # supports local http/ssh gitea urls
    ingest_directory(clone_path, model_name)
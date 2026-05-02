from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

import psycopg2
import requests
from psycopg2.extras import Json

from ollama_client import ollama_generate


def chunk_text(text: str, chunk_size: int = 250, overlap_size: int = 25) -> list[str]:
    words = text.split()
    if not words:
        return []
    
    chunks = []
    start = 0
    
    while start < len(words):
        end = start + chunk_size
        chunk_words = words[start:end]
        chunks.append(" ".join(chunk_words))
        
        if end >= len(words):
            break
        
        start = end - overlap_size
    
    return chunks


def embed_text(text: str, base_url: str) -> list[float]:
    url = base_url.rstrip("/") + "/api/embeddings"
    resp = requests.post(
        url,
        json={
            "model": "nomic-embed-text:latest",
            "prompt": text,
        },
        timeout=60.0,
    )
    if not resp.ok:
        raise RuntimeError(f"Embedding failed: HTTP {resp.status_code} - {resp.text[:500]}")
    
    data = resp.json()
    embedding = data.get("embedding")
    if not embedding or not isinstance(embedding, list):
        raise RuntimeError(f"Invalid embedding response: {data}")
    
    return embedding


def store_document_chunks(
    conn,
    rag_document_id: int,
    chunks: list[str],
    embeddings: list[list[float]],
) -> None:
    cursor = conn.cursor()
    
    cursor.execute(
        "DELETE FROM doc_chunks WHERE rag_document_id = %s",
        (rag_document_id,)
    )
    
    for i, (chunk_text, embedding) in enumerate(zip(chunks, embeddings)):
        cursor.execute(
            """
            INSERT INTO doc_chunks (rag_document_id, chunk_index, chunk_text, embedding)
            VALUES (%s, %s, %s, %s)
            """,
            (rag_document_id, i, chunk_text, embedding)
        )
    
    conn.commit()
    cursor.close()


def ingest_document_generic(
    content: str,
    source_type: str,
    source_path: str,
    file_path: str,
    metadata: dict,
    vectorization_endpoint: str,
    summarization_endpoint: str,
    summarization_model: str,
    conn,
) -> int:
    cursor = conn.cursor()
    
    cursor.execute(
        """
        SELECT id FROM rag_documents
        WHERE source_type = %s AND source_path = %s AND file_path = %s
        """,
        (source_type, source_path, file_path)
    )
    existing = cursor.fetchone()
    
    if existing:
        rag_document_id = existing[0]
        cursor.execute(
            """
            UPDATE rag_documents
            SET full_content = %s, metadata = %s, ingested_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (content[:5000], Json(metadata), rag_document_id)
        )
    else:
        cursor.execute(
            """
            INSERT INTO rag_documents (source_type, source_path, file_path, content_summary, full_content, metadata)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (source_type, source_path, file_path, "", content[:5000], Json(metadata))
        )
        rag_document_id = cursor.fetchone()[0]
    
    conn.commit()
    
    chunks = chunk_text(content)
    embeddings = []
    for chunk in chunks:
        try:
            emb = embed_text(chunk, vectorization_endpoint)
            embeddings.append(emb)
        except Exception as e:
            embeddings.append([0.0] * 768)
    
    store_document_chunks(conn, rag_document_id, chunks, embeddings)
    
    summary_text = summarize_document(content, summarization_endpoint, summarization_model)
    
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE rag_documents SET content_summary = %s WHERE id = %s
        """,
        (summary_text, rag_document_id)
    )
    
    cursor.execute(
        """
        INSERT INTO doc_summaries (rag_document_id, summary_text)
        VALUES (%s, %s)
        ON CONFLICT (rag_document_id) DO UPDATE SET summary_text = EXCLUDED.summary_text, created_at = CURRENT_TIMESTAMP
        RETURNING id
        """,
        (rag_document_id, summary_text)
    )
    summary_id = cursor.fetchone()[0]
    conn.commit()
    
    category_tag = categorize_document(summary_text, summarization_endpoint, summarization_model, conn)
    
    cursor.execute(
        """
        SELECT id FROM categories WHERE tag = %s
        """,
        (category_tag,)
    )
    cat_row = cursor.fetchone()
    if cat_row:
        category_id = cat_row[0]
    else:
        cursor.execute(
            """
            INSERT INTO categories (tag) VALUES (%s) RETURNING id
            """,
            (category_tag,)
        )
        category_id = cursor.fetchone()[0]
    
    cursor.execute(
        """
        INSERT INTO doc_summary_categories (summary_id, category_id)
        VALUES (%s, %s)
        ON CONFLICT DO NOTHING
        """,
        (summary_id, category_id)
    )
    conn.commit()
    cursor.close()
    
    return rag_document_id


def ingest_folder_generic(
    folder_content: dict[str, str],
    source_type: str,
    source_path: str,
    vectorization_endpoint: str,
    summarization_endpoint: str,
    summarization_model: str,
    conn,
) -> list[int]:
    doc_ids = []
    for file_path, content in folder_content.items():
        try:
            metadata = {"size": len(content)}
            doc_id = ingest_document_generic(
                content,
                source_type,
                source_path,
                file_path,
                metadata,
                vectorization_endpoint,
                summarization_endpoint,
                summarization_model,
                conn,
            )
            doc_ids.append(doc_id)
        except Exception as e:
            pass
    
    return doc_ids


def summarize_document(content: str, base_url: str, model: str) -> str:
    prompt = f"Summarize this document in 2-4 sentences:\n\n{content[:8000]}"
    try:
        result = ollama_generate(
            base_url,
            model,
            prompt,
            timeout=120.0,
            num_predict=300,
            temperature=0.5,
        )
        summary = result["response"] or ""
        if not isinstance(summary, str):
            return "Summary generation failed: invalid response type"
        return summary.strip() or "Empty summary"
    except Exception as e:
        return f"Summary error: {e}"


def categorize_document(summary: str, base_url: str, model: str, conn) -> str:
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT tag FROM categories ORDER BY tag")
    existing_tags = [row[0] for row in cursor.fetchall()]
    cursor.close()
    
    prompt_path = None
    try:
        from pathlib import Path
        backend_dir = Path(__file__).resolve().parent
        prompt_path = backend_dir / "prompts" / "categorize.md"
        if prompt_path.is_file():
            base_prompt = prompt_path.read_text(encoding="utf-8").strip()
        else:
            base_prompt = "Given a document summary, return a single-word category tag that best describes it."
    except Exception:
        base_prompt = "Given a document summary, return a single-word category tag that best describes it."
    
    if existing_tags:
        tags_list = ", ".join(existing_tags)
        prompt = f"{base_prompt}\n\nExisting categories you can reuse: {tags_list}\n\nDocument summary:\n{summary}\n\nReturn only a single-word category tag:"
    else:
        prompt = f"{base_prompt}\n\nDocument summary:\n{summary}\n\nReturn only a single-word category tag:"
    
    try:
        result = ollama_generate(
            base_url,
            model,
            prompt,
            timeout=60.0,
            num_predict=20,
            temperature=0.3,
        )
        category = result["response"] or ""
        category = category.strip().lower()
        
        category = re.sub(r'[^a-z0-9]', '', category)
        
        if not category or len(category) == 0:
            raise ValueError("Model returned empty category")
        
        words = category.split()
        if words:
            category = words[0]
        
        if not re.match(r'^[a-z0-9]+$', category):
            raise ValueError(f"Invalid category format: {category}")
        
        return category
    except Exception as e:
        raise ValueError(f"Categorization failed: {e}")

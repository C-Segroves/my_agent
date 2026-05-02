-- Migration: Endpoint pools, document chunking, embeddings, summaries, and categories
-- Date: 2026-05-02-19-49-12

-- Enable pgvector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- Document chunks table with vector embeddings
CREATE TABLE IF NOT EXISTS doc_chunks (
    id SERIAL PRIMARY KEY,
    rag_document_id INTEGER NOT NULL REFERENCES rag_documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding vector(768),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(rag_document_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_doc_chunks_rag_document ON doc_chunks(rag_document_id);
CREATE INDEX IF NOT EXISTS idx_doc_chunks_embedding ON doc_chunks USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- Document summaries table
CREATE TABLE IF NOT EXISTS doc_summaries (
    id SERIAL PRIMARY KEY,
    rag_document_id INTEGER NOT NULL UNIQUE REFERENCES rag_documents(id) ON DELETE CASCADE,
    summary_text TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_doc_summaries_rag_document ON doc_summaries(rag_document_id);

-- Categories table
CREATE TABLE IF NOT EXISTS categories (
    id SERIAL PRIMARY KEY,
    tag TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_categories_tag ON categories(tag);

-- Document summary categories join table
CREATE TABLE IF NOT EXISTS doc_summary_categories (
    id SERIAL PRIMARY KEY,
    summary_id INTEGER NOT NULL REFERENCES doc_summaries(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(summary_id, category_id)
);

CREATE INDEX IF NOT EXISTS idx_doc_summary_categories_summary ON doc_summary_categories(summary_id);
CREATE INDEX IF NOT EXISTS idx_doc_summary_categories_category ON doc_summary_categories(category_id);

-- Endpoint pools table
CREATE TABLE IF NOT EXISTS endpoint_pools (
    id SERIAL PRIMARY KEY,
    endpoint_url TEXT NOT NULL,
    pool_type TEXT NOT NULL CHECK (pool_type IN ('vectorization', 'summarization')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_endpoint_pools_type ON endpoint_pools(pool_type);

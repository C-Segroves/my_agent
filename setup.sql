-- Conversations table
CREATE TABLE IF NOT EXISTS conversations (
    id SERIAL PRIMARY KEY,
    conversation_id TEXT UNIQUE NOT NULL,
    user_message TEXT NOT NULL,
    ai_response TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Conversation summaries table
CREATE TABLE IF NOT EXISTS conversation_summaries (
    id SERIAL PRIMARY KEY,
    conversation_id TEXT UNIQUE NOT NULL,
    summary TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
);

-- Context tracking table
CREATE TABLE IF NOT EXISTS context_log (
    id SERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    message_type TEXT NOT NULL,
    content TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
);

-- Model configuration table
CREATE TABLE IF NOT EXISTS model_config (
    id SERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    endpoint_type TEXT NOT NULL,
    endpoint_url TEXT NOT NULL,
    model_name TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- RAG Documents table (this is the one causing the error)
CREATE TABLE IF NOT EXISTS rag_documents (
    id SERIAL PRIMARY KEY,
    source_type TEXT NOT NULL,          -- 'directory' or 'git_repo'
    source_path TEXT NOT NULL,
    file_path TEXT,
    content_summary TEXT NOT NULL,
    full_content TEXT,
    metadata JSONB,
    ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Indexes for better performance
CREATE INDEX IF NOT EXISTS idx_conversations_id ON conversations(conversation_id);
CREATE INDEX IF NOT EXISTS idx_context_log_conversation ON context_log(conversation_id);
CREATE INDEX IF NOT EXISTS idx_model_config_name ON model_config(name);
CREATE INDEX IF NOT EXISTS idx_rag_source ON rag_documents(source_path);

-- Multi-agent chat: one row per user message in a thread
CREATE TABLE IF NOT EXISTS chat_turns (
    id SERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    user_message TEXT NOT NULL,
    final_intent TEXT,
    final_response TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_chat_turns_conversation ON chat_turns(conversation_id);

-- Per-step model output (router + specialist), including raw Ollama JSON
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

CREATE INDEX IF NOT EXISTS idx_agent_trace_turn ON agent_trace(turn_id);










-- Delete old/incorrect entries
DELETE FROM model_config;

-- Insert the correct models you actually have
INSERT INTO model_config (name, endpoint_type, endpoint_url, model_name) VALUES
('default_router',        'ollama',   'http://192.168.1.211:11434', 'gemma2:2b'),
('conversation_default',  'ollama',   'http://192.168.1.211:11434', 'llama3.2:3b'),
('code_default',          'llamacpp', 'http://192.168.1.140:8080',  'Qwen3-Coder-30B-A3B-Instruct-Q4_1.gguf')
ON CONFLICT (name) DO UPDATE 
SET endpoint_type = EXCLUDED.endpoint_type,
    endpoint_url = EXCLUDED.endpoint_url,
    model_name = EXCLUDED.model_name;

-- Optional: Add a couple of extras in case you want choices
INSERT INTO model_config (name, endpoint_type, endpoint_url, model_name) VALUES
('ollama_llama32', 'ollama', 'http://192.168.1.211:11434', 'llama3.2:3b'),
('llamacpp_qwen',  'llamacpp', 'http://192.168.1.140:8080', 'Qwen3-Coder-30B-A3B-Instruct-Q4_1.gguf')
ON CONFLICT (name) DO NOTHING;





-- Clear old models to start fresh
DELETE FROM model_config;

-- Insert the models you actually have
INSERT INTO model_config (name, endpoint_type, endpoint_url, model_name) VALUES
('default_router',       'ollama',   'http://192.168.1.211:11434', 'gemma2:2b'),
('conversation_default', 'ollama',   'http://192.168.1.211:11434', 'llama3.2:3b'),
('code_default',         'llamacpp', 'http://192.168.1.140:8080',  'Qwen3-Coder-30B-A3B-Instruct-Q4_1.gguf'),
('ollama_llama32',       'ollama',   'http://192.168.1.211:11434', 'llama3.2:3b'),
('llamacpp_qwen',        'llamacpp', 'http://192.168.1.140:8080',  'Qwen3-Coder-30B-A3B-Instruct-Q4_1.gguf')
ON CONFLICT (name) DO UPDATE 
SET endpoint_type = EXCLUDED.endpoint_type,
    endpoint_url = EXCLUDED.endpoint_url,
    model_name = EXCLUDED.model_name;

-- Verify they were added
SELECT name, endpoint_type, model_name FROM model_config;
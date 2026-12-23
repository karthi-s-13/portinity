import os
import re
import json
import time
from typing import List, Dict, Any, Optional, Tuple
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from psycopg2.extras import RealDictCursor, Json
from openai import OpenAI
from jinja2 import Template
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

from config import settings

# Database, Gemini (Primary Embeddings), Groq (Primary LLM) & OpenRouter (Fallback) Settings
POSTGRES_URL = settings.DATABASE_URL
GEMINI_API_KEY = settings.GEMINI_API_KEY
GEMINI_BASE_URL = settings.GEMINI_BASE_URL
GEMINI_EMBEDDING_DIMENSIONS = settings.GEMINI_EMBEDDING_DIMENSIONS
OPENROUTER_API_KEY = settings.OPENROUTER_API_KEY
OPENROUTER_BASE_URL = settings.OPENROUTER_BASE_URL
GROQ_API_KEY = settings.GROQ_API_KEY
GROQ_BASE_URL = settings.GROQ_BASE_URL

EMBEDDING_PROVIDER = "gemini" if GEMINI_API_KEY else "openrouter"
EMBEDDING_MODEL = settings.GEMINI_EMBEDDING_MODEL if GEMINI_API_KEY else settings.OPENROUTER_EMBEDDING_MODEL
LLM_PROVIDER = "groq" if GROQ_API_KEY else "openrouter"
LLM_MODEL = settings.GROQ_LLM_MODEL if GROQ_API_KEY else settings.OPENROUTER_LLM_MODEL

# Problem 11 Fix: Connection Pool
db_pool = None

def init_db_pool():
    global db_pool
    if db_pool is None:
        try:
            db_pool = ThreadedConnectionPool(minconn=1, maxconn=10, dsn=POSTGRES_URL)
            print("✅ PostgreSQL Connection Pool Initialized.")
        except Exception as e:
            print(f"⚠️ Connection Pool error: {e}")

def get_db():
    global db_pool
    if db_pool is None:
        init_db_pool()
    return db_pool.getconn()

def release_db(conn):
    global db_pool
    if db_pool and conn:
        db_pool.putconn(conn)

# OpenRouter Client (fallback for embeddings & LLM when primary keys are unset)
openrouter_client = (
    OpenAI(
        base_url=OPENROUTER_BASE_URL,
        api_key=OPENROUTER_API_KEY,
        default_headers={
            "HTTP-Referer": "https://portinity.app",
            "X-Title": "Portinity AI Resume RAG",
        },
    )
    if OPENROUTER_API_KEY
    else None
)

# Embedding Client (Gemini primary when GEMINI_API_KEY is set, otherwise OpenRouter fallback)
embedding_client = (
    OpenAI(
        base_url=GEMINI_BASE_URL,
        api_key=GEMINI_API_KEY,
    )
    if GEMINI_API_KEY
    else openrouter_client
)

# LLM Client (Groq primary when GROQ_API_KEY is set, otherwise falls back to OpenRouter)
llm_client = (
    OpenAI(
        base_url=GROQ_BASE_URL,
        api_key=GROQ_API_KEY,
    )
    if GROQ_API_KEY
    else openrouter_client
)


def _embedding_request_kwargs(input_data, timeout: int) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "model": EMBEDDING_MODEL,
        "input": input_data,
        "encoding_format": "float",
        "timeout": timeout,
    }
    if EMBEDDING_PROVIDER == "gemini" and GEMINI_EMBEDDING_DIMENSIONS:
        kwargs["dimensions"] = GEMINI_EMBEDDING_DIMENSIONS
    return kwargs

# Problem 10 Fix: In-memory Embedding Cache
JD_EMBEDDING_CACHE: Dict[str, List[float]] = {}
DETECTED_DIMENSION: Optional[int] = None

# Problem 8 & 9 Fix: Retry Logic & Timeout
def retry_with_backoff(func, max_retries=3, backoff_factor=2):
    def wrapper(*args, **kwargs):
        retries = 0
        while retries < max_retries:
            try:
                return func(*args, **kwargs)
            except Exception as e:
                retries += 1
                if retries >= max_retries:
                    raise e
                sleep_time = backoff_factor ** retries
                print(f"⚠️ API Error ({e}). Retrying in {sleep_time}s...")
                time.sleep(sleep_time)
    return wrapper

# Problem 1 Fix: Confirm Embedding Dimension First
def detect_embedding_dimension() -> int:
    global DETECTED_DIMENSION
    if DETECTED_DIMENSION is not None:
        return DETECTED_DIMENSION
    
    print(f"🔍 Confirming embedding vector dimension from {EMBEDDING_PROVIDER.upper()} ({EMBEDDING_MODEL})...")
    try:
        if embedding_client is None:
            raise ValueError("Neither GEMINI_API_KEY nor OPENROUTER_API_KEY is configured for embeddings.")
        res = embedding_client.embeddings.create(
            **_embedding_request_kwargs("dimension_check", timeout=30)
        )
        dim = len(res.data[0].embedding)
        DETECTED_DIMENSION = dim
        print(f"✅ Dynamic Embedding Dimension Confirmed: {dim}")
        return dim
    except Exception as e:
        print(f"⚠️ Dimension detection failed ({e}).")
        if EMBEDDING_PROVIDER == "gemini" and GEMINI_EMBEDDING_DIMENSIONS:
            return GEMINI_EMBEDDING_DIMENSIONS
        raise

# Problem 13 Fix: Redesigned Flexible Database Schema
def init_pgvector_db():
    dim = detect_embedding_dimension()
    conn = get_db()
    try:
        cur = conn.cursor()
        
        # 1. Extension
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        
        # 2. Table with Metadata JSONB and Unique Constraint
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS user_embeddings (
                id SERIAL PRIMARY KEY,
                user_id INT NOT NULL,
                entity_type VARCHAR(30) NOT NULL,
                entity_id INT NOT NULL,
                title TEXT,
                content TEXT NOT NULL,
                metadata JSONB,
                embedding vector({dim}),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT unique_user_entity UNIQUE (user_id, entity_type, entity_id)
            );
        """)
        conn.commit()

        # 3. Alter Column Type dynamically if table already existed with different vector dimension
        try:
            cur.execute(f"ALTER TABLE user_embeddings ALTER COLUMN embedding TYPE vector({dim});")
            conn.commit()
        except Exception:
            conn.rollback()
            cur = conn.cursor()
            # If ALTER failed due to dimension incompatibility, drop table & recreate clean
            cur.execute("DROP TABLE IF EXISTS user_embeddings CASCADE;")
            cur.execute(f"""
                CREATE TABLE user_embeddings (
                    id SERIAL PRIMARY KEY,
                    user_id INT NOT NULL,
                    entity_type VARCHAR(30) NOT NULL,
                    entity_id INT NOT NULL,
                    title TEXT,
                    content TEXT NOT NULL,
                    metadata JSONB,
                    embedding vector({dim}),
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT unique_user_entity UNIQUE (user_id, entity_type, entity_id)
                );
            """)
            conn.commit()
        
        # 4. HNSW Index (pgvector index max limit is 2000 dimensions)
        if dim <= 2000:
            cur.execute("""
                CREATE INDEX IF NOT EXISTS user_embeddings_hnsw_idx 
                ON user_embeddings USING hnsw (embedding vector_cosine_ops);
            """)
            conn.commit()
        
        cur.close()
        print(f"✅ Table 'user_embeddings' with vector({dim}) and Unique Constraints initialized.")
    except Exception as err:
        conn.rollback()
        print(f"⚠️ Note on pgvector table init: {err}")
    finally:
        release_db(conn)

# Problem 12 Fix: Text Chunking
def chunk_text(text: str, max_words: int = 200, overlap: int = 30) -> List[str]:
    if not text:
        return []
    words = text.split()
    if len(words) <= max_words:
        return [text]
    
    chunks = []
    i = 0
    while i < len(words):
        chunk = " ".join(words[i:i + max_words])
        chunks.append(chunk)
        i += max_words - overlap
    return chunks

# Problem 3 & 9 Fix: Batch Embedding Requests with Timeout
def generate_embeddings_batch(texts: List[str]) -> List[List[float]]:
    if not texts:
        return []
    
    @retry_with_backoff
    def _call():
        if embedding_client is None:
            raise ValueError("Neither GEMINI_API_KEY nor OPENROUTER_API_KEY is configured for embeddings.")
        res = embedding_client.embeddings.create(
            **_embedding_request_kwargs(texts, timeout=60)
        )
        return [item.embedding for item in res.data]
    
    return _call()

# Problem 2 & 4 Fix: UPSERT with Metadata and ON CONFLICT DO UPDATE
def embed_and_store_user_data(user_id: int, entities: List[Dict[str, Any]]):
    """
    entities format:
    [{ 'type': 'project', 'id': 101, 'title': 'PlacementHub', 'content': '...', 'metadata': {'tags': ['react']} }]
    """
    if not entities:
        return
    
    # 1. Prepare batch contents for 1 API call
    contents = [e['content'] for e in entities]
    print(f"⚡ Batch embedding {len(contents)} entities in 1 API call...")
    embeddings = generate_embeddings_batch(contents)
    
    conn = get_db()
    try:
        cur = conn.cursor()
        
        # 2. Perform UPSERT with ON CONFLICT
        upsert_query = """
            INSERT INTO user_embeddings (user_id, entity_type, entity_id, title, content, metadata, embedding, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s::vector, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id, entity_type, entity_id) 
            DO UPDATE SET
                title = EXCLUDED.title,
                content = EXCLUDED.content,
                metadata = EXCLUDED.metadata,
                embedding = EXCLUDED.embedding,
                updated_at = CURRENT_TIMESTAMP;
        """
        
        for entity, emb in zip(entities, embeddings):
            cur.execute(upsert_query, (
                user_id,
                entity['type'],
                entity['id'],
                entity.get('title', ''),
                entity['content'],
                Json(entity.get('metadata', {})),
                emb
            ))
            
        conn.commit()
        cur.close()
        print(f"✅ UPSERT completed for {len(entities)} items in PostgreSQL 17.")
    except Exception as err:
        conn.rollback()
        print(f"❌ Error during UPSERT in pgvector: {err}")
        raise err
    finally:
        release_db(conn)

# Problem 10 & 14 & 5 Fix: Cached JD Embedding, Categorized Retrieval, Rich Metadata Return
def retrieve_categorized_context(user_id: int, job_description: str, category_counts: Dict[str, int] = None) -> Dict[str, List[Dict]]:
    if category_counts is None:
        category_counts = {
            'experience': 5, 
            'project': 5, 
            'skill': 25, 
            'certification': 5,
            'achievement': 5,
            'publication': 5,
            'volunteering': 5,
            'extracurricular': 5
        }
    
    # Problem 10: In-Memory Cache
    if job_description in JD_EMBEDDING_CACHE:
        jd_emb = JD_EMBEDDING_CACHE[job_description]
    else:
        jd_emb = generate_embeddings_batch([job_description])[0]
        JD_EMBEDDING_CACHE[job_description] = jd_emb
    
    conn = get_db()
    results_by_category = {}
    
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        
        for entity_type, limit in category_counts.items():
            if limit <= 0:
                results_by_category[entity_type] = []
                continue
            if entity_type == 'project':
                query = """
                    SELECT id, entity_type, entity_id, title, content, metadata, 1 - (embedding <=> %s::vector) AS similarity
                    FROM user_embeddings
                    WHERE user_id = %s
                      AND entity_type = %s
                      AND COALESCE(TRIM(metadata->>'repo_url'), '') != ''
                    ORDER BY embedding <=> %s::vector ASC
                    LIMIT %s;
                """
            else:
                query = """
                    SELECT id, entity_type, entity_id, title, content, metadata, 1 - (embedding <=> %s::vector) AS similarity
                    FROM user_embeddings
                    WHERE user_id = %s AND entity_type = %s
                    ORDER BY embedding <=> %s::vector ASC
                    LIMIT %s;
                """
            cur.execute(query, (jd_emb, user_id, entity_type, jd_emb, limit))
            rows = cur.fetchall()
            results_by_category[entity_type] = rows
            
        cur.close()
        return results_by_category
    finally:
        release_db(conn)

# Problem 6 Fix: Structured Prompt Context Builder
def build_structured_context_prompt(retrieved_data: Dict[str, List[Dict]]) -> str:
    sections = []
    
    if 'experience' in retrieved_data and retrieved_data['experience']:
        sections.append("### WORK EXPERIENCE")
        for item in retrieved_data['experience']:
            title = item.get('title') or 'Role'
            sections.append(f"• Title: {title}\n  Details: {item['content']}")
            
    if 'project' in retrieved_data and retrieved_data['project']:
        sections.append("\n### FEATURED PROJECTS")
        for item in retrieved_data['project']:
            title = item.get('title') or 'Project'
            sections.append(f"• Project: {title}\n  Details: {item['content']}")
            
    if 'skill' in retrieved_data and retrieved_data['skill']:
        sections.append("\n### SKILLS & COMPETENCIES")
        for item in retrieved_data['skill']:
            sections.append(f"• {item['content']}")
            
    if 'certification' in retrieved_data and retrieved_data['certification']:
        sections.append("\n### CERTIFICATIONS")
        for item in retrieved_data['certification']:
            title = item.get('title') or 'Certification'
            sections.append(f"• {title}: {item['content']}")

    if 'achievement' in retrieved_data and retrieved_data['achievement']:
        sections.append("\n### ACHIEVEMENTS")
        for item in retrieved_data['achievement']:
            title = item.get('title') or 'Achievement'
            sections.append(f"• {title}: {item['content']}")

    if 'publication' in retrieved_data and retrieved_data['publication']:
        sections.append("\n### PUBLICATIONS")
        for item in retrieved_data['publication']:
            title = item.get('title') or 'Publication'
            sections.append(f"• {title}: {item['content']}")

    if 'volunteering' in retrieved_data and retrieved_data['volunteering']:
        sections.append("\n### VOLUNTEERING")
        for item in retrieved_data['volunteering']:
            title = item.get('title') or 'Volunteering'
            sections.append(f"• {title}: {item['content']}")

    if 'extracurricular' in retrieved_data and retrieved_data['extracurricular']:
        sections.append("\n### EXTRACURRICULAR ACTIVITIES")
        for item in retrieved_data['extracurricular']:
            title = item.get('title') or 'Activity'
            sections.append(f"• {title}: {item['content']}")
            
    return "\n".join(sections)

from prompt_management.manager import render_latex_from_json, get_system_prompt, get_template_instructions

# Problem 7 & 8 & 9 Fix: LLM -> JSON Schema -> Jinja2 LaTeX Generation
def generate_tailored_resume(
    user_id: int, 
    job_description: str, 
    static_user_info: Dict[str, Any], 
    template_id: str = "blue-line",
    experience_level: str = ""
) -> Tuple[str, Dict[str, Any]]:
    # Calculate limits based on selected experience level
    exp_limit = 5
    proj_limit = 5
    exp_bullets = "2-3"
    proj_bullets = "3-4"
    
    if template_id == "blue-line":
        from prompt_management.adaptations.blue_line import get_blue_line_limits
        exp_limit, proj_limit, exp_bullets, proj_bullets = get_blue_line_limits(user_id, experience_level)
    elif template_id == "gray-banner":
        from prompt_management.adaptations.gray_banner import get_gray_banner_limits
        exp_limit, proj_limit, exp_bullets, proj_bullets = get_gray_banner_limits(user_id, experience_level)
    elif template_id == "elegant-beige":
        from prompt_management.adaptations.elegant_beige import get_elegant_beige_limits
        exp_limit, proj_limit, exp_bullets, proj_bullets = get_elegant_beige_limits(user_id, experience_level)
    elif template_id == "minimal-classic":
        from prompt_management.adaptations.minimal_classic import get_minimal_classic_limits
        exp_limit, proj_limit, exp_bullets, proj_bullets = get_minimal_classic_limits(user_id, experience_level)
    else:
        level = (experience_level or "").lower()
        if "entry" in level or "0-2" in level:
            exp_limit = 2
            proj_limit = 4
        elif "mid" in level or "2-5" in level:
            exp_limit = 3
            proj_limit = 2
        elif "senior" in level or "5-8" in level:
            exp_limit = 4
            proj_limit = 2
        elif "lead" in level or "8+" in level:
            exp_limit = 5
            proj_limit = 1

    category_counts = {
        'experience': exp_limit, 
        'project': proj_limit, 
        'skill': 25, 
        'certification': 5,
        'achievement': 5,
        'publication': 5,
        'volunteering': 5,
        'extracurricular': 5
    }

    # 1. Problem 14: Categorized context retrieval
    retrieved_data = retrieve_categorized_context(user_id, job_description, category_counts)
    
    # 2. Problem 6: Structured prompt
    structured_context = build_structured_context_prompt(retrieved_data)
    
    # Load template-specific instructions
    template_instructions = get_template_instructions(template_id)

    system_prompt = get_system_prompt()

    negative_constraints = []
    if not retrieved_data.get('experience'):
        negative_constraints.append("- The candidate has NO work experience. You MUST return \"experience\": [] in the JSON. Do NOT generate any job entries.")
    if not retrieved_data.get('project'):
        negative_constraints.append("- The candidate has NO projects. You MUST return \"projects\": [] in the JSON. Do NOT generate any project entries.")
    if not retrieved_data.get('certification'):
        negative_constraints.append("- The candidate has NO certifications. You MUST return \"certifications\": [] in the JSON. Do NOT generate any certifications.")
    if not retrieved_data.get('achievement'):
        negative_constraints.append("- The candidate has NO achievements/awards. You MUST return \"achievements\": [] in the JSON. Do NOT generate any achievements.")

    constraints_text = "\n".join(negative_constraints) if negative_constraints else ""

    user_prompt = f"""
TARGET JOB DESCRIPTION:
{job_description}

STATIC CANDIDATE INFO:
{json.dumps(static_user_info)}

RETRIEVED CANDIDATE DATA:
{structured_context}

STRICT COUNT & LENGTH CONSTRAINTS FOR THIS TARGET ROLE ({experience_level or "General"}):
- Work Experience: Output a MAXIMUM of {exp_limit} experience items. For each experience, you MUST write {exp_bullets} bullet points.
- Projects: Output a MAXIMUM of {proj_limit} project items. For each project, you MUST write {proj_bullets} bullet points.
"""
    if template_instructions:
        user_prompt += f"\nTEMPLATE DESIGN GUIDELINES (Enforce these structural constraints):\n{template_instructions}\n"
    if constraints_text:
        user_prompt += f"\nCRITICAL CONSTRAINTS FOR THIS SPECIFIC GENERATION:\n{constraints_text}\n"

    def _parse_llm_json(raw_text: str) -> Dict[str, Any]:
        stripped = (raw_text or "").strip()
        candidates = [stripped]
        fence_match = re.search(r'```(?:json)?\s*(.*?)\s*```', stripped, re.DOTALL | re.IGNORECASE)
        if fence_match:
            candidates.insert(0, fence_match.group(1).strip())
        first_brace = stripped.find("{")
        last_brace = stripped.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidates.append(stripped[first_brace:last_brace + 1])

        last_err = None
        for candidate in candidates:
            if not candidate:
                continue
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict) and parsed:
                    return parsed
                last_err = ValueError("LLM returned empty or non-object JSON.")
            except Exception as e:
                last_err = e
        raise ValueError(f"Failed to parse valid resume JSON from {LLM_PROVIDER} ({LLM_MODEL}): {last_err}")

    @retry_with_backoff
    def _call_llm():
        if llm_client is None:
            raise ValueError("Neither GROQ_API_KEY nor OPENROUTER_API_KEY is configured.")
        request_kwargs = {
            "model": LLM_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": 0.2,
            "timeout": 60,
        }
        if LLM_PROVIDER == "groq":
            request_kwargs["max_completion_tokens"] = 8192
            request_kwargs["response_format"] = {"type": "json_object"}
            request_kwargs["extra_body"] = {
                "reasoning_format": "hidden",
                "reasoning_effort": "low",
            }
        response = llm_client.chat.completions.create(**request_kwargs)
        if not response or not hasattr(response, 'choices') or not response.choices:
            raise ValueError(f"Empty or invalid response from {LLM_PROVIDER}: {response}")
        
        choice = response.choices[0]
        if not choice or not hasattr(choice, 'message') or not choice.message:
            raise ValueError("Choice has no message.")
            
        content = choice.message.content
        if not content or not content.strip():
            raise ValueError(f"Empty message content from {LLM_PROVIDER} (finish_reason={choice.finish_reason}).")

        print(f"🧾 LLM response: provider={LLM_PROVIDER} model={LLM_MODEL} finish_reason={choice.finish_reason} chars={len(content)}")
        return _parse_llm_json(content)

    print(f"🚀 Invoking {LLM_PROVIDER.upper()} ({LLM_MODEL}) for JSON Resume generation...")
    parsed_json = _call_llm()

    # Merge static info as defaults so header fields are always present
    final_data = {**static_user_info, **parsed_json, "experience_level": experience_level or ""}

    try:
        print("🎨 Rendering JSON data to LaTeX via Jinja2 template...")
        latex_code = render_latex_from_json(final_data, template_id)
        return latex_code, final_data
    except Exception as render_err:
        print(f"❌ Jinja2 Render Error: {render_err}")
        import traceback
        traceback.print_exc()
        raise render_err

if __name__ == "__main__":
    print("=== Portinity Production RAG Engine Initialized ===")

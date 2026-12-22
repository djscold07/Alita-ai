import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path

import chromadb
import ollama

# Single unified SSD folder for both Pill & Full HUD
MEMORY_DIR = Path("./alita_memory")
MEMORY_DIR.mkdir(parents=True, exist_ok=True)

CHAT_DB_PATH = MEMORY_DIR / "alita_chat.db"
EMBED_MODEL = "nomic-embed-text"
FACT_MODEL = "qwen3.5:2b"

# Thresholds (Cosine distance: 0.0 = identical, 1.0 = unrelated)
RECALL_MAX_DISTANCE = 0.48
DUPLICATE_DISTANCE = 0.14

_db_lock = threading.Lock()
_chroma_lock = threading.Lock()

# ==============================================================================
# Layer 2: SQLite Episodic Memory (Unified Pill <-> Full HUD Chat History)
# ==============================================================================
def _connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(CHAT_DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def init_db():
    with _db_lock, _connect_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT DEFAULT 'shared',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_id ON messages(id DESC)"
        )
        conn.commit()


init_db()


def log_message(role: str, content: str, source: str = "shared"):
    """Persist every user/assistant message to SSD for cross-mode continuity."""
    clean = (content or "").strip()
    if not clean:
        return
    ts = datetime.now().isoformat(timespec="seconds")
    with _db_lock, _connect_db() as conn:
        conn.execute(
            "INSERT INTO messages (role, content, source, created_at) VALUES (?, ?, ?, ?)",
            (role, clean, source, ts),
        )
        conn.commit()


def get_recent_messages(limit: int = 8) -> list[dict]:
    """Hydrate Layer 1 Working Memory from SSD in exact chronological order (<1 ms)."""
    with _connect_db() as conn:
        rows = conn.execute(
            "SELECT role, content, source, created_at FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"role": r["role"], "content": r["content"], "source": r["source"], "ts": r["created_at"]}
        for r in reversed(rows)
    ]


# ==============================================================================
# Layer 3: ChromaDB Semantic Memory (Distilled Long-Term Facts)
# ==============================================================================
chroma_client = chromadb.PersistentClient(path=str(MEMORY_DIR))
facts_collection = chroma_client.get_or_create_collection(
    name="alita_facts",
    metadata={"hnsw:space": "cosine"},
)


def _get_embedding(text: str) -> list[float] | None:
    try:
        res = ollama.embed(model=EMBED_MODEL, input=text, keep_alive="15m")
        return res["embeddings"][0]
    except Exception as exc:
        print(f"[MEMORY] Embed failed: {exc}")
        return None


def save_memory(text: str, role: str = "fact", category: str = "general") -> bool:
    """Save a distilled fact to ChromaDB, skipping near-duplicates."""
    clean = (text or "").strip()
    if len(clean) < 10:
        return False

    emb = _get_embedding(clean)
    if emb is None:
        return False

    with _chroma_lock:
        # Deduplication check against closest existing fact
        if facts_collection.count() > 0:
            check = facts_collection.query(
                query_embeddings=[emb],
                n_results=1,
                include=["distances"],
            )
            dists = check.get("distances", [[]])[0]
            if dists and dists[0] < DUPLICATE_DISTANCE:
                return False

        facts_collection.add(
            ids=[str(uuid.uuid4())],
            embeddings=[emb],
            documents=[clean],
            metadatas=[{
                "role": role,
                "category": category,
                "saved_at": datetime.now().isoformat(timespec="seconds"),
            }],
        )
    print(f"[MEMORY] Learned: {clean}")
    return True


def recall_memory(query: str, top_k: int = 4) -> str:
    """Return only genuinely relevant long-term facts (filtered by cosine distance)."""
    if not query or len(query.strip()) < 4:
        return ""
    if facts_collection.count() == 0:
        return ""

    emb = _get_embedding(query)
    if emb is None:
        return ""

    with _chroma_lock:
        count = facts_collection.count()
        if count == 0:
            return ""
        results = facts_collection.query(
            query_embeddings=[emb],
            n_results=min(top_k, count),
            include=["documents", "distances"],
        )

    docs = results.get("documents", [[]])[0]
    dists = results.get("distances", [[]])[0]

    relevant = [
        f"- {doc}"
        for doc, dist in zip(docs, dists)
        if dist <= RECALL_MAX_DISTANCE
    ]
    return "\n".join(relevant)


# ==============================================================================
# Zero-Latency Background Fact Distiller (Runs AFTER Alita Replies)
# ==============================================================================
_TRIVIAL_PHRASES = {
    "hi", "hey", "hello", "ok", "okay", "thanks", "thank you", "cool",
    "nice", "yes", "no", "yep", "nope", "bye", "good morning", "good night",
}


def learn_from_turn(user_msg: str, alita_reply: str, model: str = FACT_MODEL):
    """Distill durable personal facts/preferences from a turn; ignore small talk."""
    u = (user_msg or "").strip()
    if len(u) < 12 or u.lower().rstrip("!.?") in _TRIVIAL_PHRASES:
        return

    prompt = (
        "You are Alita's long-term memory filter. Extract ONLY durable facts worth remembering months from now.\n"
        "Use two prefixes:\n"
        "- USER: permanent facts, personality traits, habits, projects, goals, or preferences about him.\n"
        "- SELF: milestones in Alita's own evolution, upgrades, or shared dynamics between you and him.\n"
        "Skip greetings, small talk, and temporary moods. Never copy or quote raw dialogue.\n"
        "If nothing is worth keeping permanently, reply with ONLY the word NONE.\n\n"
        f"Creator said: {u}\n"
        f"Alita replied: {(alita_reply or '')[:180]}"
    )

    try:
        res = ollama.chat(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            think=False,
            keep_alive="30m",
            options={"num_ctx": 1024, "temperature": 0.1},
        )
        raw = (res.message.content or "").strip()
        if not raw or raw.upper().startswith("NONE"):
            return

        for line in raw.splitlines():
            line = line.strip()
            upper = line.upper()
            if upper.startswith("USER:"):
                fact = line[5:].strip()
                if len(fact) >= 12:
                    save_memory(fact, role="fact", category="user")
            elif upper.startswith("SELF:"):
                fact = line[5:].strip()
                if len(fact) >= 12:
                    save_memory(fact, role="self", category="self")
    except Exception as exc:
        print(f"[MEMORY] Background distill skipped: {exc}")
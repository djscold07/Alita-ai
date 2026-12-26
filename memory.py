from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import sqlite3
import threading
import uuid

import chromadb
import ollama

BASE_DIR = Path(__file__).resolve().parent
MEMORY_ROOT = (BASE_DIR / "alita_memory").resolve()
USERS_ROOT = (MEMORY_ROOT / "users").resolve()
DEFAULT_USER_ID = "owner"

EMBED_MODEL = "nomic-embed-text"
FACT_MODEL = "qwen3.5:2b"

# Thresholds (Cosine distance: 0.0 = identical, 1.0 = unrelated)
RECALL_MAX_DISTANCE = 0.48
DUPLICATE_DISTANCE = 0.14

_VALID_USER_ID = re.compile(r"^[a-z0-9_]+$")


@dataclass
class _UserMemoryStore:
    user_id: str
    memory_dir: Path
    chat_db_path: Path
    db_lock: threading.Lock
    chroma_lock: threading.Lock
    chroma_client: chromadb.PersistentClient
    facts_collection: object


_stores_lock = threading.Lock()
_stores: dict[str, _UserMemoryStore] = {}


def _resolve_user_dir(user_id: str) -> tuple[str, Path]:
    uid = (user_id or DEFAULT_USER_ID).strip().lower()
    if not _VALID_USER_ID.match(uid):
        raise ValueError(f"Invalid user_id: {user_id!r}")
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    user_dir = (USERS_ROOT / uid).resolve()
    if not user_dir.is_relative_to(USERS_ROOT):
        raise ValueError("Resolved user directory escaped USERS_ROOT")
    return uid, user_dir


def _connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


def _init_db(db_path: Path, db_lock: threading.Lock):
    with db_lock, closing(_connect_db(db_path)) as conn:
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


def get_store(user_id: str = DEFAULT_USER_ID) -> _UserMemoryStore:
    uid, user_dir = _resolve_user_dir(user_id)
    with _stores_lock:
        existing = _stores.get(uid)
        if existing is not None:
            return existing

        user_dir.mkdir(parents=True, exist_ok=True)
        chat_db_path = user_dir / "alita_chat.db"
        db_lock = threading.Lock()
        chroma_lock = threading.Lock()
        _init_db(chat_db_path, db_lock)

        chroma_client = chromadb.PersistentClient(path=str(user_dir))
        facts_collection = chroma_client.get_or_create_collection(
            name="alita_facts",
            metadata={"hnsw:space": "cosine"},
        )

        store = _UserMemoryStore(
            user_id=uid,
            memory_dir=user_dir,
            chat_db_path=chat_db_path,
            db_lock=db_lock,
            chroma_lock=chroma_lock,
            chroma_client=chroma_client,
            facts_collection=facts_collection,
        )
        _stores[uid] = store
        print(f"[MEMORY] Ready store: {uid} -> {user_dir}")
        return store


# ==============================================================================
# Layer 2: SQLite Episodic Memory (Per-User Chat History)
# ==============================================================================
def log_message(
    role: str,
    content: str,
    source: str = "shared",
    user_id: str = DEFAULT_USER_ID,
):
    """Persist every user/assistant message into that user's isolated SQLite DB."""
    clean = (content or "").strip()
    if not clean:
        return
    store = get_store(user_id)
    ts = datetime.now().isoformat(timespec="seconds")
    with store.db_lock, closing(_connect_db(store.chat_db_path)) as conn:
        conn.execute(
            "INSERT INTO messages (role, content, source, created_at) VALUES (?, ?, ?, ?)",
            (role, clean, source, ts),
        )
        conn.commit()


def get_recent_messages(limit: int = 8, user_id: str = DEFAULT_USER_ID) -> list[dict]:
    """Hydrate Layer 1 Working Memory from that user's isolated SQLite DB."""
    store = get_store(user_id)
    with store.db_lock, closing(_connect_db(store.chat_db_path)) as conn:
        rows = conn.execute(
            "SELECT role, content, source, created_at FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"role": r["role"], "content": r["content"], "source": r["source"], "ts": r["created_at"]}
        for r in reversed(rows)
    ]


# ==============================================================================
# Layer 3: ChromaDB Semantic Memory (Per-User Long-Term Facts)
# ==============================================================================
def _get_embedding(text: str) -> list[float] | None:
    try:
        res = ollama.embed(model=EMBED_MODEL, input=text, keep_alive="15m")
        return res["embeddings"][0]
    except Exception as exc:
        print(f"[MEMORY] Embed failed: {exc}")
        return None


def save_memory(
    text: str,
    role: str = "fact",
    category: str = "general",
    user_id: str = DEFAULT_USER_ID,
) -> bool:
    """Save a distilled fact to that user's ChromaDB collection, skipping near-duplicates."""
    clean = (text or "").strip()
    if len(clean) < 10:
        return False

    emb = _get_embedding(clean)
    if emb is None:
        return False

    store = get_store(user_id)
    with store.chroma_lock:
        if store.facts_collection.count() > 0:
            check = store.facts_collection.query(
                query_embeddings=[emb],
                n_results=1,
                include=["distances"],
            )
            dists = check.get("distances", [[]])[0]
            if dists and dists[0] < DUPLICATE_DISTANCE:
                return False

        store.facts_collection.add(
            ids=[str(uuid.uuid4())],
            embeddings=[emb],
            documents=[clean],
            metadatas=[{
                "role": role,
                "category": category,
                "user_id": store.user_id,
                "saved_at": datetime.now().isoformat(timespec="seconds"),
            }],
        )
    print(f"[MEMORY:{store.user_id}] Learned: {clean}")
    return True


def recall_memory(
    query: str,
    top_k: int = 4,
    user_id: str = DEFAULT_USER_ID,
) -> str:
    """Return only genuinely relevant long-term facts from that user's store."""
    if not query or len(query.strip()) < 4:
        return ""

    store = get_store(user_id)
    with store.chroma_lock:
        if store.facts_collection.count() == 0:
            return ""

    emb = _get_embedding(query)
    if emb is None:
        return ""

    with store.chroma_lock:
        count = store.facts_collection.count()
        if count == 0:
            return ""
        results = store.facts_collection.query(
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


def learn_from_turn(
    user_msg: str,
    alita_reply: str,
    model: str = FACT_MODEL,
    user_id: str = DEFAULT_USER_ID,
    display_name: str = "JD",
    is_owner: bool = True,
):
    """Distill durable facts into that user's store; keep SELF milestones owner-only."""
    u = (user_msg or "").strip()
    if len(u) < 12 or u.lower().rstrip("!.?") in _TRIVIAL_PHRASES:
        return

    if is_owner:
        prompt = (
            "You are a strict fact extractor for Alita's memory.\n"
            "Extract ONLY concrete, permanent facts EXPLICITLY stated in the Creator's message below.\n"
            "Strict rules:\n"
            "- NEVER invent, guess, or assume hobbies, colors, projects, or upgrades.\n"
            "- Ignore greetings, server tests, small talk, and poetic or roleplay lines.\n"
            "- Use 'USER:' ONLY for a real fact the Creator explicitly stated about himself.\n"
            "- Use 'SELF:' ONLY if the Creator explicitly stated a real upgrade or milestone for Alita.\n"
            "- If the Creator did not state a concrete permanent fact, reply with ONLY the word NONE.\n\n"
            f"Creator said: {u}"
        )
    else:
        prompt = (
            f"You are a strict fact extractor for a guest user named {display_name}.\n"
            "Extract ONLY concrete, permanent facts EXPLICITLY stated in the user's message below.\n"
            "NEVER invent, guess, or assume anything. Ignore greetings, tests, and small talk.\n"
            "- Use 'USER:' ONLY for a real fact the user explicitly stated about themselves.\n"
            "- If no concrete permanent fact was stated, reply with ONLY the word NONE.\n\n"
            f"{display_name} said: {u}"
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
                    save_memory(fact, role="fact", category="user", user_id=user_id)
            elif is_owner and upper.startswith("SELF:"):
                fact = line[5:].strip()
                if len(fact) >= 12:
                    save_memory(fact, role="self", category="self", user_id=user_id)
    except Exception as exc:
        print(f"[MEMORY:{user_id}] Background distill skipped: {exc}")
import uuid
import ollama
import chromadb

EMBED_MODEL = "nomic-embed-text"

# Saves long-term memories directly inside D:\jarvis-ai\jarvis_memory
chroma_client = chromadb.PersistentClient(path="./jarvis_memory")
collection = chroma_client.get_or_create_collection(name="jarvis_long_term")


def _get_embedding(text: str) -> list[float]:
    res = ollama.embed(model=EMBED_MODEL, input=text)
    return res["embeddings"][0]


def save_memory(text: str, role: str = "user"):
    """Saves a fact or exchange into shared long-term memory."""
    if not text or len(text.strip()) < 8:
        return
    collection.add(
        ids=[str(uuid.uuid4())],
        embeddings=[_get_embedding(text)],
        documents=[text],
        metadatas=[{"role": role}],
    )


def recall_memory(query: str, top_k: int = 3) -> str:
    """Fetches the most relevant past memories for any LLM to use."""
    if collection.count() == 0:
        return ""
    results = collection.query(
        query_embeddings=[_get_embedding(query)],
        n_results=min(top_k, collection.count()),
    )
    docs = results.get("documents", [[]])[0]
    if not docs:
        return ""
    return "\n".join(f"- {doc}" for doc in docs)
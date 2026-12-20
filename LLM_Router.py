from asyncio import timeout_at
import httpx
from ollama import AsyncClient

# Priority order: Primary -> Fast Fallback -> Multimodal Backup
LLM_CHAIN = [ "qwen2.5:3b",
             # "llama3.2:3b",
             #   "qwen3.5:2b",
]
VISION_MODEL = "qwen3.5:2b"


async def ask_llm_chain(
    messages: list,
    tools: list | None = None,
    has_image: bool = False,
):
    """Routes the request and fails over automatically if a model stalls or errors."""
    order = (
        [VISION_MODEL] + [m for m in LLM_CHAIN if m != VISION_MODEL]
        if has_image
        else LLM_CHAIN
    )

    client = AsyncClient()
    last_error = None

    for model_name in order:
        try:
            kwargs = {
                "model": model_name,
                "messages": messages,
                "tools": tools or [],
                "keep_alive": "5m",
            }
            # Disable hidden thinking tokens on Qwen 3/3.5 for fast voice replies
            if model_name.startswith("qwen3"):
                kwargs["think"] = False

            response = await client.chat(**kwargs)
            print(f"[ROUTER] Responded via: {model_name}")
            return response, model_name

        except (httpx.ReadTimeout, httpx.ConnectTimeout):
            print(f"[ROUTER] {model_name} timed out after {timeout_at}s. Failing over...")
            last_error = f"{model_name} timed out"
        except Exception as e:
            print(f"[ROUTER] {model_name} failed ({e}). Failing over...")
            last_error = str(e)

    raise RuntimeError(f"All LLMs in the chain failed. Last error: {last_error}")

# Real-Time Token Streaming Router, it yeilds the reply token by token the instant as they are genrated by LLMs.
async def stream_llm_chain(messages: list, has_image: bool = False):
    """Streams tokens in real time from the first available model in LLM_CHAIN."""
    order = (
        [VISION_MODEL] + [m for m in LLM_CHAIN if m != VISION_MODEL]
        if has_image
        else LLM_CHAIN
    )

    client = AsyncClient()
    last_error = None

    for model_name in order:
        try:
            kwargs = {
                "model": model_name,
                "messages": messages,
                "stream": True,
                "keep_alive": "5m",
            }
            if model_name.startswith("qwen3"):
                kwargs["think"] = False

            stream = await client.chat(**kwargs)
            print(f"[ROUTER] Streaming via: {model_name}")
            async for part in stream:
                token = part.message.content or ""
                if token:
                    yield token, model_name
            return

        except Exception as e:
            print(f"[ROUTER] Stream failed on {model_name} ({e}). Failing over...")
            last_error = str(e)

    raise RuntimeError(f"All LLMs in the chain failed to stream. Last error: {last_error}")
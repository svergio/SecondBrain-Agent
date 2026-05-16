from __future__ import annotations

from ollama import Client


def embed_texts(*, texts: list[str], model: str, host: str) -> list[list[float]]:
    client = Client(host=host)
    embeddings: list[list[float]] = []
    for text in texts:
        response = client.embeddings(model=model, prompt=text)
        embedding = response.get("embedding") if isinstance(response, dict) else getattr(response, "embedding", None)
        if not isinstance(embedding, list):
            raise RuntimeError("Ollama returned an invalid embedding response.")
        embeddings.append([float(value) for value in embedding])
    return embeddings

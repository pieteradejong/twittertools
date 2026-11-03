"""A deterministic stand-in for Ollama embeddings, for offline tests.

Each word maps to a concept dimension, so synonyms land close together and the
tests can check meaning-based ranking without a model. Task prefixes
("search_document: " etc.) are ignored, like any word without a concept.
"""

import numpy as np

CONCEPTS = {
    0: "car automobile vehicle engine driving",
    1: "cat kitten feline purr",
    2: "database sqlite postgres query index",
    3: "bread baking sourdough oven flour",
}
WORD_TO_DIM = {w: d for d, words in CONCEPTS.items() for w in words.split()}
DIM = len(CONCEPTS) + 1  # the last dimension: words with no concept


class StubEmbedder:
    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        self.calls.append(list(texts))
        out = []
        for t in texts:
            v = np.zeros(DIM, dtype=np.float32)
            for w in t.lower().replace(":", " ").split():
                v[WORD_TO_DIM.get(w.strip(".,!?"), DIM - 1)] += 1
            out.append(v.tolist())
        return out

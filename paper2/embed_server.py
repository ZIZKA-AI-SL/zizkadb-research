"""A deterministic stand-in for an embedding model, OpenAI-compatible (POST /v1/embeddings).

Words are hashed into 384 dimensions and the vector normalised, so the same
text always gives the same vector and texts sharing words are close. Enough to
exercise the vector column, the index and the embedding cache; not a model.

    python embed_server.py [port]
"""

import hashlib
import json
import math
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIMS = 384


def embed(text: str) -> list[float]:
    v = [0.0] * DIMS
    for word in re.findall(r"[a-z0-9@.]+", text.lower()):
        h = hashlib.sha256(word.encode()).digest()
        v[int.from_bytes(h[:4], "big") % DIMS] += 1.0 if h[4] & 1 else -1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        texts = body.get("input")
        texts = [texts] if isinstance(texts, str) else texts or []
        out = {"object": "list", "model": body.get("model"),
               "data": [{"object": "embedding", "index": i, "embedding": embed(t)} for i, t in enumerate(texts)]}
        raw = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8319), Handler).serve_forever()

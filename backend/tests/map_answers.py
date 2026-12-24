"""What the map query answered, for a test that calls its handler as a function.

The handler (backend/routers/embeddings.py get_embeddings_post) answers JSON as a response built in pieces off the
event loop (PointsJSON), not as a dict. Every test that reads that answer reads it through `json_answer`, so the next
change of its shape is one edit here."""

import json
from typing import Any


def json_answer(response: Any) -> dict:
    """The JSON answer of the map query as the dict a client gets."""
    return json.loads(b''.join(response.pieces))

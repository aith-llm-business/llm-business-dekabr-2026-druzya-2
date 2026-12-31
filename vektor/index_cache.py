"""Optional, versioned cache for the fixed corporate rule embeddings only.

No meeting text, query vector, credentials, decisions or generated output is
persisted here. Corrupt/mismatched caches are misses, not analysis failures.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path

from src.advanced_retriever import corpus_fingerprint, fragment_text
from src.disputa_api import BASE_URL, EMBEDDING_MODEL

CACHE_SCHEMA = 1
MAX_FILE_BYTES = 12_000_000
MAX_DIMENSIONS = 4096


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def metadata(fragments):
    return {"schema": CACHE_SCHEMA, "gateway": BASE_URL, "model": EMBEDDING_MODEL,
            "corpus": corpus_fingerprint(fragments),
            "input_hash": _digest([fragment_text(f) for f in fragments]),
            "count": len(fragments)}


def valid_vectors(vectors, count):
    if not isinstance(vectors, list) or len(vectors) != count or not vectors:
        return False
    if not isinstance(vectors[0], list) or not 1 <= len(vectors[0]) <= MAX_DIMENSIONS:
        return False
    size = len(vectors[0])
    try:
        return all(isinstance(v,list) and len(v)==size and
                   all(type(x) in (int,float) and math.isfinite(x) for x in v) and
                   0 < sum(x*x for x in v) < math.inf for v in vectors)
    except (OverflowError, TypeError, ValueError):
        return False


def load_index(path, fragments):
    if path is None:
        return None
    try:
        path = Path(path)
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        expected = metadata(fragments)
        if not isinstance(data,dict) or set(data)!={"metadata","vectors","checksum"} or data["metadata"]!=expected:
            return None
        vectors = data["vectors"]
        if not valid_vectors(vectors,expected["count"]) or data["checksum"]!=_digest({"metadata":expected,"vectors":vectors}):
            return None
        return vectors
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def save_index(path, fragments, vectors):
    """Atomic best-effort write; no reason to fail an otherwise valid analysis."""
    if path is None or not valid_vectors(vectors,len(fragments)):
        return False
    temp=None
    try:
        path=Path(path)
        data={"metadata":metadata(fragments),"vectors":vectors}
        data["checksum"]=_digest(data)
        payload=json.dumps(data,ensure_ascii=False,separators=(",", ":"),allow_nan=False).encode("utf-8")
        if len(payload)>MAX_FILE_BYTES:
            return False
        path.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".rule-index-",suffix=".tmp",delete=False) as f:
            temp=Path(f.name); f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(temp,path)
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
    finally:
        if temp is not None:
            try: temp.unlink(missing_ok=True)
            except OSError: pass

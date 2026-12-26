"""Offline semantic document retrieval and extractive QA engine for PDFs.

Retains lightweight local JSONL + NumPy (.npy) storage with strict offline
SentenceTransformer loading (all-MiniLM-L6-v2, 384-dim L2-normalized vectors),
index versioning, per-candidate threshold filtering, duplicate suppression,
and a persistent JSON-lines worker mode ('serve') to load the model only once.

This module is strictly extractive and non-generative: it never calls external
APIs or generative LLMs.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
import time
import warnings
from typing import Any

# Enforce UTF-8 stdio on Windows so bullets/dashes/smart quotes never turn into U+FFFD.
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# Enforce strict offline behavior before importing Hugging Face / torch libraries.
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=FutureWarning)

import numpy as np

# Ensure sibling import works regardless of caller CWD.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from semantic_chunker import (  # noqa: E402
    DEFAULT_EXPECTED_DIM,
    DEFAULT_MAX_CHUNK_TOKENS,
    DEFAULT_OVERLAP_TOKENS,
    INDEX_VERSION,
    MODEL_NAME,
    ModelConfigError,
    PDFProcessingError,
    chunk_pdf_to_records,
    compute_file_sha256,
    read_model_constraints,
    resolve_local_model_path,
    write_chunks_jsonl,
)

DEFAULT_TOP_K = 3
DEFAULT_MIN_SCORE = 0.25
DEFAULT_BATCH_SIZE = 32
DEFAULT_DEDUP_JACCARD = 0.80
NOT_FOUND_MESSAGE = "The requested information could not be found in this document."

# Process-level singletons reused across requests in persistent worker mode.
_MODEL = None
_MODEL_PATH: str | None = None
_MODEL_META: dict[str, Any] | None = None
_INDEX_CACHE: dict[str, Any] = {}


class IndexValidationError(RuntimeError):
    """Raised when stored JSONL chunks or .npy embeddings are invalid or outdated."""

    def __init__(self, message: str, code: str = "INDEX_INVALID"):
        super().__init__(message)
        self.code = code


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def get_model():
    """Load the local SentenceTransformer model exactly once per process."""
    global _MODEL, _MODEL_PATH, _MODEL_META
    if _MODEL is not None:
        return _MODEL, _MODEL_META

    t0 = time.perf_counter()
    model_path = resolve_local_model_path()
    constraints = read_model_constraints(model_path)

    from sentence_transformers import SentenceTransformer

    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        try:
            model = SentenceTransformer(model_path, device="cpu", local_files_only=True)
        except TypeError:
            # Compatibility with older sentence-transformers versions (< 3.x)
            model = SentenceTransformer(model_path, device="cpu")

    # Sync model's max_seq_length strictly to verified config limit.
    actual_max_seq = int(getattr(model, "max_seq_length", constraints["max_seq_length"]))
    effective_max_seq = min(actual_max_seq, constraints["max_seq_length"])
    model.max_seq_length = effective_max_seq
    embedding_dim = int(model.get_sentence_embedding_dimension() or constraints["embedding_dim"])

    _MODEL = model
    _MODEL_PATH = model_path
    _MODEL_META = {
        "model_name": MODEL_NAME,
        "model_path": model_path,
        "max_seq_length": effective_max_seq,
        "embedding_dim": embedding_dim,
        "load_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    return _MODEL, _MODEL_META


def _l2_normalize(matrix: np.ndarray) -> np.ndarray:
    """Safely L2-normalize 1D or 2D float32 arrays without dividing by zero."""
    arr = np.asarray(matrix, dtype=np.float32)
    if arr.ndim == 1:
        norm = float(np.linalg.norm(arr))
        if norm > 1e-12:
            return arr / norm
        return np.zeros_like(arr, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    safe_norms = np.where(norms > 1e-12, norms, 1.0)
    return arr / safe_norms


def _atomic_save_npy(array: np.ndarray, output_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(output_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{output_path}.tmp.npy"
    np.save(tmp_path, np.asarray(array, dtype=np.float32))
    os.replace(tmp_path, output_path)


def _read_and_validate_chunks(chunks_path: str, require_current_version: bool = True) -> list[dict[str, Any]]:
    if not os.path.isfile(chunks_path):
        raise IndexValidationError(
            f"Chunks file not found: {chunks_path}. Please process the PDF first.",
            code="INDEX_MISSING",
        )
    if os.path.getsize(chunks_path) == 0:
        raise IndexValidationError(
            f"Chunks file is empty: {chunks_path}. Please re-process the PDF.",
            code="INDEX_INVALID",
        )

    chunks: list[dict[str, Any]] = []
    with open(chunks_path, "r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise IndexValidationError(
                    f"Corrupted JSONL at line {line_no} in '{os.path.basename(chunks_path)}': {exc}",
                    code="INDEX_CORRUPTED",
                ) from exc
            if not isinstance(obj, dict) or "content" not in obj:
                raise IndexValidationError(
                    f"Invalid chunk record at line {line_no} in '{os.path.basename(chunks_path)}'.",
                    code="INDEX_CORRUPTED",
                )
            chunks.append(obj)

    if not chunks:
        raise IndexValidationError(
            f"No valid chunks found in '{os.path.basename(chunks_path)}'.",
            code="INDEX_INVALID",
        )

    if require_current_version:
        first_version = chunks[0].get("index_version")
        if first_version != INDEX_VERSION:
            raise IndexValidationError(
                f"Existing PDF index uses outdated format (version={first_version}, expected={INDEX_VERSION}). "
                "Please click 'Submit & Process' to rebuild the index with the MiniLM tokenizer.",
                code="INDEX_OUTDATED",
            )
        for idx, chunk in enumerate(chunks):
            if chunk.get("index_version") != INDEX_VERSION:
                raise IndexValidationError(
                    f"Mixed index versions detected at chunk {idx}. Please re-process the PDF.",
                    code="INDEX_OUTDATED",
                )
            if chunk.get("model_name") != MODEL_NAME:
                raise IndexValidationError(
                    f"Index model mismatch at chunk {idx} ({chunk.get('model_name')} != {MODEL_NAME}). "
                    "Please re-process the PDF.",
                    code="INDEX_MODEL_MISMATCH",
                )

    return chunks


def encode_texts(texts: list[str], batch_size: int = DEFAULT_BATCH_SIZE) -> tuple[np.ndarray, dict[str, Any]]:
    """Batch-encode texts into L2-normalized float32 embeddings."""
    model, meta = get_model()
    embeddings = model.encode(
        texts,
        batch_size=batch_size,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    embeddings = np.asarray(embeddings, dtype=np.float32)
    if embeddings.ndim == 1:
        embeddings = embeddings.reshape(1, -1)
    if not np.isfinite(embeddings).all():
        raise RuntimeError("Generated embeddings contain NaN or infinite values.")
    # Ensure exact unit norm even on custom pooling stacks.
    embeddings = _l2_normalize(embeddings)
    return embeddings, meta


def embed_chunks(
    chunks_path: str,
    embeddings_path: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Read validated JSONL chunks, generate normalized batch embeddings, and save .npy."""
    t0 = time.perf_counter()
    chunks = _read_and_validate_chunks(chunks_path, require_current_version=True)
    contents = [str(c["content"]) for c in chunks]

    embeddings, meta = encode_texts(contents, batch_size=batch_size)
    if embeddings.shape != (len(chunks), meta["embedding_dim"]):
        raise RuntimeError(
            f"Unexpected embedding shape {embeddings.shape}; "
            f"expected ({len(chunks)}, {meta['embedding_dim']})."
        )

    _atomic_save_npy(embeddings, embeddings_path)

    # Update in-memory cache immediately.
    _cache_index(chunks_path, embeddings_path, chunks, embeddings)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "message": f"Saved {len(embeddings)} normalized embeddings to: {embeddings_path}",
        "count": int(embeddings.shape[0]),
        "dim": int(embeddings.shape[1]),
        "index_version": INDEX_VERSION,
        "model_name": MODEL_NAME,
        "embed_ms": elapsed_ms,
        "model_load_ms": meta["load_ms"],
    }


def _file_signature(path: str) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size)


def _cache_index(
    chunks_path: str,
    embeddings_path: str,
    chunks: list[dict[str, Any]],
    embeddings: np.ndarray,
) -> None:
    key = (os.path.abspath(chunks_path), os.path.abspath(embeddings_path))
    _INDEX_CACHE.clear()  # Keep desktop memory footprint bounded to active document.
    _INDEX_CACHE[key] = {
        "chunks_sig": _file_signature(chunks_path),
        "emb_sig": _file_signature(embeddings_path),
        "chunks": chunks,
        "embeddings": embeddings,
    }


def load_index(
    chunks_path: str,
    embeddings_path: str,
    expected_dim: int = DEFAULT_EXPECTED_DIM,
) -> tuple[list[dict[str, Any]], np.ndarray, bool]:
    """Load and validate chunks + embeddings, reusing in-memory cache when unchanged."""
    if not os.path.isfile(chunks_path):
        raise IndexValidationError(
            f"Chunks file not found: {chunks_path}. Please process the PDF first.",
            code="INDEX_MISSING",
        )
    if not os.path.isfile(embeddings_path):
        raise IndexValidationError(
            f"Embeddings file not found: {embeddings_path}. Please process the PDF first.",
            code="INDEX_MISSING",
        )

    key = (os.path.abspath(chunks_path), os.path.abspath(embeddings_path))
    chunks_sig = _file_signature(chunks_path)
    emb_sig = _file_signature(embeddings_path)
    cached = _INDEX_CACHE.get(key)
    if cached and cached["chunks_sig"] == chunks_sig and cached["emb_sig"] == emb_sig:
        return cached["chunks"], cached["embeddings"], True

    chunks = _read_and_validate_chunks(chunks_path, require_current_version=True)

    try:
        embeddings = np.load(embeddings_path, allow_pickle=False)
    except Exception as exc:
        raise IndexValidationError(
            f"Failed to load embeddings '{os.path.basename(embeddings_path)}': {exc}. Please re-process the PDF.",
            code="INDEX_CORRUPTED",
        ) from exc

    if embeddings.ndim != 2:
        raise IndexValidationError(
            f"Invalid embeddings array rank ({embeddings.ndim}D); expected 2D array.",
            code="INDEX_INVALID",
        )
    if embeddings.shape[0] != len(chunks):
        raise IndexValidationError(
            f"Embedding count mismatch: {embeddings.shape[0]} embeddings vs {len(chunks)} chunks. "
            "Please re-process the PDF.",
            code="INDEX_MISMATCH",
        )
    if embeddings.shape[1] != expected_dim:
        raise IndexValidationError(
            f"Embedding dimension mismatch: got {embeddings.shape[1]}, expected {expected_dim}. "
            "Please re-process the PDF.",
            code="INDEX_DIM_MISMATCH",
        )
    if not np.isfinite(embeddings).all():
        raise IndexValidationError(
            "Embeddings contain NaN or infinite values. Please re-process the PDF.",
            code="INDEX_CORRUPTED",
        )

    embeddings = np.asarray(embeddings, dtype=np.float32)
    norms = np.linalg.norm(embeddings, axis=1)
    if np.any(norms <= 1e-12):
        raise IndexValidationError(
            "Embeddings contain zero-length vectors. Please re-process the PDF.",
            code="INDEX_CORRUPTED",
        )
    if not np.allclose(norms, 1.0, atol=1e-2):
        embeddings = _l2_normalize(embeddings)

    _cache_index(chunks_path, embeddings_path, chunks, embeddings)
    return chunks, embeddings, False


def _is_valid_existing_index_for_pdf(
    pdf_path: str,
    chunks_path: str,
    embeddings_path: str,
    expected_dim: int = DEFAULT_EXPECTED_DIM,
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Check if an up-to-date v2 index already matches the exact PDF contents."""
    try:
        chunks, embeddings, _ = load_index(chunks_path, embeddings_path, expected_dim=expected_dim)
        pdf_sha = compute_file_sha256(pdf_path)
        if chunks[0].get("doc_sha256") == pdf_sha and embeddings.shape[0] == len(chunks):
            return True, chunks
    except Exception:
        return False, None
    return False, None


def index_pdf(
    pdf_path: str,
    chunks_path: str,
    embeddings_path: str,
    max_tokens: int = DEFAULT_MAX_CHUNK_TOKENS,
    overlap_tokens: int = DEFAULT_OVERLAP_TOKENS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    force: bool = False,
) -> dict[str, Any]:
    """End-to-end offline indexing: reuse valid v2 cache, else chunk + batch embed."""
    t0 = time.perf_counter()
    model, meta = get_model()

    if not force:
        reused, existing_chunks = _is_valid_existing_index_for_pdf(
            pdf_path, chunks_path, embeddings_path, expected_dim=meta["embedding_dim"]
        )
        if reused and existing_chunks is not None:
            return {
                "reused": True,
                "message": "Valid index already exists for this PDF. Ready for questions.",
                "chunk_count": len(existing_chunks),
                "index_version": INDEX_VERSION,
                "model_name": MODEL_NAME,
                "embedding_dim": meta["embedding_dim"],
                "max_seq_length": meta["max_seq_length"],
                "total_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

    chunks, chunk_stats = chunk_pdf_to_records(
        pdf_path=pdf_path,
        tokenizer=model.tokenizer,
        model_path=meta["model_path"],
        max_tokens=max_tokens,
        overlap_tokens=overlap_tokens,
    )
    write_chunks_jsonl(chunks, chunks_path)

    t_emb = time.perf_counter()
    contents = [c["content"] for c in chunks]
    embeddings, _ = encode_texts(contents, batch_size=batch_size)
    _atomic_save_npy(embeddings, embeddings_path)
    embed_ms = round((time.perf_counter() - t_emb) * 1000, 1)

    _cache_index(chunks_path, embeddings_path, chunks, embeddings)

    return {
        "reused": False,
        "message": f"Indexed {len(chunks)} passages ({meta['embedding_dim']}-dim normalized embeddings).",
        **chunk_stats,
        "embedding_dim": meta["embedding_dim"],
        "embed_ms": embed_ms,
        "model_load_ms": meta["load_ms"],
        "total_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def _tokenize_for_dedup(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _is_redundant_candidate(candidate_text: str, selected_texts: list[str]) -> bool:
    cand_norm = re.sub(r"\s+", " ", candidate_text).strip().lower()
    cand_tokens = _tokenize_for_dedup(candidate_text)
    if not cand_norm:
        return True

    for sel_text in selected_texts:
        sel_norm = re.sub(r"\s+", " ", sel_text).strip().lower()
        if cand_norm == sel_norm or cand_norm in sel_norm or sel_norm in cand_norm:
            return True
        sel_tokens = _tokenize_for_dedup(sel_text)
        if cand_tokens and sel_tokens:
            overlap = len(cand_tokens & sel_tokens)
            union = len(cand_tokens | sel_tokens)
            if union > 0 and (overlap / union) >= DEFAULT_DEDUP_JACCARD:
                return True
    return False


def retrieve_passages(
    question: str,
    chunks_path: str,
    embeddings_path: str,
    top_k: int = DEFAULT_TOP_K,
    min_score: float = DEFAULT_MIN_SCORE,
) -> dict[str, Any]:
    """Retrieve up to top_k non-redundant extractive passages above min_score."""
    t0 = time.perf_counter()
    if not isinstance(question, str) or not question.strip():
        return {"error": "Please enter a non-empty question.", "code": "EMPTY_QUESTION"}
    if top_k < 1:
        return {"error": "top_k must be at least 1.", "code": "INVALID_PARAM"}

    cleaned_question = question.strip()
    _, meta = get_model()
    chunks, embeddings, cache_hit = load_index(
        chunks_path, embeddings_path, expected_dim=meta["embedding_dim"]
    )

    query_vec, _ = encode_texts([cleaned_question], batch_size=1)
    q = query_vec[0]
    if float(np.linalg.norm(q)) <= 1e-12:
        return {"message": NOT_FOUND_MESSAGE, "results": []}

    # Vectors are L2-normalized float32, so cosine similarity is a dot product.
    similarities = embeddings @ q
    ranked_indices = np.argsort(similarities)[::-1]

    results: list[dict[str, Any]] = []
    selected_texts: list[str] = []

    for idx in ranked_indices:
        score = float(similarities[idx])
        # Filter every candidate individually (not just the top score).
        if score < min_score:
            break  # Ranked descending, so no remaining candidate passes min_score.

        chunk = chunks[int(idx)]
        content = str(chunk["content"])
        if _is_redundant_candidate(content, selected_texts):
            continue

        selected_texts.append(content)
        results.append(
            {
                "id": chunk.get("id", f"chunk_{idx}"),
                "document_id": chunk.get("document_id", ""),
                "section_title": chunk.get("section_title", "Untitled Section"),
                "page": chunk.get("page", 1),
                "content": content,
                "tokens": chunk.get("tokens"),
                "chunk_type": chunk.get("chunk_type", "section_sentences"),
                "score": round(score, 4),
            }
        )
        if len(results) >= top_k:
            break

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if not results:
        return {
            "message": NOT_FOUND_MESSAGE,
            "results": [],
            "query_ms": elapsed_ms,
            "cache_hit": cache_hit,
            "min_score": min_score,
        }

    return {
        "results": results,
        "query_ms": elapsed_ms,
        "cache_hit": cache_hit,
        "min_score": min_score,
    }


def serve_loop() -> None:
    """Persistent JSON-lines worker: loads MiniLM once and serves requests on stdin/stdout."""
    _log(f"NEX_OFF PDF worker ready (index_version={INDEX_VERSION})")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req.get("cmd")

            if cmd == "ping":
                resp = {
                    "id": req_id,
                    "ok": True,
                    "model_loaded": _MODEL is not None,
                    "index_version": INDEX_VERSION,
                }
            elif cmd == "warmup":
                _, meta = get_model()
                resp = {"id": req_id, "ok": True, **meta}
            elif cmd == "index":
                data = index_pdf(
                    pdf_path=req["pdf_path"],
                    chunks_path=req["chunks_path"],
                    embeddings_path=req["embeddings_path"],
                    max_tokens=int(req.get("max_tokens", DEFAULT_MAX_CHUNK_TOKENS)),
                    overlap_tokens=int(req.get("overlap_tokens", DEFAULT_OVERLAP_TOKENS)),
                    batch_size=int(req.get("batch_size", DEFAULT_BATCH_SIZE)),
                    force=bool(req.get("force", False)),
                )
                resp = {"id": req_id, "ok": True, **data}
            elif cmd == "answer":
                data = retrieve_passages(
                    question=req.get("question", ""),
                    chunks_path=req["chunks_path"],
                    embeddings_path=req["embeddings_path"],
                    top_k=int(req.get("top_k", DEFAULT_TOP_K)),
                    min_score=float(req.get("min_score", DEFAULT_MIN_SCORE)),
                )
                if "error" in data:
                    resp = {"id": req_id, "ok": False, **data}
                else:
                    resp = {"id": req_id, "ok": True, **data}
            elif cmd == "shutdown":
                print(json.dumps({"id": req_id, "ok": True, "message": "bye"}), flush=True)
                return
            else:
                resp = {"id": req_id, "ok": False, "error": f"Unknown command: {cmd}"}

        except IndexValidationError as exc:
            resp = {"id": req_id, "ok": False, "error": str(exc), "code": exc.code}
        except (ModelConfigError, PDFProcessingError, ValueError, KeyError) as exc:
            resp = {"id": req_id, "ok": False, "error": str(exc), "code": type(exc).__name__}
        except Exception as exc:
            resp = {"id": req_id, "ok": False, "error": f"Unexpected worker error: {exc}"}

        print(json.dumps(resp, ensure_ascii=False), flush=True)


def _emit_and_exit(payload: dict[str, Any] | list[dict[str, Any]], code: int = 0) -> None:
    print(json.dumps(payload, ensure_ascii=False))
    if code:
        sys.exit(code)


def main() -> None:
    if len(sys.argv) < 2:
        _emit_and_exit(
            {"error": "Usage: python rag_handler.py <embed|answer|index|serve> [args...]"}, 1
        )

    mode = sys.argv[1]
    try:
        if mode == "serve":
            serve_loop()
        elif mode == "embed":
            parser = argparse.ArgumentParser(prog="rag_handler.py embed")
            parser.add_argument("chunks_jsonl")
            parser.add_argument("embeddings_npy")
            parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
            args = parser.parse_args(sys.argv[2:])
            result = embed_chunks(args.chunks_jsonl, args.embeddings_npy, batch_size=args.batch_size)
            _emit_and_exit(result)
        elif mode == "index":
            parser = argparse.ArgumentParser(prog="rag_handler.py index")
            parser.add_argument("pdf_path")
            parser.add_argument("chunks_jsonl")
            parser.add_argument("embeddings_npy")
            parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_CHUNK_TOKENS)
            parser.add_argument("--overlap-tokens", type=int, default=DEFAULT_OVERLAP_TOKENS)
            parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
            parser.add_argument("--force", action="store_true")
            args = parser.parse_args(sys.argv[2:])
            result = index_pdf(
                pdf_path=args.pdf_path,
                chunks_path=args.chunks_jsonl,
                embeddings_path=args.embeddings_npy,
                max_tokens=args.max_tokens,
                overlap_tokens=args.overlap_tokens,
                batch_size=args.batch_size,
                force=args.force,
            )
            _emit_and_exit(result)
        elif mode == "answer":
            parser = argparse.ArgumentParser(prog="rag_handler.py answer")
            parser.add_argument("chunks_jsonl")
            parser.add_argument("embeddings_npy")
            parser.add_argument("question")
            parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
            parser.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
            args = parser.parse_args(sys.argv[2:])
            result = retrieve_passages(
                question=args.question,
                chunks_path=args.chunks_jsonl,
                embeddings_path=args.embeddings_npy,
                top_k=args.top_k,
                min_score=args.min_score,
            )
            if "error" in result:
                _emit_and_exit(result, 1)
            # Keep clean CLI payload compatible with both list and dict consumers.
            if result["results"]:
                _emit_and_exit(result["results"])
            else:
                _emit_and_exit({"message": result["message"]})
        else:
            _emit_and_exit({"error": f"Unknown mode: {mode}"}, 1)
    except IndexValidationError as exc:
        _emit_and_exit({"error": str(exc), "code": exc.code}, 1)
    except (ModelConfigError, PDFProcessingError, ValueError) as exc:
        _emit_and_exit({"error": str(exc), "code": type(exc).__name__}, 1)
    except Exception as exc:
        _emit_and_exit({"error": str(exc)}, 1)


if __name__ == "__main__":
    main()

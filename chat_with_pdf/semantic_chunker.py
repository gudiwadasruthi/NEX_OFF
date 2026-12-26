"""Offline PDF extraction and structure-aware, sentence-preserving chunking.

Uses the native WordPiece tokenizer associated with the local
``sentence-transformers/all-MiniLM-L6-v2`` model (no Tiktoken dependency) so
chunk token budgets match the embedding model exactly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import warnings
from collections import Counter
from typing import Any

# Enforce UTF-8 stdio on Windows to avoid cp1252 mojibake / replacement chars.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# Enforce strict offline behavior before importing Hugging Face libraries.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

try:
    import pymupdf
except ImportError:  # Fallback for older PyMuPDF releases
    import fitz as pymupdf  # type: ignore[no-redef]

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_CACHE_DIRNAME = "models--sentence-transformers--all-MiniLM-L6-v2"
INDEX_VERSION = 2

DEFAULT_MAX_CHUNK_TOKENS = 240
DEFAULT_OVERLAP_TOKENS = 32
DEFAULT_EXPECTED_DIM = 384
MIN_FRAGMENT_TOKENS = 6

_TOKENIZER_CACHE: dict[str, Any] = {}

_REQUIRED_MODEL_FILES = ("config.json",)
_REQUIRED_TOKENIZER_FILES = ("tokenizer.json", "vocab.txt")
_REQUIRED_WEIGHT_FILES = ("model.safetensors", "pytorch_model.bin")

# Common abbreviations that should not trigger sentence splits.
_ABBREV_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|Fig|fig|Eq|eq|No|no|Ch|ch|Sec|sec|Vol|vol|Ref|ref|pp|p)\.$",
    re.IGNORECASE,
)

# Numbered section header like "1. Introduction" or "2.3.1 Normal Forms"
_NUMBERED_HEADING_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+[A-Z]")

# Bullet prefix
_BULLET_START_RE = re.compile(r"^(?:[•●▪◦‣\-*]|\u2022|\u25cf|\u25aa|\u25e6)\s+")


class ModelConfigError(RuntimeError):
    """Raised when local offline model or tokenizer assets are missing/invalid."""


class PDFProcessingError(RuntimeError):
    """Raised when a PDF file cannot be parsed or contains no extractable text."""


def get_project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_local_model_path(project_root: str | None = None) -> str:
    """Resolve the local offline snapshot path for all-MiniLM-L6-v2.

    Never downloads from the network; raises ModelConfigError with clear
    diagnostics if local assets are missing or incomplete.
    """
    env_override = os.environ.get("NEXOFF_EMBEDDING_MODEL_PATH", "").strip()
    if env_override:
        if _is_valid_model_dir(env_override):
            return env_override
        raise ModelConfigError(
            f"NEXOFF_EMBEDDING_MODEL_PATH points to an incomplete or missing model directory: {env_override}"
        )

    root = project_root or get_project_root()
    repo_dir = os.path.join(root, "local_models", MODEL_CACHE_DIRNAME)
    snapshots_dir = os.path.join(repo_dir, "snapshots")

    if not os.path.isdir(snapshots_dir):
        raise ModelConfigError(
            f"Local embedding model not found at: {snapshots_dir}. "
            f"Place '{MODEL_NAME}' snapshot files in 'local_models/{MODEL_CACHE_DIRNAME}/snapshots/<revision>/'. "
            "Offline mode forbids automatic downloads."
        )

    candidates: list[str] = []
    ref_main = os.path.join(repo_dir, "refs", "main")
    if os.path.isfile(ref_main):
        with open(ref_main, "r", encoding="utf-8") as f:
            rev = f.read().strip()
        if rev:
            candidates.append(os.path.join(snapshots_dir, rev))

    for entry in sorted(os.listdir(snapshots_dir)):
        full = os.path.join(snapshots_dir, entry)
        if os.path.isdir(full) and full not in candidates:
            candidates.append(full)

    for candidate in candidates:
        if _is_valid_model_dir(candidate):
            return candidate

    raise ModelConfigError(
        f"No valid local snapshot for '{MODEL_NAME}' found under {snapshots_dir}. "
        "Required files: config.json, tokenizer.json (or vocab.txt), and model.safetensors (or pytorch_model.bin). "
        "Offline mode forbids automatic downloads."
    )


def _is_valid_model_dir(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    files = set(os.listdir(path))
    has_config = all(name in files for name in _REQUIRED_MODEL_FILES)
    has_tok = any(name in files for name in _REQUIRED_TOKENIZER_FILES)
    has_weights = any(name in files for name in _REQUIRED_WEIGHT_FILES)
    return has_config and has_tok and has_weights


def read_model_constraints(model_path: str) -> dict[str, int]:
    """Read actual max sequence length, hidden size, and special token count."""
    config_path = os.path.join(model_path, "config.json")
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    pos_emb = int(cfg.get("max_position_embeddings", 512))
    hidden_size = int(cfg.get("hidden_size", DEFAULT_EXPECTED_DIM))

    st_max = pos_emb
    st_cfg_path = os.path.join(model_path, "sentence_bert_config.json")
    if os.path.isfile(st_cfg_path):
        with open(st_cfg_path, "r", encoding="utf-8") as f:
            st_cfg = json.load(f)
        if st_cfg.get("max_seq_length"):
            st_max = int(st_cfg["max_seq_length"])

    tok_max = pos_emb
    tok_cfg_path = os.path.join(model_path, "tokenizer_config.json")
    if os.path.isfile(tok_cfg_path):
        with open(tok_cfg_path, "r", encoding="utf-8") as f:
            tok_cfg = json.load(f)
        raw_tok_max = tok_cfg.get("model_max_length")
        if isinstance(raw_tok_max, int) and 0 < raw_tok_max < 100000:
            tok_max = raw_tok_max

    effective_max_seq_length = min(st_max, pos_emb, tok_max)
    # BERT-style models wrap inputs with [CLS] and [SEP].
    num_special_tokens = 2
    max_content_tokens = max(1, effective_max_seq_length - num_special_tokens)

    return {
        "max_seq_length": effective_max_seq_length,
        "max_content_tokens": max_content_tokens,
        "num_special_tokens": num_special_tokens,
        "embedding_dim": hidden_size,
    }


def load_native_tokenizer(model_path: str | None = None):
    """Load the native Hugging Face tokenizer strictly from local files."""
    resolved = model_path or resolve_local_model_path()
    if resolved in _TOKENIZER_CACHE:
        return _TOKENIZER_CACHE[resolved]

    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(resolved, local_files_only=True, use_fast=True)
    _TOKENIZER_CACHE[resolved] = tokenizer
    return tokenizer


def validate_chunk_params(
    max_tokens: int,
    overlap_tokens: int,
    constraints: dict[str, int],
) -> tuple[int, int]:
    """Validate requested chunking parameters against model constraints."""
    max_content = constraints["max_content_tokens"]
    if max_tokens < 16:
        raise ValueError(f"max_tokens must be >= 16, got {max_tokens}")
    if max_tokens > max_content:
        raise ValueError(
            f"max_tokens ({max_tokens}) exceeds model content capacity "
            f"({max_content} = max_seq_length {constraints['max_seq_length']} - "
            f"{constraints['num_special_tokens']} special tokens)."
        )
    if overlap_tokens < 0:
        raise ValueError(f"overlap_tokens must be >= 0, got {overlap_tokens}")
    if overlap_tokens >= max_tokens:
        raise ValueError(
            f"overlap_tokens ({overlap_tokens}) must be smaller than max_tokens ({max_tokens})."
        )
    return int(max_tokens), int(overlap_tokens)


def compute_file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _normalize_line_text(text: str) -> str:
    """Clean PDF extraction whitespace artifacts without losing meaning."""
    # Replace non-breaking spaces / zero-width / soft hyphens.
    text = text.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "").replace("\u00ad", "")
    # Remove control characters except tab/newline.
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    # Collapse repeated whitespace.
    text = re.sub(r"[ \t]+", " ", text).strip()
    # Fix stray spaces before punctuation created by PDF span splitting.
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    return text


def _normalize_for_dedup(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _dehyphenate_join(lines: list[str]) -> str:
    """Join wrapped PDF lines, repairing end-of-line hyphenated words."""
    if not lines:
        return ""
    parts: list[str] = []
    for line in lines:
        cleaned = _normalize_line_text(line)
        if not cleaned:
            continue
        if parts and parts[-1].endswith("-") and len(parts[-1]) >= 2 and parts[-1][-2].isalpha() and cleaned[0].islower():
            parts[-1] = parts[-1][:-1] + cleaned
        else:
            parts.append(cleaned)
    return _normalize_line_text(" ".join(parts))


def _estimate_body_font_size(doc) -> float:
    """Estimate the dominant body text font size weighted by character count."""
    size_weights: Counter[float] = Counter()
    for page in doc:
        try:
            blocks = page.get_text("dict")["blocks"]
        except Exception:
            continue
        for block in blocks:
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = span.get("text", "").strip()
                    if not txt:
                        continue
                    size = round(float(span.get("size", 0)) * 2) / 2
                    if size > 0:
                        size_weights[size] += len(txt)
    if not size_weights:
        return 11.0
    return size_weights.most_common(1)[0][0]


def _is_heading_line(
    line_text: str,
    max_font: float,
    is_bold: bool,
    body_font_size: float,
) -> bool:
    """Conservative, structure-aware heading detector.

    Avoids misclassifying bold inline sentence fragments (e.g., 'simultaneously.'),
    numbered body clauses, or bullet sentences as headings.
    """
    text = line_text.strip()
    if not text or len(text) > 100:
        return False

    # Ignore pure numbers / page footers / punctuation.
    if not any(ch.isalpha() for ch in text):
        return False

    # Strip leading bullet marker solely for inspection.
    stripped_bullet = _BULLET_START_RE.sub("", text).strip()
    if not stripped_bullet:
        return False

    words = stripped_bullet.split()
    if len(words) > 12:
        return False

    # Avoid wrapped bold sentence continuations starting with lowercase.
    if stripped_bullet[0].islower():
        return False

    # Reject lines that look like full body clauses with sentence-ending period
    # (unless they are numbered section titles like "1. Introduction").
    is_numbered_header = bool(_NUMBERED_HEADING_RE.match(stripped_bullet))
    if stripped_bullet.endswith((".", ",", ";")) and not is_numbered_header:
        return False

    # Reject bullet definitions containing a colon followed by a long body sentence.
    if ":" in stripped_bullet and not stripped_bullet.endswith(":"):
        after_colon = stripped_bullet.split(":", 1)[1].strip()
        if len(after_colon.split()) >= 5:
            return False

    # Reject numbered list items that clearly read as body sentences.
    if re.match(r"^\d+\.\s+", stripped_bullet) and len(words) > 8 and not (max_font >= body_font_size + 1.0):
        return False

    # Strong signal: notably larger font than body text.
    if max_font >= max(body_font_size + 1.0, body_font_size * 1.12):
        return True

    # Medium signal: numbered heading with bold styling.
    if is_bold and is_numbered_header and len(words) <= 9:
        return True

    # Medium signal: short standalone bold heading ending with ':' or '?' or title-like without punctuation.
    if is_bold and len(words) <= 8:
        if stripped_bullet.endswith(("?", ":")):
            return True
        if not any(p in stripped_bullet for p in (",", ";", " - ")):
            # Require at least one capitalized word starting the line and no trailing lowercase fragment.
            if stripped_bullet[0].isupper() and not stripped_bullet.endswith("."):
                return True

    return False


def _clean_heading_title(text: str) -> str:
    cleaned = _normalize_line_text(text)
    cleaned = _BULLET_START_RE.sub("", cleaned).strip()
    return cleaned or "Untitled Section"


def extract_page_sections(pdf_path: str) -> tuple[list[dict[str, Any]], int]:
    """Extract structured sections from a PDF while preserving exact 1-based page numbers."""
    if not os.path.isfile(pdf_path):
        raise PDFProcessingError(f"PDF file not found: {pdf_path}")
    if os.path.getsize(pdf_path) == 0:
        raise PDFProcessingError(f"PDF file is empty (0 bytes): {pdf_path}")

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:
        raise PDFProcessingError(f"Failed to open PDF '{os.path.basename(pdf_path)}': {exc}") from exc

    try:
        if doc.is_encrypted:
            raise PDFProcessingError(
                f"PDF '{os.path.basename(pdf_path)}' is encrypted and cannot be processed offline without decryption."
            )
        page_count = len(doc)
        if page_count == 0:
            raise PDFProcessingError(f"PDF '{os.path.basename(pdf_path)}' contains no pages.")

        body_font_size = _estimate_body_font_size(doc)
        all_sections: list[dict[str, Any]] = []
        active_heading: str | None = None

        for page_idx, page in enumerate(doc):
            page_num = page_idx + 1
            try:
                page_dict = page.get_text("dict")
            except Exception as exc:
                raise PDFProcessingError(f"Failed reading page {page_num}: {exc}") from exc

            blocks = [b for b in page_dict.get("blocks", []) if b.get("type", 0) == 0 and b.get("lines")]
            # Preserve natural reading order: top-to-bottom, left-to-right.
            blocks.sort(key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))

            current_title = active_heading or f"Page {page_num}"
            current_paragraphs: list[list[str]] = []

            def flush_section() -> None:
                nonlocal current_paragraphs
                para_texts = []
                for para_lines in current_paragraphs:
                    joined = _dehyphenate_join(para_lines)
                    if joined:
                        para_texts.append(joined)
                if para_texts:
                    all_sections.append(
                        {
                            "title": current_title,
                            "page": page_num,
                            "paragraphs": para_texts,
                        }
                    )
                current_paragraphs = []

            for block in blocks:
                block_lines_data = []
                for line in block.get("lines", []):
                    spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
                    if not spans:
                        continue
                    line_text = _normalize_line_text(" ".join(s["text"].strip() for s in spans))
                    if not line_text:
                        continue
                    # Weighted font size (avoid tiny superscript inflating/deflating metrics)
                    max_font = max(float(s.get("size", 0)) for s in spans)
                    total_chars = sum(len(s["text"].strip()) for s in spans) or 1
                    bold_chars = sum(
                        len(s["text"].strip())
                        for s in spans
                        if ("bold" in s.get("font", "").lower() or bool(int(s.get("flags", 0)) & 16))
                    )
                    is_bold = (bold_chars / total_chars) >= 0.65
                    block_lines_data.append((line_text, max_font, is_bold))

                if not block_lines_data:
                    continue

                para_buf: list[str] = []
                for line_text, max_font, is_bold in block_lines_data:
                    if _is_heading_line(line_text, max_font, is_bold, body_font_size):
                        if para_buf:
                            current_paragraphs.append(para_buf)
                            para_buf = []
                        flush_section()
                        current_title = _clean_heading_title(line_text)
                        active_heading = current_title
                    else:
                        # Start a new logical paragraph on explicit bullet item markers.
                        if _BULLET_START_RE.match(line_text) and para_buf:
                            current_paragraphs.append(para_buf)
                            para_buf = [line_text]
                        else:
                            para_buf.append(line_text)

                if para_buf:
                    current_paragraphs.append(para_buf)

            flush_section()

        if not all_sections:
            raise PDFProcessingError(
                f"No extractable text found in '{os.path.basename(pdf_path)}'. "
                "The PDF may be scanned/image-only or empty."
            )

        return all_sections, page_count
    finally:
        doc.close()


def split_into_sentences(text: str) -> list[str]:
    """Split a paragraph into sentences while preserving abbreviations and decimals."""
    cleaned = _normalize_line_text(text)
    if not cleaned:
        return []

    # First protect explicit bullet boundaries inside single extracted paragraphs.
    parts = re.split(r"(?<=\s)(?=[•●▪◦‣]\s)", cleaned)
    sentences: list[str] = []

    for part in parts:
        part = part.strip()
        if not part:
            continue

        # Candidate splits after sentence-ending punctuation followed by whitespace and uppercase/digit/quote/bullet.
        raw_splits = re.split(r"(?<=[.!?])\s+(?=[\"'(“‘•●▪◦‣A-Z0-9])", part)
        buf = ""
        for piece in raw_splits:
            piece = piece.strip()
            if not piece:
                continue
            if not buf:
                buf = piece
                continue
            # Keep together if previous piece ends with a known abbreviation or single initial (e.g. "A.").
            if _ABBREV_RE.search(buf) or re.search(r"\b[A-Z]\.$", buf):
                buf = f"{buf} {piece}"
            else:
                sentences.append(buf)
                buf = piece
        if buf:
            sentences.append(buf)

    return [s for s in sentences if s.strip()]


def _count_content_tokens(tokenizer, text: str) -> int:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return len(tokenizer.encode(text, add_special_tokens=False, truncation=False))


def _count_total_tokens(tokenizer, text: str) -> int:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return len(tokenizer.encode(text, add_special_tokens=True, truncation=False))


def _split_long_sentence(
    sentence: str,
    tokenizer,
    max_tokens: int,
    overlap_tokens: int,
    max_seq_length: int,
) -> list[tuple[str, int]]:
    """Split an exceptionally long sentence at MiniLM token boundaries."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        token_ids = tokenizer.encode(sentence, add_special_tokens=False, truncation=False)

    if len(token_ids) <= max_tokens:
        return [(sentence, len(token_ids))]

    step = max(1, max_tokens - overlap_tokens)
    pieces: list[tuple[str, int]] = []
    start = 0

    while start < len(token_ids):
        end = min(len(token_ids), start + max_tokens)
        window_ids = token_ids[start:end]
        decoded = tokenizer.decode(window_ids, skip_special_tokens=True, clean_up_tokenization_spaces=True).strip()
        if decoded:
            # Ensure decoded->re-encoded round-trip strictly fits within model capacity.
            total_len = _count_total_tokens(tokenizer, decoded)
            shrink_end = len(window_ids)
            while total_len > max_seq_length and shrink_end > 8:
                shrink_end -= max(1, total_len - max_seq_length)
                decoded = tokenizer.decode(
                    window_ids[:shrink_end], skip_special_tokens=True, clean_up_tokenization_spaces=True
                ).strip()
                total_len = _count_total_tokens(tokenizer, decoded)
            if decoded:
                pieces.append((decoded, _count_content_tokens(tokenizer, decoded)))
        if end >= len(token_ids):
            break
        start += step

    return pieces


def _pack_sentences_into_chunks(
    sentences: list[str],
    tokenizer,
    max_tokens: int,
    overlap_tokens: int,
    max_seq_length: int,
) -> list[tuple[str, int, str]]:
    """Greedily combine consecutive sentences into chunks within the token budget."""
    sent_items: list[tuple[str, int, bool]] = []
    for s in sentences:
        tok_len = _count_content_tokens(tokenizer, s)
        if tok_len == 0:
            continue
        if tok_len > max_tokens:
            for piece_text, piece_len in _split_long_sentence(
                s, tokenizer, max_tokens, overlap_tokens, max_seq_length
            ):
                if piece_len > 0:
                    sent_items.append((piece_text, piece_len, True))
        else:
            sent_items.append((s, tok_len, False))

    if not sent_items:
        return []

    raw_chunks: list[tuple[str, int, str]] = []
    cur_sents: list[tuple[str, int]] = []
    cur_tokens = 0
    cur_has_split = False

    def flush_current() -> None:
        nonlocal cur_sents, cur_tokens, cur_has_split
        if not cur_sents:
            return
        text = _normalize_line_text(" ".join(t for t, _ in cur_sents))
        if not text:
            cur_sents = []
            cur_tokens = 0
            cur_has_split = False
            return
        exact_tokens = _count_content_tokens(tokenizer, text)
        # Guard against edge case where joining two strings adds 1+ WordPiece tokens.
        while exact_tokens + 2 > max_seq_length and len(cur_sents) > 1:
            cur_sents.pop()
            text = _normalize_line_text(" ".join(t for t, _ in cur_sents))
            exact_tokens = _count_content_tokens(tokenizer, text)
        chunk_type = "long_sentence_split" if cur_has_split else "section_sentences"
        raw_chunks.append((text, exact_tokens, chunk_type))

    i = 0
    while i < len(sent_items):
        s_text, s_len, s_is_split = sent_items[i]

        # Always emit a token-split oversized segment cleanly on its own boundary.
        if s_is_split:
            flush_current()
            cur_sents = []
            cur_tokens = 0
            cur_has_split = False
            raw_chunks.append((s_text, s_len, "long_sentence_split"))
            i += 1
            continue

        if not cur_sents:
            cur_sents = [(s_text, s_len)]
            cur_tokens = s_len
            cur_has_split = False
            i += 1
            continue

        projected_tokens = cur_tokens + s_len
        if projected_tokens <= max_tokens:
            candidate_text = f"{' '.join(t for t, _ in cur_sents)} {s_text}"
            if _count_content_tokens(tokenizer, candidate_text) <= max_tokens:
                cur_sents.append((s_text, s_len))
                cur_tokens = projected_tokens
                i += 1
                continue

        # Flush current chunk and carry trailing sentence(s) within overlap_tokens.
        prev_sents = list(cur_sents)
        flush_current()

        overlap_sents: list[tuple[str, int]] = []
        overlap_sum = 0
        if overlap_tokens > 0:
            for prev_text, prev_len in reversed(prev_sents):
                if overlap_sum + prev_len <= overlap_tokens and overlap_sum + prev_len + s_len <= max_tokens:
                    overlap_sents.insert(0, (prev_text, prev_len))
                    overlap_sum += prev_len
                else:
                    break

        cur_sents = overlap_sents
        cur_tokens = overlap_sum
        cur_has_split = False

    flush_current()

    # Label single-chunk sections clearly.
    if len(raw_chunks) == 1 and raw_chunks[0][2] == "section_sentences":
        raw_chunks[0] = (raw_chunks[0][0], raw_chunks[0][1], "section_single")

    return raw_chunks


def _merge_tiny_same_page_sections(
    sections: list[dict[str, Any]],
    tokenizer,
    max_tokens: int,
) -> list[dict[str, Any]]:
    """Merge very short orphaned fragments with adjacent content on the same page."""
    if len(sections) <= 1:
        return sections

    merged: list[dict[str, Any]] = []
    for sec in sections:
        sec_text = " ".join(sec["paragraphs"])
        sec_tokens = _count_content_tokens(tokenizer, sec_text)
        if not sec_text.strip() or sec_tokens == 0:
            continue

        if (
            merged
            and merged[-1]["page"] == sec["page"]
            and sec_tokens < MIN_FRAGMENT_TOKENS
        ):
            prev_text = " ".join(merged[-1]["paragraphs"])
            combined_tokens = _count_content_tokens(tokenizer, f"{prev_text} {sec_text}")
            if combined_tokens <= max_tokens:
                merged[-1]["paragraphs"].extend(sec["paragraphs"])
                continue

        merged.append(
            {
                "title": sec["title"],
                "page": sec["page"],
                "paragraphs": list(sec["paragraphs"]),
            }
        )

    # Second pass: if the first section on a page is tiny, prepend it to the next section on that page.
    result: list[dict[str, Any]] = []
    i = 0
    while i < len(merged):
        cur = merged[i]
        cur_text = " ".join(cur["paragraphs"])
        cur_tokens = _count_content_tokens(tokenizer, cur_text)
        if (
            cur_tokens < MIN_FRAGMENT_TOKENS
            and i + 1 < len(merged)
            and merged[i + 1]["page"] == cur["page"]
        ):
            nxt = merged[i + 1]
            nxt_text = " ".join(nxt["paragraphs"])
            if _count_content_tokens(tokenizer, f"{cur_text} {nxt_text}") <= max_tokens:
                nxt["paragraphs"] = cur["paragraphs"] + nxt["paragraphs"]
                i += 1
                continue
        result.append(cur)
        i += 1

    return result


def chunk_pdf_to_records(
    pdf_path: str,
    tokenizer=None,
    model_path: str | None = None,
    max_tokens: int = DEFAULT_MAX_CHUNK_TOKENS,
    overlap_tokens: int = DEFAULT_OVERLAP_TOKENS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract and chunk a PDF into validated metadata-rich records."""
    t0 = time.perf_counter()
    resolved_model_path = model_path or resolve_local_model_path()
    constraints = read_model_constraints(resolved_model_path)
    validated_max, validated_overlap = validate_chunk_params(max_tokens, overlap_tokens, constraints)

    tok = tokenizer or load_native_tokenizer(resolved_model_path)
    pdf_filename = os.path.basename(pdf_path)
    document_id = os.path.splitext(pdf_filename)[0]
    doc_sha256 = compute_file_sha256(pdf_path)

    raw_sections, page_count = extract_page_sections(pdf_path)
    sections = _merge_tiny_same_page_sections(raw_sections, tok, validated_max)

    all_chunks: list[dict[str, Any]] = []
    seen_normalized: set[str] = set()
    chunk_counter = 0
    max_total_tokens_seen = 0
    duplicates_removed = 0
    trailing_subsets_removed = 0

    for sec in sections:
        sec_sentences: list[str] = []
        for para in sec["paragraphs"]:
            sec_sentences.extend(split_into_sentences(para))

        packed = _pack_sentences_into_chunks(
            sec_sentences,
            tok,
            validated_max,
            validated_overlap,
            constraints["max_seq_length"],
        )

        # Drop redundant trailing chunk fully contained in preceding chunk of the same section.
        filtered_packed: list[tuple[str, int, str]] = []
        for idx, (text, tok_count, ctype) in enumerate(packed):
            norm = _normalize_for_dedup(text)
            if not norm:
                continue
            if idx == len(packed) - 1 and filtered_packed:
                prev_norm = _normalize_for_dedup(filtered_packed[-1][0])
                if norm in prev_norm:
                    trailing_subsets_removed += 1
                    continue
            filtered_packed.append((text, tok_count, ctype))

        for text, tok_count, ctype in filtered_packed:
            norm = _normalize_for_dedup(text)
            if norm in seen_normalized:
                duplicates_removed += 1
                continue
            seen_normalized.add(norm)

            total_with_special = _count_total_tokens(tok, text)
            if total_with_special > constraints["max_seq_length"]:
                raise RuntimeError(
                    f"Chunk invariant violated: {total_with_special} tokens > {constraints['max_seq_length']}"
                )
            max_total_tokens_seen = max(max_total_tokens_seen, total_with_special)

            all_chunks.append(
                {
                    "id": f"{document_id}_chunk_{chunk_counter}",
                    "chunk_id": chunk_counter,
                    "document_id": document_id,
                    "source_file": pdf_filename,
                    "doc_sha256": doc_sha256,
                    "index_version": INDEX_VERSION,
                    "model_name": MODEL_NAME,
                    "max_seq_length": constraints["max_seq_length"],
                    "section_title": sec["title"],
                    "page": sec["page"],
                    "content": text,
                    "tokens": tok_count,
                    "chunk_type": ctype,
                }
            )
            chunk_counter += 1

    if not all_chunks:
        raise PDFProcessingError(f"No valid text chunks could be extracted from '{pdf_filename}'.")

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    stats = {
        "document_id": document_id,
        "source_file": pdf_filename,
        "doc_sha256": doc_sha256,
        "index_version": INDEX_VERSION,
        "model_name": MODEL_NAME,
        "max_seq_length": constraints["max_seq_length"],
        "max_chunk_tokens_config": validated_max,
        "overlap_tokens_config": validated_overlap,
        "page_count": page_count,
        "chunk_count": len(all_chunks),
        "max_total_tokens_seen": max_total_tokens_seen,
        "duplicates_removed": duplicates_removed,
        "trailing_subsets_removed": trailing_subsets_removed,
        "chunk_ms": elapsed_ms,
    }
    return all_chunks, stats


def write_chunks_jsonl(chunks: list[dict[str, Any]], output_path: str) -> None:
    """Atomically write chunk records as UTF-8 JSONL."""
    parent = os.path.dirname(os.path.abspath(output_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{output_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for chunk in chunks:
            f.write(json.dumps(chunk, ensure_ascii=False) + "\n")
    os.replace(tmp_path, output_path)


def process_pdf(
    pdf_path: str,
    output_path: str,
    tokenizer=None,
    model_path: str | None = None,
    max_tokens: int = DEFAULT_MAX_CHUNK_TOKENS,
    overlap_tokens: int = DEFAULT_OVERLAP_TOKENS,
) -> dict[str, Any]:
    """Process a PDF and persist validated JSONL chunks."""
    chunks, stats = chunk_pdf_to_records(
        pdf_path=pdf_path,
        tokenizer=tokenizer,
        model_path=model_path,
        max_tokens=max_tokens,
        overlap_tokens=overlap_tokens,
    )
    write_chunks_jsonl(chunks, output_path)
    stats["output_path"] = output_path
    return stats


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline structure-aware PDF chunker using MiniLM's native tokenizer."
    )
    parser.add_argument("pdf_path", help="Path to the input PDF file.")
    parser.add_argument("output_jsonl", help="Path to write output JSONL chunks.")
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_CHUNK_TOKENS)
    parser.add_argument("--overlap-tokens", type=int, default=DEFAULT_OVERLAP_TOKENS)
    return parser


def main() -> None:
    parser = _build_arg_parser()
    args = parser.parse_args()
    try:
        stats = process_pdf(
            pdf_path=args.pdf_path,
            output_path=args.output_jsonl,
            max_tokens=args.max_tokens,
            overlap_tokens=args.overlap_tokens,
        )
        print(json.dumps(stats, ensure_ascii=False))
    except (ModelConfigError, PDFProcessingError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(json.dumps({"error": f"Unexpected chunking error: {exc}"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

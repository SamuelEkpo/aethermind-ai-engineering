"""
code_intelligence — repository indexing and retrieval over a codebase.

Implemented:
    - chunker.py      line-addressed, overlapping chunks
    - code_tokens.py  identifier-aware tokenizer (snake_case / camelCase)
    - bm25.py         dependency-free BM25 ranking
    - index.py        RepoIndex: scan, chunk, search, save/load. Files with
                      detected secrets are never indexed.
    - parsers.py      Tree-sitter symbol/import extraction (Python,
                      JavaScript, TypeScript) — fail-soft per file.
    - architecture.py Architecture Intelligence scan: dependency graph
                      with confirmed/inferred edges, module coupling and
                      circular-dependency detection, incremental over the
                      previous snapshot's content hashes.

Planned (roadmap Phase 7): embedding-based (FAISS) retrieval alongside BM25.
"""

from .architecture import EdgeFact, FileRecord, ScanOutcome, scan_repository
from .bm25 import BM25Index
from .chunker import Chunk, chunk_text
from .code_tokens import split_identifier, tokenize
from .index import DEFAULT_EXTENSIONS, IndexStats, RepoIndex, SearchHit
from .parsers import FileFacts, ImportFact, SymbolFact, parse_source

__all__ = [
    "DEFAULT_EXTENSIONS",
    "BM25Index",
    "Chunk",
    "EdgeFact",
    "FileFacts",
    "FileRecord",
    "ImportFact",
    "IndexStats",
    "RepoIndex",
    "ScanOutcome",
    "SearchHit",
    "SymbolFact",
    "chunk_text",
    "parse_source",
    "scan_repository",
    "split_identifier",
    "tokenize",
]

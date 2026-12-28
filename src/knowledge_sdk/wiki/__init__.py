"""LLM Wiki Knowledge Compilation Engine for KnowledgeOS SDK.

Implements Karpathy-style compiled knowledge operations (Ingest Compile,
Directory-Aware Grounded Query, Query Compounding Archive, and Space Lint)
directly on top of KnowledgeOS SDK's tenant-isolated SidecarStore, ACL engine,
and versioned document authority. Zero third-party runtime dependencies.
"""
from __future__ import annotations

from .compiler import (
    SpaceWikiCompiler,
    WikiCompileResult,
    WikiLlmProvider,
    clean_evidence_text,
)
from .lint import SpaceWikiLintEngine
from .store import (
    SpaceWikiStore,
    WikiCrossLink,
    WikiEntry,
    WikiLintIssue,
    WikiLintReport,
    WikiLogEntry,
)

__all__ = [
    'SpaceWikiStore',
    'SpaceWikiCompiler',
    'SpaceWikiLintEngine',
    'WikiLlmProvider',
    'WikiCompileResult',
    'WikiEntry',
    'WikiCrossLink',
    'WikiLintIssue',
    'WikiLintReport',
    'WikiLogEntry',
    'clean_evidence_text',
]

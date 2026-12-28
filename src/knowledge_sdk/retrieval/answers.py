"""Generators receive authorized evidence only. No SDK-owned network calls."""
from __future__ import annotations
from typing import List, Optional, Protocol
from ..contracts.models import Actor, SearchHit, KnowledgeScope, GeneratedAnswer
from ..wiki.compiler import WikiLlmProvider, clean_evidence_text, parse_json_object


class AnswerGenerator(Protocol):
    def generate(self, question: str, evidence_hits: List[SearchHit], scope: KnowledgeScope,
                 actor: Actor) -> GeneratedAnswer: ...


class ExtractiveAnswerGenerator:
    """Deterministic evidence-only baseline: does not claim generative inference."""
    def generate(self, question: str, evidence_hits: List[SearchHit], scope: KnowledgeScope,
                 actor: Actor) -> GeneratedAnswer:
        return GeneratedAnswer("\n\n".join(f"[{i}] {hit.excerpt}" for i, hit in enumerate(evidence_hits, 1)), False)


class DirectoryAwareLlmAnswerGenerator:
    """Directory-aware (`index.md`) + evidence-grounded LLM generator.

    Receives ONLY post-ACL-check, post-redaction `evidence_hits` from `ask()`.
    Falls back cleanly to `ExtractiveAnswerGenerator` when `llm_provider` is absent
    or fails, preserving zero-hallucination guarantees.
    """

    def __init__(
        self,
        llm_provider: Optional[WikiLlmProvider] = None,
        *,
        directory_summary: str = "",
    ) -> None:
        self.llm_provider = llm_provider
        self.directory_summary = directory_summary.strip()

    def generate(
        self,
        question: str,
        evidence_hits: List[SearchHit],
        scope: KnowledgeScope,
        actor: Actor,
    ) -> GeneratedAnswer:
        if not evidence_hits:
            return GeneratedAnswer("", False)
        if self.llm_provider is None:
            return ExtractiveAnswerGenerator().generate(question, evidence_hits, scope, actor)

        cite_block = "\n\n".join(
            f"[{i}] 《{hit.title}》：\n{clean_evidence_text(hit.excerpt)[:320]}"
            for i, hit in enumerate(evidence_hits, 1)
        )
        prompt = "\n".join(
            part
            for part in (
                "你是严谨的企业知识查证助手。请严格只依据下方已授权原文片段回答问题，绝不可编造未出现的信息。",
                '输出严格 JSON：{"answerText":"清晰结论(<=220字，使用[1][2]标注出处)"}',
                f"【问题】{question}",
                f"【空间目录摘要】\n{self.directory_summary[:1200]}" if self.directory_summary else "",
                f"【已授权原文依据】\n{cite_block}",
            )
            if part
        )
        try:
            raw = self.llm_provider.complete(prompt, max_tokens=480)
        except Exception:
            raw = None
        parsed = parse_json_object(raw or "") if raw else None
        if parsed and isinstance(parsed.get("answerText"), str) and parsed["answerText"].strip():
            return GeneratedAnswer(parsed["answerText"].strip(), True)
        return ExtractiveAnswerGenerator().generate(question, evidence_hits, scope, actor)

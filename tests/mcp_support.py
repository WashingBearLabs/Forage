"""Shared MCP test support: the ``perform_*`` state slice and a stock result."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.datastructures import State

import retrieval_app
from model_fetcher import ModelMetrics
from models import (
    RetrievedContent,
    Stage2Verdict,
    Stage3Verdict,
    TrustTier,
)
from pipeline.extraction_limits import extraction_settings_from_config
from pipeline.policy_core import OperatorPolicy
from pipeline.retrieve_limits import RetrieveSettings
from pipeline.search_targets import SearchTargets
from pipeline.stage3_promptguard import PromptGuardSettings
from promptguard.classifier import PromptGuardClassifier
from retrieval_app import (
    ExtractionAdmissionController,
    ExtractionMetrics,
    RetrieveMetrics,
    SearchMetrics,
)
from tests.fakes import FakeContentCache


def make_tool_state() -> State:
    """The slice of ``app.state`` the two ``perform_*`` functions read."""
    st = State()
    st.classifier = PromptGuardClassifier()
    st.cache = FakeContentCache()
    config: dict[str, Any] = {}
    st.config = config
    st.retrieve_settings = RetrieveSettings()
    st.search_targets = SearchTargets()
    st.promptguard_threshold_default = 0.85
    st.operator_policy = OperatorPolicy()
    st.promptguard_settings = PromptGuardSettings()
    st.policy_domain_entries_max_bytes = 65536
    st.search_metrics = SearchMetrics()
    st.retrieve_metrics = RetrieveMetrics()
    st.policy_metrics = retrieval_app.PolicyMetrics()
    st.model_metrics = ModelMetrics()
    extraction = extraction_settings_from_config(config)
    st.extraction_settings = extraction
    st.extraction_metrics = ExtractionMetrics()
    st.classification_semaphore = asyncio.Semaphore(1)
    st.retrieve_admission = ExtractionAdmissionController.from_retrieve_settings(
        RetrieveSettings(), st.retrieve_metrics
    )
    return st


def make_content(**extra: Any) -> RetrievedContent:
    fields: dict[str, Any] = {
        "request_id": "req-fixed",
        "source_url": "https://example.com/a",
        "final_url": "https://example.com/a",
        "cache_hit": False,
        "title": "Example",
        "body": "Hello",
        "word_count": 1,
        "content_type": "html",
        "trust_score": 0.7,
        "trust_tier": TrustTier.STANDARD,
        "stage2_verdict": Stage2Verdict.CLEAN,
        "stage3_verdict": Stage3Verdict.SAFE,
        "promptguard_state": "scanned",
        "domain": "example.com",
    }
    return RetrievedContent(
        **{**fields, **extra},
    )

# -*- coding: utf-8 -*-
"""Service layer for the AgentScope app."""
from ._agent_asset_store import AgentAssetStore
from ._attachment_store import AttachmentStore
from ._channel import ChannelService
from ._chat import ChatService
from ._embedding import get_embedding_model
from ._fixed_mcp_catalog import FixedMCPCatalog, FixedMCPEntry
from ._fixed_skill_catalog import FixedSkillCatalog, FixedSkillEntry
from ._knowledge_base import KnowledgeBaseService
from ._model import get_model
from ._projectors import RecursiveHitlProjector
from ._session import SessionService
from ._session_mcporter import SessionMcporter
from ._session_offloader import SessionOffloader
from ._session_projection import SessionProjection
from ._skill_library import SkillLibraryService
from ._skill_reranker import (
    CrossEncoderSkillReranker,
    DashScopeSkillReranker,
    LlamaServeSkillReranker,
    SkillRerankerBase,
)
from ._toolkit import get_toolkit
from ._tts_model import get_tts_model

__all__ = [
    "AgentAssetStore",
    "AttachmentStore",
    "ChannelService",
    "CrossEncoderSkillReranker",
    "ChatService",
    "DashScopeSkillReranker",
    "FixedMCPCatalog",
    "FixedMCPEntry",
    "FixedSkillCatalog",
    "FixedSkillEntry",
    "LlamaServeSkillReranker",
    "SessionService",
    "KnowledgeBaseService",
    "RecursiveHitlProjector",
    "SessionMcporter",
    "SessionOffloader",
    "SkillLibraryService",
    "SkillRerankerBase",
    "SessionProjection",
    "get_embedding_model",
    "get_model",
    "get_tts_model",
    "get_toolkit",
]

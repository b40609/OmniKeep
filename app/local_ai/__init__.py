"""OmniKeep Local AI Runtime (LAR) & Hybrid 3D Intelligent Router (`app/local_ai/`).

Zero-schema-change autonomy layer sitting between business logic and LLM/Embedding/STT calls.
Disable globally with `OMNIKEEP_LOCAL_AI=off`; isolate in tests with `OMNIKEEP_TESTING=1`.
"""
from app.local_ai.config import (
    INSTANCE_HEADER,
    INSTANCE_NONCE,
    ProbeDisabledInTests,
    RuntimeConfig,
    is_enabled,
    is_testing,
    runtime_config,
)

__all__ = [
    "INSTANCE_HEADER",
    "INSTANCE_NONCE",
    "ProbeDisabledInTests",
    "RuntimeConfig",
    "is_enabled",
    "is_testing",
    "runtime_config",
]

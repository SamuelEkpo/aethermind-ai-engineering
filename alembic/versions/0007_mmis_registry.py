"""MMIS-002 registry shape (Batch M-A, MT2): operative status, context
window, pricing and version columns on ``models``; legacy capability
JSON migrated to the MMIS-002 boolean shape; representative models for
the four approved providers seeded as ``unavailable``.

The four provider rows are CATALOGUE PLACEHOLDERS ONLY. No adapter
exists for them yet (MT4–MT6, each gated on Samuel's per-provider
key/spend approval), so they are seeded disabled + unavailable and can
never be selected. Their capability flags are provisional — taken from
each provider's public flagship documentation at seed time and to be
VERIFIED at adapter time before any row is flipped to active; context
windows and pricing are deliberately left NULL rather than guessed.

Frozen static DDL in the style of 0005/0006. Downgrade reverses
exactly these additions (including restoring the legacy capability
shape on the two 0004 rows).

Revision ID: 0007
Revises: 0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CAPS_TEXT_ONLY = (
    '{"text": true, "vision": false, "toolCalling": false,'
    ' "structuredOutput": false, "streaming": false}'
)
_CAPS_TEXT_TOOLS = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)
_CAPS_FLAGSHIP = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)
_CAPS_FLAGSHIP_NO_STRUCTURED = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)

# (id, provider, model_id, display_name, capabilities_json) — all seeded
# enabled=0, status='unavailable', is_default=0, context/pricing/version NULL.
_PROVIDER_ROWS = [
    (
        "00000000-0000-4000-8000-000000000003",
        "openai",
        "gpt-4o",
        "GPT-4o (OpenAI — adapter pending, verify at adapter time)",
        _CAPS_FLAGSHIP,
    ),
    (
        "00000000-0000-4000-8000-000000000004",
        "anthropic",
        "claude-sonnet-4-5",
        "Claude Sonnet 4.5 (Anthropic — adapter pending, verify at adapter time)",
        _CAPS_FLAGSHIP,
    ),
    (
        "00000000-0000-4000-8000-000000000005",
        "google",
        "gemini-2.5-pro",
        "Gemini 2.5 Pro (Google — adapter pending, verify at adapter time)",
        _CAPS_FLAGSHIP,
    ),
    (
        "00000000-0000-4000-8000-000000000006",
        "xai",
        "grok-4",
        "Grok 4 (xAI — adapter pending, verify at adapter time)",
        _CAPS_FLAGSHIP_NO_STRUCTURED,
    ),
]

_NOW = "2026-12-09T00:00:00+00:00"

_UP_DDL = [
    "ALTER TABLE models ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'active'",
    "ALTER TABLE models ADD COLUMN context_window INTEGER",
    "ALTER TABLE models ADD COLUMN pricing_json TEXT",
    "ALTER TABLE models ADD COLUMN version VARCHAR(64)",
    # Status is derived from the legacy flag at migration time; after
    # this, ``status`` is the operative field (eligibility also still
    # honours ``enabled`` — see apps/api/core/model_registry.py).
    "UPDATE models SET status = 'disabled' WHERE enabled = 0",
    # Legacy task_types capability shape -> MMIS-002 booleans. The local
    # research model is text-only; the OpenRouter free model gains
    # toolCalling because the adapter translates tool definitions on
    # the chat-completions wire (structuredOutput stays unclaimed —
    # unverified for this model).
    "UPDATE models SET capabilities_json = '" + _CAPS_TEXT_ONLY + "' "
    "WHERE provider = 'local' AND model_id = 'aethermind-custom-transformer'",
    "UPDATE models SET capabilities_json = '" + _CAPS_TEXT_TOOLS + "' "
    "WHERE provider = 'openrouter' AND model_id = 'nvidia/nemotron-3-ultra-550b-a55b:free'",
]

_DOWN_DDL = [
    'UPDATE models SET capabilities_json = \'{"task_types": ["generate"]}\' '
    "WHERE provider = 'local' AND model_id = 'aethermind-custom-transformer'",
    "UPDATE models SET capabilities_json = "
    '\'{"task_types": ["generate", "planning", "patch_proposal"]}\' '
    "WHERE provider = 'openrouter' AND model_id = 'nvidia/nemotron-3-ultra-550b-a55b:free'",
    "ALTER TABLE models DROP COLUMN version",
    "ALTER TABLE models DROP COLUMN pricing_json",
    "ALTER TABLE models DROP COLUMN context_window",
    "ALTER TABLE models DROP COLUMN status",
]


def _models_table() -> sa.TableClause:
    return sa.table(
        "models",
        sa.column("id", sa.String),
        sa.column("provider", sa.String),
        sa.column("model_id", sa.String),
        sa.column("display_name", sa.String),
        sa.column("capabilities_json", sa.Text),
        sa.column("is_default", sa.Integer),
        sa.column("enabled", sa.Integer),
        sa.column("status", sa.String),
        sa.column("context_window", sa.Integer),
        sa.column("pricing_json", sa.Text),
        sa.column("version", sa.String),
        sa.column("created_at", sa.String),
        sa.column("updated_at", sa.String),
    )


def upgrade() -> None:
    for statement in _UP_DDL:
        op.execute(statement)
    models = _models_table()
    conn = op.get_bind()
    for row_id, provider, model_id, display_name, capabilities_json in _PROVIDER_ROWS:
        existing = conn.execute(
            sa.select(models.c.id).where(
                models.c.provider == provider, models.c.model_id == model_id
            )
        ).first()
        if existing is None:
            conn.execute(
                models.insert().values(
                    id=row_id,
                    provider=provider,
                    model_id=model_id,
                    display_name=display_name,
                    capabilities_json=capabilities_json,
                    is_default=0,
                    enabled=0,
                    status="unavailable",
                    context_window=None,
                    pricing_json=None,
                    version=None,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )


def downgrade() -> None:
    models = _models_table()
    conn = op.get_bind()
    for _row_id, provider, model_id, _display_name, _caps in _PROVIDER_ROWS:
        conn.execute(
            models.delete().where(models.c.provider == provider, models.c.model_id == model_id)
        )
    for statement in _DOWN_DDL:
        op.execute(statement)

"""Groq free-plan catalogue + more OpenRouter free models (MMIS-003).

Samuel's instruction (2026-12-09): "implement the available free
ones". Two catalogue additions, both $0:

**Groq rows** — the Groq adapter (``packages/model_router/groq.py``)
landed, so the three free-plan chat models are recorded with facts
verified against Groq's official documentation
(console.groq.com/docs/models + the free-plan rate-limit table) on
2026-12-09: 131,072-token context windows; free plan limits of
30 requests/minute, 1,000 requests/day and 200,000 tokens/day per
model; $0 on the free plan (paid Developer-plan rates exist but are
not this deployment's terms, so only the verified $0 fact and the
limits are recorded). The Llama chat models are deliberately absent:
Groq removed them from the free plan in August 2026. Rows stay
``enabled = 0`` / ``status = 'unavailable'`` in the data — the
adapter exists only when ``GROQ_API_KEY`` is configured, and
availability is resolved in the registry/routing layer (the 0007 /
0008 pattern), never claimed by the catalogue alone. Capability
flags describe what the adapter can use: ``streaming`` stays false
(the adapter does not implement it) and ``vision`` stays false (the
gateway contract carries text only).

**OpenRouter rows** — five additional models whose prompt AND
completion pricing is $0 in OpenRouter's public models list
(https://openrouter.ai/api/v1/models, fetched 2026-12-09), selected
for software-engineering work (coding/agent strength, tool support);
context windows and capability inputs are taken from that same live
list. The famous DeepSeek / Qwen-Coder / Llama ``:free`` variants do
NOT appear in the live list at fetch time, so they are not registered
from memory. These rows are seeded ``enabled = 1`` /
``status = 'active'`` — the operative state, matching the existing
Nemotron row — because the OpenRouter adapter is configured by the
existing environment slot, not by a per-adapter key: they are
selectable alternatives the moment this migration lands. The
Nemotron free model remains the OpenRouter default (``is_default``
is untouched). Capability flags follow the live list's
``supported_parameters`` / modalities, bounded by what the adapter
can carry: ``structuredOutput`` is claimed only where the list names
``structured_outputs``; ``vision`` records the model's documented
image input (the gateway still carries text only today).

Downgrade deletes exactly these eight rows.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CAPS_GROQ_GPT_OSS = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)
_CAPS_GROQ_QWEN = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)
_CAPS_OR_VISION_STRUCTURED = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)
_CAPS_OR_TOOLS = (
    '{"text": true, "vision": false, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)
_CAPS_OR_VISION_TOOLS = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": false, "streaming": false}'
)

_PRICING_GROQ_FREE_PLAN = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "limits": {"requests_per_minute": 30, "requests_per_day": 1000,'
    ' "tokens_per_day": 200000},'
    ' "note": "Groq free plan: $0 within 30 RPM / 1,000 requests/day /'
    ' 200K tokens/day per model (verified at console.groq.com/docs, 2026-12-09)"}'
)

_PRICING_OPENROUTER_FREE = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "note": "OpenRouter public models list: prompt and completion'
    ' priced $0 (fetched 2026-12-09)"}'
)

_GROQ_CONTEXT_WINDOW = 131_072

# (id, model_id, display_name, capabilities_json)
_GROQ_ROWS = [
    (
        "00000000-0000-4000-8000-000000000009",
        "openai/gpt-oss-120b",
        "GPT-OSS 120B (OpenAI via Groq — free plan, verified 2026-12-09)",
        _CAPS_GROQ_GPT_OSS,
    ),
    (
        "00000000-0000-4000-8000-000000000010",
        "openai/gpt-oss-20b",
        "GPT-OSS 20B (OpenAI via Groq — free plan, verified 2026-12-09)",
        _CAPS_GROQ_GPT_OSS,
    ),
    (
        "00000000-0000-4000-8000-000000000011",
        "qwen/qwen3.8-27b",
        "Qwen 3.8 27B (Alibaba via Groq — free plan, preview model, verified 2026-12-09)",
        _CAPS_GROQ_QWEN,
    ),
]

# (id, model_id, display_name, capabilities_json, context_window)
_OPENROUTER_ROWS = [
    (
        "00000000-0000-4000-8000-000000000012",
        "meta/muse-ember-1.1:free",
        "Muse Ember 1.1 (Meta via OpenRouter — free, live list 2026-12-09)",
        _CAPS_OR_VISION_STRUCTURED,
        1_048_576,
    ),
    (
        "00000000-0000-4000-8000-000000000013",
        "particle-ai/particle-1:free",
        "Particle-1 (Particle AI via OpenRouter — free, live list 2026-12-09)",
        _CAPS_OR_VISION_STRUCTURED,
        1_048_576,
    ),
    (
        "00000000-0000-4000-8000-000000000014",
        "recursive/flint-v1.1:free",
        "Flint 1.1 (Recursive via OpenRouter — free, live list 2026-12-09)",
        _CAPS_OR_TOOLS,
        262_144,
    ),
    (
        "00000000-0000-4000-8000-000000000015",
        "nvidia/nemotron-3.5-lightning:free",
        "Nemotron 3.5 Lightning (NVIDIA via OpenRouter — free, live list 2026-12-09)",
        _CAPS_OR_TOOLS,
        1_000_000,
    ),
    (
        "00000000-0000-4000-8000-000000000016",
        "google/gemma-4-31b-it:free",
        "Gemma 4 31B IT (Google via OpenRouter — free, live list 2026-12-09)",
        _CAPS_OR_VISION_TOOLS,
        262_144,
    ),
]

_NOW = "2026-12-09T00:00:00+00:00"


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


def _insert_if_absent(conn: sa.Connection, models: sa.TableClause, **values: object) -> None:
    existing = conn.execute(
        sa.select(models.c.id).where(
            models.c.provider == values["provider"], models.c.model_id == values["model_id"]
        )
    ).first()
    if existing is None:
        conn.execute(models.insert().values(**values))


def upgrade() -> None:
    models = _models_table()
    conn = op.get_bind()
    for row_id, model_id, display_name, capabilities_json in _GROQ_ROWS:
        _insert_if_absent(
            conn,
            models,
            id=row_id,
            provider="groq",
            model_id=model_id,
            display_name=display_name,
            capabilities_json=capabilities_json,
            is_default=0,
            enabled=0,
            status="unavailable",
            context_window=_GROQ_CONTEXT_WINDOW,
            pricing_json=_PRICING_GROQ_FREE_PLAN,
            version=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    for row_id, model_id, display_name, capabilities_json, context_window in _OPENROUTER_ROWS:
        _insert_if_absent(
            conn,
            models,
            id=row_id,
            provider="openrouter",
            model_id=model_id,
            display_name=display_name,
            capabilities_json=capabilities_json,
            is_default=0,
            enabled=1,
            status="active",
            context_window=context_window,
            pricing_json=_PRICING_OPENROUTER_FREE,
            version=None,
            created_at=_NOW,
            updated_at=_NOW,
        )


def downgrade() -> None:
    models = _models_table()
    conn = op.get_bind()
    for _row_id, model_id, _name, _caps in _GROQ_ROWS:
        conn.execute(
            models.delete().where(models.c.provider == "groq", models.c.model_id == model_id)
        )
    for _row_id, model_id, _name, _caps, _ctx in _OPENROUTER_ROWS:
        conn.execute(
            models.delete().where(models.c.provider == "openrouter", models.c.model_id == model_id)
        )

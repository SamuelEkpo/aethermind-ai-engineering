"""Gemini direct adapter catalogue facts (MT6, MMIS-003 Gemini half).

The Gemini adapter (``packages/model_router/gemini.py``) landed, so the
``google`` catalogue rows seeded as placeholders by 0007 are replaced
with facts verified against Google's official documentation
(ai.google.dev/gemini-api/docs/models and the per-model pages) on
2026-12-09:

* ``gemini-3.8-flash`` and ``gemini-3.5-flash-lite`` are the current
  Stable free-tier text models: a Free Tier column of "Free of charge"
  for input and output, and a 1,048,576-token input limit each. They
  are also the documented replacements Google auto-routes the
  deprecated ``gemini-2.5-pro`` / ``gemini-2.5-flash`` names to.
* The seeded ``gemini-2.5-pro`` row gains its verified context window
  and free-tier pricing; its display name records the deprecation
  routing so nobody mistakes the row for a currently selectable model.

Rows stay ``enabled = 0`` / ``status = 'unavailable'`` in the data:
availability is a runtime fact (the adapter exists only when
``GEMINI_API_KEY`` is configured) resolved in the registry/routing
layer, never a claim the catalogue makes on its own. Capability flags
describe what AetherMind's adapter can use — ``streaming`` stays false
because the adapter does not implement it.

Downgrade deletes the two new rows and restores the 0007 placeholder
state of the ``gemini-2.5-pro`` row.

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CAPS_ADAPTER = (
    '{"text": true, "vision": true, "toolCalling": true,'
    ' "structuredOutput": true, "streaming": false}'
)

# Free of charge within free-tier rate limits on the AI Studio key;
# paid-tier rates exist but are not this deployment's terms, so only
# the verified $0 fact is recorded.
_PRICING_FREE_TIER = (
    '{"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0, "tier": "free",'
    ' "note": "Free of charge within free-tier rate limits'
    ' (verified at ai.google.dev, 2026-12-09)"}'
)

_CONTEXT_WINDOW = 1_048_576

# (id, model_id, display_name)
_NEW_ROWS = [
    (
        "00000000-0000-4000-8000-000000000007",
        "gemini-3.8-flash",
        "Gemini 3.8 Flash (Google — free tier, verified 2026-12-09)",
    ),
    (
        "00000000-0000-4000-8000-000000000008",
        "gemini-3.5-flash-lite",
        "Gemini 3.5 Flash-Lite (Google — free tier, verified 2026-12-09)",
    ),
]

_PRO_DISPLAY_NAME = (
    "Gemini 2.5 Pro (Google — deprecated; API requests auto-route to gemini-3.8-flash)"
)
_PRO_PLACEHOLDER_NAME = "Gemini 2.5 Pro (Google — adapter pending, verify at adapter time)"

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


def upgrade() -> None:
    models = _models_table()
    conn = op.get_bind()
    for row_id, model_id, display_name in _NEW_ROWS:
        existing = conn.execute(
            sa.select(models.c.id).where(
                models.c.provider == "google", models.c.model_id == model_id
            )
        ).first()
        if existing is None:
            conn.execute(
                models.insert().values(
                    id=row_id,
                    provider="google",
                    model_id=model_id,
                    display_name=display_name,
                    capabilities_json=_CAPS_ADAPTER,
                    is_default=0,
                    enabled=0,
                    status="unavailable",
                    context_window=_CONTEXT_WINDOW,
                    pricing_json=_PRICING_FREE_TIER,
                    version=None,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
    conn.execute(
        models.update()
        .where(models.c.provider == "google", models.c.model_id == "gemini-2.5-pro")
        .values(
            display_name=_PRO_DISPLAY_NAME,
            capabilities_json=_CAPS_ADAPTER,
            context_window=_CONTEXT_WINDOW,
            pricing_json=_PRICING_FREE_TIER,
            updated_at=_NOW,
        )
    )


def downgrade() -> None:
    models = _models_table()
    conn = op.get_bind()
    for _row_id, model_id, _display_name in _NEW_ROWS:
        conn.execute(
            models.delete().where(models.c.provider == "google", models.c.model_id == model_id)
        )
    conn.execute(
        models.update()
        .where(models.c.provider == "google", models.c.model_id == "gemini-2.5-pro")
        .values(
            display_name=_PRO_PLACEHOLDER_NAME,
            context_window=None,
            pricing_json=None,
            updated_at=_NOW,
        )
    )

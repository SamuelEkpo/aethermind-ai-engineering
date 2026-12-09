"""Seed the models mirror from the current router configuration.

Data migration (Technical Spec V3 §4.3): inserts the model catalogue
rows mirroring what packages/model_router + apps/api/core/routing
expose today — the local research backend and the OpenRouter free
model (the configured default for agent work, D5). Idempotent upsert
by (provider, model_id). No credentials are stored — ever.

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODELS = [
    {
        "id": "00000000-0000-4000-8000-000000000001",
        "provider": "local",
        "model_id": "aethermind-custom-transformer",
        "display_name": "AetherMind custom Transformer (research)",
        "capabilities_json": '{"task_types": ["generate"]}',
        "is_default": 0,
        "enabled": 1,
    },
    {
        "id": "00000000-0000-4000-8000-000000000002",
        "provider": "openrouter",
        "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "display_name": "Nemotron 3 Ultra (free, via OpenRouter)",
        "capabilities_json": '{"task_types": ["generate", "planning", "patch_proposal"]}',
        "is_default": 1,
        "enabled": 1,
    },
]

_NOW = "2026-12-09T00:00:00+00:00"


def upgrade() -> None:
    models = sa.table(
        "models",
        sa.column("id", sa.String),
        sa.column("provider", sa.String),
        sa.column("model_id", sa.String),
        sa.column("display_name", sa.String),
        sa.column("capabilities_json", sa.Text),
        sa.column("is_default", sa.Integer),
        sa.column("enabled", sa.Integer),
        sa.column("created_at", sa.String),
        sa.column("updated_at", sa.String),
    )
    conn = op.get_bind()
    for row in _MODELS:
        existing = conn.execute(
            sa.select(models.c.id).where(
                models.c.provider == row["provider"], models.c.model_id == row["model_id"]
            )
        ).first()
        if existing is None:
            conn.execute(
                models.insert().values(**row, created_at=_NOW, updated_at=_NOW)
            )


def downgrade() -> None:
    conn = op.get_bind()
    models = sa.table("models", sa.column("provider", sa.String), sa.column("model_id", sa.String))
    for row in _MODELS:
        conn.execute(
            models.delete().where(
                models.c.provider == row["provider"], models.c.model_id == row["model_id"]
            )
        )

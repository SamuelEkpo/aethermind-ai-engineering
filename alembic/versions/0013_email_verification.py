"""Email verification at login + emailed password recovery (v1 launch).

Two schema additions:

- ``users.email_verified`` — with ``DEFAULT 1`` as the
  GRANDFATHERING mechanism: the ALTER backfills every pre-existing
  row as verified in the same statement, so no existing account is
  ever gated by the new login check. Only registrations created
  while the email provider (Brevo) is configured are inserted with
  0 and must verify before login.
- ``email_verification_tokens`` — same shape as the existing
  ``password_reset_tokens`` substrate (SHA-256 hash only, single-use
  via ``used_at``, expiry): one coherent token machinery, two
  purposes, two tables so a token of one kind can never be spent as
  the other.

Frozen static DDL in the style of 0002/0005/0006/0010–0012.
Downgrade reverses exactly this addition. Production runs
PERSISTENCE_DDL_MODE=ensure, where the column is added by
``_ensure_email_verified_column`` (same DEFAULT 1 backfill) and the
table by the shared-metadata ``create_all`` path in
``apps/api/core/persistence.py``; this migration serves the
migration regime.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    "ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1",
    "CREATE TABLE email_verification_tokens (\n\ttoken_hash VARCHAR(64) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\texpires_at VARCHAR(40) NOT NULL, \n\tused_at VARCHAR(40), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (token_hash)\n)",
]

_DOWN = [
    "DROP TABLE email_verification_tokens",
    "ALTER TABLE users DROP COLUMN email_verified",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)

"""SDK & Plugin Ecosystem registrations (Rev 2.0 Capability 10, T14).

Two tables: ``plugin_registrations`` — one row per plugin an owner
has registered, carrying the full declared manifest as JSON and its
lifecycle status (active | disabled); and ``plugin_permissions`` —
one row per capability the manifest declares, with the declared
permission level (P0–P3) and whether it is granted. A plugin can
only ever invoke capabilities that exist as granted rows here:
undeclared capabilities are refused by construction.

Frozen static DDL in the style of 0002/0005/0006/0010–0014.
Downgrade reverses exactly this addition. Production runs
PERSISTENCE_DDL_MODE=ensure, where these tables are created by the
shared-metadata ``create_all`` path (registered on persistence's
metadata in ``apps/api/core/task_store.py``); this migration serves
the migration regime.

Revision ID: 0015
Revises: 0014
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    "CREATE TABLE plugin_registrations (\n\tid VARCHAR(36) NOT NULL, \n\towner_user_id VARCHAR(36) NOT NULL, \n\tname VARCHAR(120) NOT NULL, \n\tslug VARCHAR(80) NOT NULL, \n\tversion VARCHAR(32) NOT NULL, \n\tdescription TEXT NOT NULL, \n\tmanifest_json TEXT NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(owner_user_id) REFERENCES users (id)\n)",
    "CREATE INDEX ix_plugin_registrations_owner_user_id ON plugin_registrations (owner_user_id)",
    "CREATE TABLE plugin_permissions (\n\tid VARCHAR(36) NOT NULL, \n\tplugin_id VARCHAR(36) NOT NULL, \n\ttool_name VARCHAR(80) NOT NULL, \n\tpermission VARCHAR(4) NOT NULL, \n\tgranted BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(plugin_id) REFERENCES plugin_registrations (id) ON DELETE CASCADE\n)",
    "CREATE INDEX ix_plugin_permissions_plugin_id ON plugin_permissions (plugin_id)",
]

_DOWN = [
    "DROP TABLE plugin_permissions",
    "DROP TABLE plugin_registrations",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWN:
        op.execute(statement)

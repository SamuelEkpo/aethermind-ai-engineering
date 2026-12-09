"""Baseline: the 12 pre-Phase-1 tables, exactly as defined at 02f4cf6.

Generated from the SQLAlchemy Table definitions in
apps/api/core/persistence.py at the Phase 0 baseline commit and then
frozen as static DDL — this file must never be regenerated from live
code. Existing databases are STAMPED at this revision, not upgraded
(see docs/deployment.md); fresh databases run it for real.

Revision ID: 0001
Revises:
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UP = [
    'CREATE TABLE users (\n\tid VARCHAR(36) NOT NULL, \n\temail VARCHAR(320) NOT NULL, \n\tpassword_hash TEXT NOT NULL, \n\ttier VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tis_active INTEGER NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (email)\n)',
    'CREATE TABLE oauth_identities (\n\tprovider VARCHAR(16) NOT NULL, \n\tsubject VARCHAR(255) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\temail VARCHAR(320) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (provider, subject)\n)',
    'CREATE TABLE user_totp (\n\tuser_id VARCHAR(36) NOT NULL, \n\tsecret VARCHAR(64) NOT NULL, \n\tenabled INTEGER NOT NULL, \n\tlast_step INTEGER NOT NULL, \n\trecovery_hashes TEXT NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (user_id)\n)',
    'CREATE TABLE user_session_state (\n\tuser_id VARCHAR(36) NOT NULL, \n\ttokens_valid_after VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (user_id)\n)',
    'CREATE TABLE password_reset_tokens (\n\ttoken_hash VARCHAR(64) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\texpires_at VARCHAR(40) NOT NULL, \n\tused_at VARCHAR(40), \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (token_hash)\n)',
    'CREATE TABLE user_api_keys (\n\tkey_hash VARCHAR(64) NOT NULL, \n\tkey_id VARCHAR(12) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tlabel VARCHAR(80) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\trevoked_at VARCHAR(40), \n\tPRIMARY KEY (key_hash)\n)',
    'CREATE TABLE api_usage (\n\tcustomer_id VARCHAR(64) NOT NULL, \n\tperiod VARCHAR(7) NOT NULL, \n\tsearches INTEGER NOT NULL, \n\tgenerations INTEGER NOT NULL, \n\tPRIMARY KEY (customer_id, period)\n)',
    'CREATE TABLE customer_repos (\n\tcustomer_id VARCHAR(64) NOT NULL, \n\trepo_id VARCHAR(32) NOT NULL, \n\tgit_url TEXT NOT NULL, \n\tsize_bytes INTEGER NOT NULL, \n\tfiles_indexed INTEGER NOT NULL, \n\tchunks INTEGER NOT NULL, \n\tindex_json TEXT, \n\tsource VARCHAR(16) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (customer_id, repo_id)\n)',
    'CREATE TABLE github_connections (\n\tuser_id VARCHAR(36) NOT NULL, \n\tgithub_login VARCHAR(255) NOT NULL, \n\taccess_token TEXT NOT NULL, \n\tscope VARCHAR(255) NOT NULL, \n\tconnected_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (user_id)\n)',
    'CREATE TABLE agent_push_log (\n\tid VARCHAR(36) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tcustomer_id VARCHAR(64) NOT NULL, \n\trepo_id VARCHAR(32) NOT NULL, \n\trepo_full_name VARCHAR(255) NOT NULL, \n\tbranch VARCHAR(255) NOT NULL, \n\tpr_url TEXT, \n\tstatus VARCHAR(16) NOT NULL, \n\treason TEXT NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (id)\n)',
    'CREATE TABLE payment_transactions (\n\treference VARCHAR(64) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tprovider VARCHAR(24) NOT NULL, \n\t"plan" VARCHAR(16) NOT NULL, \n\tamount_minor INTEGER NOT NULL, \n\tcurrency VARCHAR(8) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tpaid_at VARCHAR(40), \n\tPRIMARY KEY (reference)\n)',
    'CREATE TABLE user_subscriptions (\n\tsubscription_id VARCHAR(64) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tcustomer_id VARCHAR(64) NOT NULL, \n\tprice_id VARCHAR(64) NOT NULL, \n\tproduct_id VARCHAR(64), \n\t"plan" VARCHAR(16) NOT NULL, \n\tstatus VARCHAR(24) NOT NULL, \n\tcurrent_period_start VARCHAR(40), \n\tcurrent_period_end VARCHAR(40), \n\tcancel_at_period_end INTEGER NOT NULL, \n\tlast_event_at VARCHAR(40) NOT NULL, \n\tcreated_at VARCHAR(40) NOT NULL, \n\tupdated_at VARCHAR(40) NOT NULL, \n\tPRIMARY KEY (subscription_id)\n)',
]

_DOWN_TABLES = [
    "user_subscriptions",
    "payment_transactions",
    "agent_push_log",
    "github_connections",
    "customer_repos",
    "api_usage",
    "user_api_keys",
    "password_reset_tokens",
    "user_session_state",
    "user_totp",
    "oauth_identities",
    "users",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    for table in _DOWN_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")

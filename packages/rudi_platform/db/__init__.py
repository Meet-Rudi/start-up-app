"""
MEET_RUDI platform — the platform database (PlanetScale Vitess, MySQL 8; decision #46).

    connect       reading a connection secret, never fetching it
    tenant_guard  TenantBound: the only way application code reaches PlanetScale; refuses,
                  before sending, any statement on a tenant's rows that does not name the
                  tenant (decision #47)
    migrate       finding, checking and applying db/migrations (the one process without the
                  guard: it changes the schema and writes no tenant's rows)
    synthetic     the synthetic testbed tenant and account, which platform-wide reads leave
                  out (decision #57, rule c)
    testbed       database tests on the testbed tenant (rules a and b; import it directly)

Standard library only: the driver (PyMySQL) and boto3 live in the services that connect.
"""

from .connect import ConnectionInfo, parse_secret
from .migrate import (
    Migration,
    MigrationError,
    MigrationFailed,
    Plan,
    apply,
    load,
    plan,
    read_applied,
    server_report,
    split_statements,
)
from .synthetic import (
    SYNTHETIC_ACCOUNT_EMAILS,
    SYNTHETIC_TENANT_SLUGS,
    is_synthetic_account,
    is_synthetic_tenant,
)
from .tenant_guard import (
    RESOLVERS,
    TenantBound,
    UnscopedStatement,
    check_statement,
    resolve,
)

__all__ = [
    "RESOLVERS",
    "SYNTHETIC_ACCOUNT_EMAILS",
    "SYNTHETIC_TENANT_SLUGS",
    "ConnectionInfo",
    "Migration",
    "MigrationError",
    "MigrationFailed",
    "Plan",
    "TenantBound",
    "UnscopedStatement",
    "apply",
    "check_statement",
    "is_synthetic_account",
    "is_synthetic_tenant",
    "load",
    "parse_secret",
    "plan",
    "read_applied",
    "resolve",
    "server_report",
    "split_statements",
]

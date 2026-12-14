"""
MEET_RUDI platform — synthetic tenants and accounts: the rows that are no one's (decision #57).

The production database holds a synthetic tenant, the testbed `rudi-testbed`, and its account
`testbed@meetrudi.invalid`, so database code can be tested on real shapes (rudi_platform.db.testbed).
They serve no one. Rule (c): every read across the platform that lists, counts or totals tenants
or accounts leaves them out: tenant lists, onboarding pipelines, money and utilisation totals,
account lists. A platform job that runs tenant by tenant leaves the testbed out of the list it
starts from. Reading one tenant or account by its id needs no filter.

    in SQL     ... FROM registry_tenants WHERE slug IS NOT NULL AND slug <> %s   (TESTBED_SLUG)
    in Python  [t for t in tenants if not is_synthetic_tenant(t["slug"])]

A test that wants the testbed reads it by its slug. Standard library only, and nothing else
imported, so any reader can import this without the testbed's code.
"""

from __future__ import annotations

TESTBED_SLUG = "rudi-testbed"
TESTBED_EMAIL = "testbed@meetrudi.invalid"  # .invalid can never receive mail (RFC 2606)

SYNTHETIC_TENANT_SLUGS: frozenset[str] = frozenset({TESTBED_SLUG})
SYNTHETIC_ACCOUNT_EMAILS: frozenset[str] = frozenset({TESTBED_EMAIL})


def is_synthetic_tenant(slug: object) -> bool:
    """Whether a tenant (by its slug) is synthetic and stays out of platform-wide reads."""
    return isinstance(slug, str) and slug.strip().lower() in SYNTHETIC_TENANT_SLUGS


def is_synthetic_account(email: object) -> bool:
    """Whether an account (by its e-mail) is synthetic and stays out of platform-wide reads."""
    return isinstance(email, str) and email.strip().lower() in SYNTHETIC_ACCOUNT_EMAILS

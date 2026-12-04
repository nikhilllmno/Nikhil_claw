"""The pure rules of sign-up: emails, slugs, plans, and the policy (Section 17.2)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from sama.orgs import SignupPolicy, plan_of
from sama.orgs.emails import (
    DEFAULT_INTERNAL_EMAILS,
    DISPOSABLE_DOMAINS,
    blocked_domain,
    internal_email_pattern,
    is_internal_email,
    normalize_email,
)
from sama.orgs.plans import FREE, SIGNUP_PLAN, TEAM
from sama.orgs.service import hash_token, slug_from_name


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" Ana@Example.TEST ", "ana@example.test"),
        ("a.b+tag@mail.example.co", "a.b+tag@mail.example.co"),
        ("no-at.example.test", None),
        ("two@@example.test", None),
        ("ana@localhost", None),
        ("ana @example.test", None),
        ("a" * 65 + "@example.test", None),
        ("", None),
    ],
)
def test_an_email_is_normalized_or_refused(value: str, expected: str | None) -> None:
    assert normalize_email(value) == expected


def test_a_blocked_domain_covers_its_subdomains() -> None:
    blocked = {"spam.test"}
    assert blocked_domain("x@spam.test", blocked)
    assert blocked_domain("x@mx.spam.test", blocked)
    assert not blocked_domain("x@notspam.test", blocked)
    assert not blocked_domain("x@test", {"test"})
    assert "mailinator.com" in DISPOSABLE_DOMAINS


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("Acme Labs", "acme-labs"),
        ("  Ünïcode Café!! ", "n-code-caf"),
        ("ab", "org"),
        ("Admin", "org"),
        ("x" * 60, "x" * 40),
    ],
)
def test_a_slug_comes_from_the_name(name: str, slug: str) -> None:
    assert slug_from_name(name) == slug


def test_a_token_hash_has_32_bytes() -> None:
    assert len(hash_token("abc")) == 32
    assert hash_token("abc") != hash_token("abd")


def test_a_new_org_gets_the_free_plan_and_old_orgs_keep_team() -> None:
    assert SIGNUP_PLAN is FREE
    assert plan_of("team") is TEAM
    assert plan_of("free") is FREE
    # An unknown plan gets the smallest caps, not none.
    assert plan_of("gold") is FREE
    assert TEAM.max_members is None
    assert FREE.max_members is not None


def test_the_policy_reads_the_environment() -> None:
    assert SignupPolicy.from_env({}).mode == "invite_only"
    assert SignupPolicy.from_env({"SAMA_SIGNUP": "OPEN"}).mode == "open"
    with pytest.raises(ValueError, match="SAMA_SIGNUP"):
        SignupPolicy.from_env({"SAMA_SIGNUP": "yes"})


# -- internal creators (Section 18.4) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" Team@Acme.TEST ", "team@acme.test"),
        ("qa+*@acme.test", "qa+*@acme.test"),
        ("@Acme.test", "acme.test"),
        ("acme.test", "acme.test"),
        ("*@acme.test", None),
        ("a*b@acme.test", None),
        ("acme", None),
        ("team@", None),
        ("", None),
    ],
)
def test_an_internal_pattern_has_one_of_three_forms(value: str, expected: str | None) -> None:
    assert internal_email_pattern(value) == expected


@pytest.mark.parametrize(
    ("email", "internal"),
    [
        ("team@acme.test", True),
        ("TEAM@acme.test", True),
        ("other@acme.test", False),
        ("qa+run1@acme.test", True),
        ("qa@acme.test", False),
        ("qa+run1@evil.test", False),
        ("anyone@corp.test", True),
        ("anyone@eu.corp.test", True),
        ("anyone@notcorp.test", False),
        ("sama-e2e+2611211530-ab12-owner@example.com", True),
        ("someone@example.com", False),
        ("sama-e2e+x@gmail.com", False),
    ],
)
def test_an_email_matches_the_internal_patterns(email: str, internal: bool) -> None:
    patterns = ("team@acme.test", "qa+*@acme.test", "corp.test", *DEFAULT_INTERNAL_EMAILS)
    assert is_internal_email(email, patterns) is internal


def test_the_default_covers_the_users_of_the_live_e2e_tests() -> None:
    """The e2e tests make each user as ``<EMAIL_PREFIX><run>-<role>@<EMAIL_DOMAIN>``. A change
    of these names must change the default too, or the e2e orgs count as customers."""
    names = (Path(__file__).resolve().parents[2] / "e2e" / "lib" / "names.ts").read_text()
    prefix = re.search(r'EMAIL_PREFIX = "([^"]+)"', names)
    domain = re.search(r'EMAIL_DOMAIN = "([^"]+)"', names)
    assert prefix is not None
    assert domain is not None
    assert f"{prefix[1]}*@{domain[1]}" in DEFAULT_INTERNAL_EMAILS
    assert SignupPolicy().is_internal(f"{prefix[1]}2612041800-ab12-owner@{domain[1]}")


def test_the_policy_reads_the_internal_emails() -> None:
    assert SignupPolicy.from_env({}).internal_emails == DEFAULT_INTERNAL_EMAILS
    policy = SignupPolicy.from_env(
        {"SAMA_INTERNAL_EMAILS": " Team@Acme.test, ,@corp.test,team@acme.test"}
    )
    assert policy.internal_emails == (*DEFAULT_INTERNAL_EMAILS, "team@acme.test", "corp.test")
    assert policy.is_internal("x@corp.test")
    assert not policy.is_internal("x@acme.test")
    with pytest.raises(ValueError, match="SAMA_INTERNAL_EMAILS"):
        SignupPolicy.from_env({"SAMA_INTERNAL_EMAILS": "a*b@acme.test"})

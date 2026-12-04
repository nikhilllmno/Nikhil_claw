"""Starts the API: ``python -m sama.api`` (docs/architecture.md, Section 11.4).

Environment:

- ``SAMA_DATABASE_URL``: the control plane database.
- ``SAMA_SUPABASE_URL``: the Supabase project, for example ``https://abc.supabase.co``. The API
  reads the signing keys of the project from its JWKS.
- ``SAMA_SUPABASE_ANON_KEY``: the public key of the project. The web page uses it to sign in.
- ``SAMA_SUPABASE_JWT_SECRET``: optional. The legacy shared secret (``HS256``) of the project.
- ``SAMA_VAULT_KEY``: optional. It opens the vault, so that the redactor knows the vault values
  (memory text with a secret is refused, Section 8.1).
- ``SAMA_WEB_ORIGINS``: optional. The origins of the web app (``web/``) that may call the API from
  a browser, comma-separated, for example
  ``https://sama-web.vercel.app,http://localhost:3000``. An origin has no path and no ``*``.
  Without it, the API sends no CORS headers.
- ``SAMA_SIGNUP``: optional. ``open`` lets a user with a verified email make an org
  (Section 17.2). The default, ``invite_only``, adds users only with an invite.
- ``SAMA_SIGNUP_BLOCKED_DOMAINS``: optional. More email domains that cannot make an org,
  comma-separated.
- ``SAMA_INTERNAL_EMAILS``: optional. The team and test creators whose new org is internal
  (``orgs.is_internal``, Section 18.4), comma-separated: ``name@domain``, ``prefix*@domain``, or
  ``domain``. The users of the live e2e tests (``sama-e2e+*@example.com``) are always internal.
- ``SAMA_EXTENSION_IDS``: optional. The ids of the Chrome extensions that may open the
  extension channel (``/channels/chrome/ws``), comma-separated. Without it, any
  ``chrome-extension://`` origin may open it. The channel always needs a valid access token.
- ``SAMA_PUBLIC_URL``: optional. With ``SAMA_VAULT_KEY`` it turns on the integrations
  (Section 11.6): org admins connect their own Telegram bot on the web page. The vault keeps the
  bot token. ``python -m sama.gateway`` takes the updates of the bots at ``SAMA_PUBLIC_URL``.

This process does not run the worker or the tool server. ``python -m sama.controlplane`` runs
all of them in one process, so that the API can answer the clarify questions of the tool
server.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from pydantic import SecretStr

from sama.api.app import ApiSettings, SamaApi
from sama.api.auth import JwtVerifier, issuer, jwks_url
from sama.api.origins import parse_extension_ids, parse_origins
from sama.db.engine import create_engine
from sama.integrations.service import Integrations
from sama.observability.logs import configure_logging
from sama.orgs import SignupPolicy
from sama.skills import BuiltinSkills, SkillLibrary
from sama.vault.redact import default_redactor, env_secrets
from sama.vault.standalone import keep_redactor_current, vault_from_env


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"set {name}")
    return value


def build_app() -> FastAPI:
    supabase_url = _required("SAMA_SUPABASE_URL").rstrip("/")
    # The memory routes check text with the redactor (Section 8.1), so it must know the secrets
    # of this process before the first request.
    default_redactor().add(
        *env_secrets("SAMA_DATABASE_URL", "SAMA_SUPABASE_JWT_SECRET", "SAMA_VAULT_KEY")
    )
    try:
        web_origins = parse_origins(os.environ.get("SAMA_WEB_ORIGINS", ""))
    except ValueError as error:
        raise SystemExit(f"SAMA_WEB_ORIGINS: {error}") from None
    try:
        signup = SignupPolicy.from_env(os.environ)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    try:
        extension_ids = parse_extension_ids(os.environ.get("SAMA_EXTENSION_IDS", ""))
    except ValueError as error:
        raise SystemExit(f"SAMA_EXTENSION_IDS: {error}") from None
    secret = os.environ.get("SAMA_SUPABASE_JWT_SECRET", "")
    verifier = JwtVerifier(
        secret=SecretStr(secret) if secret else None,
        jwks_url=jwks_url(supabase_url),
        issuer=issuer(supabase_url),
    )
    engine = create_engine(_required("SAMA_DATABASE_URL"))
    vault = vault_from_env(engine)
    public_url = os.environ.get("SAMA_PUBLIC_URL", "").strip()
    integrations = None
    if vault is not None and public_url:
        integrations = Integrations(engine, vault, public_url=public_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # The redactor must know every vault value before the first request. A failed refresh
        # stops the start.
        async with keep_redactor_current(vault):
            yield

    api = SamaApi(
        engine,
        verifier=verifier,
        settings=ApiSettings(
            supabase_url=supabase_url,
            supabase_anon_key=_required("SAMA_SUPABASE_ANON_KEY"),
            web_origins=web_origins,
            signup=signup,
            extension_ids=extension_ids,
        ),
        integrations=integrations,
        skills=SkillLibrary(engine, BuiltinSkills().all()),
    )
    return api.app(lifespan=lifespan)


def main() -> None:
    parser = argparse.ArgumentParser(description="The sama HTTP API.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    configure_logging("api")
    uvicorn.run(build_app(), host=args.host, port=args.port, log_config=None)


if __name__ == "__main__":
    main()

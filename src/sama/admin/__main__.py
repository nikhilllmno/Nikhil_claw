"""Admin commands (docs/architecture.md, Sections 16.3 and 19.4):

- ``python -m sama.admin bootstrap ...``: the first org, owner, workspace, and agent profile.
- ``python -m sama.admin subagents show|set --org <id> --profile <id> [--file <path>]``: the
  native sub-agents of an agent profile (Section 13.1). ``set`` reads a JSON list of sub-agent
  specs from the file, or from stdin, and replaces the list. It applies from the next session.
- ``python -m sama.admin secret set|list|delete --org <id> [--name <name>]``: the vault
  entries of an org. ``set`` reads the value from stdin, so the value is not in the shell
  history or the process list.
- ``python -m sama.admin region show|set --org <id> [--region <region>]``: the region of an org
  (Section 17.3). ``set`` accepts only a known region: ``SAMA_REGION`` or a region of
  ``SAMA_REGION_URLS``. Move the data of the org first.
- ``python -m sama.admin internal show|set --org <id> [--on|--off]``: the flag
  ``orgs.is_internal`` (Section 18.4). The product metrics leave out an internal org (the
  operator team or test traffic). ``set`` writes the audit entry ``org.internal_changed``.
- ``python -m sama.admin backfill-run-audit [--batch <n>]``: the audit row ``run.completed``,
  ``run.failed``, or ``run.cancelled`` for each ended run without it (Section 18.4). Run it
  after a deploy of migration ``0053``, when no old worker is left. A second run adds no copy.
  ``backfill-run-completed`` is the old name of the same command.
- ``python -m sama.admin github-app manifest [--public-url <url>] [--org <github org>]
  [--out <file>]`` and ``github-app convert <code> [--out-dir <dir>] [--fly-app <app>]``: the
  manifest flow of the sama GitHub App (Section 15.1). They need no database.

It uses ``SAMA_DATABASE_URL``, and ``SAMA_VAULT_KEY`` for ``secret``. ``subagents set`` also
gives the redactor the secrets of the environment and the vault values, so the check of a spec
finds an opaque secret. It stops when the vault cannot be read (fail closed). Run it on a control
plane machine, for example with ``fly ssh console -C "python -m sama.admin bootstrap ..."``.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import getpass
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from sama.admin import github_app
from sama.admin.bootstrap import DEFAULT_MODEL, BootstrapError, Bootstrapped, Owner, bootstrap
from sama.db.engine import create_engine
from sama.github.client import GitHubError
from sama.observability.activation import DEFAULT_BATCH, backfill_run_audit
from sama.orgs.internal import UnknownOrgError, org_is_internal, set_org_internal
from sama.subagents import SubagentError, parse_subagents, profile_subagents, set_profile_subagents
from sama.tenancy.regions import RegionError, org_region, regions_from_env, set_org_region
from sama.vault.crypto import VaultKey
from sama.vault.standalone import VaultUnreadableError, know_the_secrets
from sama.vault.store import SecretName, Vault

BACKFILL = "backfill-run-audit"
BACKFILL_ALIAS = "backfill-run-completed"
"""The name of the backfill before it wrote ``run.failed`` and ``run.cancelled`` too."""


def _database_url() -> str:
    url = os.environ.get("SAMA_DATABASE_URL", "")
    if not url:
        raise SystemExit("set SAMA_DATABASE_URL")
    return url


async def _bootstrap(args: argparse.Namespace) -> Bootstrapped:
    engine = create_engine(_database_url())
    try:
        return await bootstrap(
            engine,
            org_slug=args.org_slug,
            org_name=args.org_name or args.org_slug,
            owner=Owner(
                email=args.email,
                display_name=args.display_name or args.email.split("@")[0],
                auth_user_id=args.auth_user_id,
            ),
            workspace_slug=args.workspace_slug,
            workspace_name=args.workspace_name,
            profile_name=args.profile_name,
            model=args.model,
        )
    finally:
        await engine.dispose()


def _read_value() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("value: ")
    return sys.stdin.read()


async def _secret(args: argparse.Namespace) -> dict[str, Any]:
    text = os.environ.get("SAMA_VAULT_KEY", "")
    if not text:
        raise SystemExit("set SAMA_VAULT_KEY")
    try:
        key = VaultKey.from_text(text)
    except ValueError as error:
        raise SystemExit(f"SAMA_VAULT_KEY: {error}") from None
    engine = create_engine(_database_url())
    vault = Vault(engine, key)
    org_id: uuid.UUID = args.org
    try:
        if args.action == "list":
            return {"org_id": str(org_id), "names": [str(n) for n in await vault.names(org_id)]}
        name = SecretName(args.name)
        result: dict[str, Any] = {"org_id": str(org_id), "name": name.value}
        if args.action == "set":
            await vault.put(org_id, name, _read_value())
            return result | {"set": True}
        return result | {"deleted": await vault.delete(org_id, name)}
    finally:
        await engine.dispose()


async def _region(args: argparse.Namespace) -> dict[str, Any]:
    regions = regions_from_env(os.environ)
    engine = create_engine(_database_url())
    org_id: uuid.UUID = args.org
    try:
        result: dict[str, Any] = {"org_id": str(org_id), "home": regions.home}
        if args.action == "set":
            before = await set_org_region(engine, org_id, args.region, regions)
            return result | {"region": args.region, "before": before}
        region = await org_region(engine, org_id)
        if region is None:
            raise RegionError("the org does not exist")
        return result | {"region": region, "here": regions.here(region)}
    finally:
        await engine.dispose()


async def _internal(args: argparse.Namespace) -> dict[str, Any]:
    engine = create_engine(_database_url())
    org_id: uuid.UUID = args.org
    try:
        result: dict[str, Any] = {"org_id": str(org_id)}
        if args.action == "set":
            before = await set_org_internal(engine, org_id, args.internal)
            return result | {"is_internal": args.internal, "before": before}
        return result | {"is_internal": await org_is_internal(engine, org_id)}
    finally:
        await engine.dispose()


async def _backfill(args: argparse.Namespace) -> dict[str, Any]:
    engine = create_engine(_database_url())
    try:
        written = await backfill_run_audit(engine, batch=args.batch)
        return {"written": sum(written.values())} | written
    finally:
        await engine.dispose()


async def _subagents(args: argparse.Namespace, raw: Any) -> dict[str, Any]:
    engine = create_engine(_database_url())
    try:
        result: dict[str, Any] = {"org_id": str(args.org), "profile_id": str(args.profile)}
        if args.action == "set":
            try:
                await know_the_secrets(engine, args.org)
            except VaultUnreadableError as error:
                raise SystemExit(str(error)) from None
            await set_profile_subagents(engine, args.org, args.profile, parse_subagents(raw))
        specs = await profile_subagents(engine, args.org, args.profile)
        return result | {"subagents": [spec.model_dump(mode="json") for spec in specs]}
    finally:
        await engine.dispose()


def _subagents_command(args: argparse.Namespace) -> int:
    try:
        raw: Any = None
        if args.action == "set":
            raw = json.loads(Path(args.file).read_text("utf-8") if args.file else sys.stdin.read())
        print(json.dumps(asyncio.run(_subagents(args, raw))))
    except (SubagentError, ValueError, OSError) as error:
        # ``ValueError`` has the JSON errors. The message has no spec text.
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def _github_app_command(args: argparse.Namespace) -> int:
    try:
        if args.action == "manifest":
            public_url = (args.public_url or os.environ.get("SAMA_PUBLIC_URL", "")).rstrip("/")
            if not public_url.startswith(("https://", "http://")):
                raise SystemExit("set --public-url or SAMA_PUBLIC_URL")
            form = github_app.manifest_form(public_url, org=args.org, name=args.name)
            if args.out:
                Path(args.out).write_text(form, "utf-8")
                print(json.dumps({"form": args.out}))
            else:
                print(form, end="")
            return 0
        if not args.code:
            raise SystemExit("github-app convert needs the code")
        result = github_app.convert(args.code, Path(args.out_dir), fly_app=args.fly_app)
    except (GitHubError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sama.admin")
    commands = parser.add_subparsers(dest="command", required=True)
    boot = commands.add_parser(
        "bootstrap", help="Create the first org, owner, workspace, and agent profile."
    )
    boot.add_argument("--org-slug", required=True)
    boot.add_argument("--org-name")
    boot.add_argument("--email", required=True, help="The email of the owner.")
    boot.add_argument("--display-name")
    boot.add_argument(
        "--auth-user-id",
        type=uuid.UUID,
        help="The Supabase Auth user id. Without it, the email finds the user.",
    )
    boot.add_argument("--workspace-slug", default="main")
    boot.add_argument("--workspace-name", default="Main")
    boot.add_argument("--profile-name", default="sama")
    boot.add_argument("--model", default=DEFAULT_MODEL)
    secret = commands.add_parser("secret", help="Set, list, or delete the vault entries of an org.")
    secret.add_argument("action", choices=("set", "list", "delete"))
    secret.add_argument("--org", type=uuid.UUID, required=True, help="The org id.")
    secret.add_argument("--name", choices=[name.value for name in SecretName])
    subagents = commands.add_parser(
        "subagents", help="Show or replace the native sub-agents of an agent profile."
    )
    subagents.add_argument("action", choices=("show", "set"))
    subagents.add_argument("--org", type=uuid.UUID, required=True, help="The org id.")
    subagents.add_argument("--profile", type=uuid.UUID, required=True, help="The profile id.")
    subagents.add_argument("--file", help="The JSON file of the specs. Without it, stdin.")
    region = commands.add_parser("region", help="Show or change the region of an org.")
    region.add_argument("action", choices=("show", "set"))
    region.add_argument("--org", type=uuid.UUID, required=True, help="The org id.")
    region.add_argument("--region", help="set: the new region, for example eu-central-1.")
    internal = commands.add_parser(
        "internal", help="Show or change if an org is internal (left out of product metrics)."
    )
    internal.add_argument("action", choices=("show", "set"))
    internal.add_argument("--org", type=uuid.UUID, required=True, help="The org id.")
    flag = internal.add_mutually_exclusive_group()
    flag.add_argument("--on", dest="internal", action="store_const", const=True)
    flag.add_argument("--off", dest="internal", action="store_const", const=False)
    backfill = commands.add_parser(
        BACKFILL,
        aliases=[BACKFILL_ALIAS],
        help="Write the audit row run.completed, run.failed, or run.cancelled for each ended run"
        " without it.",
    )
    backfill.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="Rows per transaction.")
    app = commands.add_parser(
        "github-app", help="Create the sama GitHub App with the manifest flow of GitHub."
    )
    app.add_argument("action", choices=("manifest", "convert"))
    app.add_argument("code", nargs="?", help="convert: the code from /github/app/created.")
    app.add_argument("--public-url", help="manifest: the public URL of sama.")
    app.add_argument("--org", help="manifest: the GitHub organization that owns the App.")
    app.add_argument("--name", default="sama", help="manifest: the name of the App.")
    app.add_argument("--out", help="manifest: write the form to this file.")
    app.add_argument("--out-dir", default=".", help="convert: the folder of the secret files.")
    app.add_argument("--fly-app", default="sama-staging", help="convert: the Fly app.")
    args = parser.parse_args(argv)
    if args.command == "github-app":
        return _github_app_command(args)
    if args.command == "subagents":
        return _subagents_command(args)
    if args.command == "region":
        if args.action == "set" and not args.region:
            parser.error("region set needs --region")
        try:
            print(json.dumps(asyncio.run(_region(args))))
        except RegionError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    if args.command in (BACKFILL, BACKFILL_ALIAS):
        if args.batch < 1:
            parser.error("--batch must be 1 or more")
        print(json.dumps(asyncio.run(_backfill(args))))
        return 0
    if args.command == "internal":
        if args.action == "set" and args.internal is None:
            parser.error("internal set needs --on or --off")
        try:
            print(json.dumps(asyncio.run(_internal(args))))
        except UnknownOrgError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    if args.command == "secret":
        if args.action != "list" and args.name is None:
            parser.error(f"secret {args.action} needs --name")
        try:
            print(json.dumps(asyncio.run(_secret(args))))
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        result = asyncio.run(_bootstrap(args))
    except BootstrapError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(dataclasses.asdict(result), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

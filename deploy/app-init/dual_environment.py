"""Dual-environment planning and registration (W10-A).

Derives the pre- production domain, plans independent workspaces, databases,
ports and credentials for Preview and Main, and records the environments
block in the app's own metadata. Planning only: no DNS, tunnel, database or
service side effects happen here; execution reuses the existing deploy paths
(W10-B) and the W09 maintenance service for privileged steps.

Production data and configuration are never written backwards: every plan is
a projection of the production domain into a separate pre- namespace.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?){1,}\Z")
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
SCHEMA = 1
PORT_GAP = 1000


class PlanError(RuntimeError):
    pass


def derive_pre_domain(domain):
    """pre-.<production domain>, never a domain the caller supplies."""
    domain = str(domain).lower().rstrip(".")
    if not DOMAIN.fullmatch(domain):
        raise PlanError("invalid production domain")
    if domain.startswith("pre-") or domain.startswith("pre."):
        raise PlanError("refusing to derive a preview namespace from a preview domain")
    return "pre-" + domain


def environment_plan(meta, *, port=None):
    """Project the production configuration into an isolated preview plan.

    meta is the existing .app-init.json content; the returned plan contains
    only derived values (never new credentials or external side effects).
    """
    if not isinstance(meta, dict) or meta.get("schema", SCHEMA) != SCHEMA:
        raise PlanError("invalid app metadata")
    domain = str(meta.get("domain") or "")
    repository = str(meta.get("repository") or "")
    if not DOMAIN.fullmatch(domain):
        raise PlanError("invalid production domain")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) \
            or any(part in {"", ".", ".."} for part in repository.split("/")):
        raise PlanError("invalid repository")
    base_port = meta.get("port")
    if type(base_port) is not int or not 1024 <= base_port <= 65535:
        raise PlanError("invalid production port")
    preview_port = base_port + PORT_GAP if port is None else port
    if not 1024 <= preview_port <= 65535 or preview_port == base_port:
        raise PlanError("invalid preview port")
    pre_domain = derive_pre_domain(domain)
    label = str(meta.get("label") or "")
    if not LABEL.fullmatch(label):
        raise PlanError("invalid application label")
    return {
        "schema": SCHEMA,
        "repository": repository,
        "environments": {
            "main": {
                "domain": domain,
                "port": base_port,
                "workspace": f"{label}-main",
                "database": f"{label}_main",
                "public_origin": f"https://{domain}",
            },
            "preview": {
                "domain": pre_domain,
                "port": preview_port,
                "workspace": f"{label}-preview",
                "database": f"{label}_preview",
                "public_origin": f"https://{pre_domain}",
                "provisioned": False,
            },
        },
    }


def register_plan(app_init_path, plan):
    """Record the environments block in the app's own .app-init.json only."""
    path = Path(app_init_path)
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlanError(f"app metadata unreadable: {error}") from None
    if not isinstance(meta, dict):
        raise PlanError("invalid app metadata")
    if meta.get("environments") and meta["environments"] != plan["environments"]:
        raise PlanError("existing environments block differs; migration review required")
    meta["environments"] = plan["environments"]
    staged = path.with_name(path.name + ".staging")
    staged.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    staged.replace(path)
    return meta


def inventory_existing(app_init_path):
    """Read-only listing of what exists today; the migration executor (W10-B)
    backs up and migrates only after this listing is reviewed."""
    path = Path(app_init_path)
    meta = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise PlanError("invalid app metadata")
    entries = {
        "metadata": {key: meta.get(key) for key in ("repository", "domain", "port", "label", "title")},
        "environments": meta.get("environments") or None,
    }
    return entries


def migration_plan(meta):
    """Request payloads for the W09 maintenance service: provision workspaces
    first, back up existing directories before any migration. Data only."""
    plan = environment_plan(meta)
    label = meta["label"]
    environments = plan["environments"]
    provision_paths = []
    for name in ("main", "preview"):
        provision_paths.append(f"/private/var/db/app-environments/{label}/{environments[name]['workspace']}")
    now = int(__import__("time").time())
    return {
        "schema": 1,
        "label": label,
        "provision": {
            "action": "environment_provision", "component": "app-environments",
            "label": label, "environment": "both",
            "paths": provision_paths,
        },
        "backup_existing": {
            "action": "environment_backup", "component": "app-environments",
            "label": label, "environment": "main",
            "paths": [f"/private/var/db/app-environments/{label}/{environments['main']['workspace']}"],
        },
        "plan": plan,
        "generated_at": now,
    }

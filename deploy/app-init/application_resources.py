"""Application-owned resource manifest and lifecycle journal.

The manifest is deliberately scoped to one app-init checkout. It never
discovers resources by fuzzy name; callers must act on the exact identities
recorded here and verify ownership at the point of mutation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
from urllib.parse import urlsplit

SCHEMA = 1
MANIFEST = ".app-init-resources.json"
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
RESOURCE_KINDS = {"launchd", "port", "cloudflare_dns", "cloudflare_ingress",
                  "agent_application", "agent_source", "scheduler_registration",
                  "path", "credential", "forge_label"}
LIFECYCLE_OPERATIONS = {"quiesce", "drain", "unregister", "restore"}


class ResourceError(RuntimeError):
    pass


def _safe_root(root):
    candidate = Path(root).absolute()
    if candidate.is_symlink():
        raise ResourceError("application root is not a real directory")
    for parent in candidate.parents:
        # macOS exposes the canonical /private/var and /private/tmp trees via
        # these two OS aliases. Other symlinked ancestors are untrusted.
        if parent.is_symlink() and not (
                str(parent) == "/var" and parent.resolve() == Path("/private/var")
                or str(parent) == "/tmp" and parent.resolve() == Path("/private/tmp")):
            raise ResourceError("application path contains a symbolic-link parent")
    root = candidate.resolve(strict=False)
    if root.exists() and not root.is_dir():
        raise ResourceError("application root is not a real directory")
    if not root.parent.is_dir() or root.parent.is_symlink():
        raise ResourceError("application parent is not a safe directory")
    return root


def manifest_path(root, *, create=False):
    root = _safe_root(root)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", root.name):
        raise ResourceError("unsafe application directory identity")
    host_resources = root.parent / ".host-resources"
    if create and not host_resources.exists():
        host_resources.mkdir(mode=0o700)
    if host_resources.exists() and (host_resources.is_symlink() or not host_resources.is_dir()
                                    or host_resources.stat().st_uid != os.getuid()
                                    or stat.S_IMODE(host_resources.stat().st_mode) & 0o077):
        raise ResourceError("host resource registry is unsafe")
    registry = host_resources / "applications"
    if create and not registry.exists():
        registry.mkdir(mode=0o700)
    if registry.exists() and (registry.is_symlink() or not registry.is_dir()
                              or registry.stat().st_uid != os.getuid()
                              or stat.S_IMODE(registry.stat().st_mode) & 0o077):
        raise ResourceError("application registry directory is unsafe")
    if not registry.exists():
        return registry / (root.name + ".json")
    if registry.is_symlink() or not registry.is_dir() or registry.stat().st_uid != os.getuid():
        raise ResourceError("application registry directory is unsafe")
    if stat.S_IMODE(registry.stat().st_mode) & 0o077:
        raise ResourceError("application registry directory is not private")
    return registry / (root.name + ".json")


def _atomic_json(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".staging", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def build_manifest(root, meta, *, provider, preview_meta=None, cloudflare=None, existing=None):
    """Build resource identities without touching disk (also used by dry-run)."""
    root = _safe_root(root)
    repository = meta.get("repository") if isinstance(meta, dict) else None
    label = meta.get("label") if isinstance(meta, dict) else None
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
        raise ResourceError("invalid application repository identity")
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", label):
        raise ResourceError("invalid application service identity")
    if provider not in {"github", "gitea"}:
        raise ResourceError("invalid application forge provider")
    rows = []

    def add(kind, identity, *, disposition="remove", state="planned"):
        if kind not in RESOURCE_KINDS or not isinstance(identity, dict) or not identity:
            raise ResourceError("invalid resource entry")
        rows.append({"kind": kind, "identity": identity, "disposition": disposition, "state": state})

    environments = (("main", meta), ("preview", preview_meta))
    for environment, item in environments:
        if not isinstance(item, dict):
            continue
        port = item.get("port")
        domain = item.get("domain")
        env_label = item.get("label")
        if type(port) is not int or not isinstance(domain, str) or not isinstance(env_label, str):
            raise ResourceError("invalid environment resource identity")
        for service in ("web", "db", "updater", "feedback"):
            add("launchd", {"label": f"{env_label}.{service}", "environment": environment})
        add("port", {"port": port, "label": label, "environment": environment})
        add("cloudflare_dns", {"hostname": domain, "zone_id": (cloudflare or {}).get("zone_id"),
                                "tunnel_id": (cloudflare or {}).get("tunnel_id"),
                                "target": f"{(cloudflare or {}).get('tunnel_id')}.cfargotunnel.com"})
        add("cloudflare_ingress", {"hostname": domain, "service": f"http://127.0.0.1:{port}",
                                    "account_id": (cloudflare or {}).get("account_id"),
                                    "tunnel_id": (cloudflare or {}).get("tunnel_id")})
        for suffix in (".postgres", ".env", "logs"):
            default_root = root if environment == "main" else root.with_name(root.name + "-preview")
            environment_root = Path(item.get("root", default_root))
            add("path", {"path": str(environment_root / suffix),
                          "environment": environment}, disposition="preserve")
        if environment == "main":
            add("path", {"path": str(root), "environment": "main", "role": "checkout"},
                disposition="preserve")
        else:
            add("path", {"path": str(environment_root), "environment": "preview", "role": "checkout"},
                disposition="preserve")
        add("credential", {"path": str(environment_root / ".git/app-init-credentials"),
                            "environment": environment, "purpose": "forge-git"}, disposition="preserve")

    project = repository.rsplit("/", 1)[-1].lower()
    project = re.sub(r"[^a-z0-9-]+", "-", project).strip("-")[:40].strip("-") or "app"
    if preview_meta:
        for label_name in (f"com.layho.base-agent.preview-poll.{project}",
                           f"com.layho.base-agent.project.{project}",
                           f"com.layho.base-agent.app-coordinator.{project}"):
            add("launchd", {"label": label_name, "environment": "preview", "service_owner": "agent"})
        add("agent_application", {"project": project, "environment": "preview",
                                  "repository": repository})
        add("agent_source", {"project": project, "environment": "preview",
                             "repository": repository, "source": "preview-demand"})
        add("forge_label", {"repository": repository, "name": "preview-demand"})
        add("scheduler_registration", {"repository": repository})
        add("credential", {"path": str(Path(preview_meta.get(
            "root", root.with_name(root.name + "-preview"))) / ".git/agent-service-token"),
                            "purpose": "agent-service"}, disposition="preserve")
        add("credential", {"path": f"/Users/_basepreview/.config/basepreview/apps/{project}.token",
                            "purpose": "agent-runtime"}, disposition="preserve")
        add("credential", {"path": f"/Users/_basepreview/.config/basepreview/apps/{project}-forge.token",
                            "purpose": "forge-runtime"}, disposition="preserve")
        add("credential", {"path": f"/Users/_basepreview/.config/basepreview/apps/{project}-git-credential",
                            "purpose": "forge-runtime-helper"}, disposition="preserve")
        add("credential", {"path": f"/private/var/db/base-agent-app-automation/{project}/gitea.token",
                            "purpose": "coordinator-forge"}, disposition="preserve")
        add("path", {"path": f"/private/var/db/base-agent-workspaces/{project}",
                      "environment": "preview", "role": "agent-workspace"}, disposition="preserve")
        add("path", {"path": f"/private/var/db/base-agent-app-automation/{project}",
                      "environment": "preview", "role": "agent-runtime"}, disposition="preserve")
        for path in (
            f"/Users/_basepreview/.local/share/base-agent/poll-logs/{project}.out.log",
            f"/Users/_basepreview/.local/share/base-agent/poll-logs/{project}.err.log",
            f"/Users/_basepreview/.local/share/base-agent/{project}-project.out.log",
            f"/Users/_basepreview/.local/share/base-agent/{project}-project.err.log",
            f"/Users/layho/Library/Logs/{project}-coordinator.log",
            f"/Users/layho/Library/Logs/{project}-coordinator.err.log",
        ):
            add("path", {"path": path, "environment": "preview", "role": "agent-log"},
                disposition="preserve")
    manifest = {"schema": SCHEMA, "app_id": __import__("hashlib").sha256(repository.lower().encode()).hexdigest(),
                "repository": repository, "provider": provider, "root": str(root),
                "app_identity": {"label": label,
                                 "main": {"domain": meta["domain"], "port": meta["port"]},
                                 "preview": ({"domain": preview_meta["domain"], "port": preview_meta["port"]}
                                             if preview_meta else None),
                                 "cloudflare": {key: (cloudflare or {}).get(key)
                                                for key in ("account_id", "zone_id", "tunnel_id")}},
                "state": "provisioning", "resources": rows, "completed": {}, "last_error": None}
    if existing is not None:
        if existing["app_id"] != manifest["app_id"] or existing["root"] != str(root):
            raise ResourceError("existing resource manifest belongs to another app")
        # Preserve operation state and never reset an uninstall/provision journal.
        if existing["state"] in {"uninstalling", "uninstall_failed"}:
            raise ResourceError("application lifecycle operation must be resumed before provisioning")
        manifest["completed"] = existing.get("completed", {})
        old = {(row["kind"], json.dumps(row["identity"], sort_keys=True)):
               (row.get("state", "planned"), row.get("disposition", "remove"))
               for row in existing["resources"]}
        new_keys = {(row["kind"], json.dumps(row["identity"], sort_keys=True)) for row in rows}
        if not set(old).issubset(new_keys):
            raise ResourceError("existing application resource identities changed; lifecycle review required")
        for row in rows:
            key = (row["kind"], json.dumps(row["identity"], sort_keys=True))
            if key in old:
                previous, old_disposition = old[key]
                if old_disposition in {"preserve", "external"}:
                    row["disposition"] = old_disposition
                if existing["state"] == "uninstalled" and row["disposition"] == "remove":
                    row["state"] = "planned"
                elif row["kind"] in {"path", "credential"} and row["identity"].get("path"):
                    try:
                        missing = not Path(row["identity"]["path"]).exists()
                    except OSError:
                        # Some app-owned credentials live in another service
                        # account's 0700 directory. An unprivileged initializer
                        # cannot distinguish inaccessible from missing; retain
                        # the last journaled state and let the owning service
                        # reconcile it instead of aborting or guessing removal.
                        missing = False
                    if missing:
                        row["state"] = "planned"
                    else:
                        row["state"] = previous
                else:
                    row["state"] = previous
    return manifest


def create_manifest(root, meta, *, provider, preview_meta=None, cloudflare=None):
    """Persist exact app resource identities before provisioning starts."""
    root = _safe_root(root)
    path = manifest_path(root, create=True)
    existing = load_manifest(root, expected_repository=meta.get("repository")) if path.exists() else None
    manifest = build_manifest(root, meta, provider=provider, preview_meta=preview_meta,
                              cloudflare=cloudflare, existing=existing)
    _atomic_json(path, manifest)
    return manifest


def revise_planned_environment_ports(root, main_port, preview_port):
    """Journal a collision-free port candidate before reserving it on the host."""
    data = load_manifest(root)
    if data["state"] != "provisioning":
        raise ResourceError("only a provisioning app can revise its port plan")
    if (type(main_port) is not int or type(preview_port) is not int
            or not 1024 <= main_port <= 65535 or not 1024 <= preview_port <= 65535
            or main_port == preview_port):
        raise ResourceError("invalid Main/Preview port pair")
    old_ports = {"main": data["app_identity"]["main"]["port"]}
    preview = data["app_identity"].get("preview")
    if isinstance(preview, dict):
        old_ports["preview"] = preview["port"]
    new_ports = {"main": main_port, "preview": preview_port}
    for row in data["resources"]:
        identity = row["identity"]
        if row["kind"] == "port" and identity.get("environment") in new_ports:
            environment = identity["environment"]
            if row["state"] == "present" and identity["port"] != new_ports[environment]:
                raise ResourceError("cannot revise a port after its reservation was recorded")
            identity["port"] = new_ports[environment]
        elif row["kind"] == "cloudflare_ingress":
            for environment, old_port in old_ports.items():
                if identity.get("service") == f"http://127.0.0.1:{old_port}":
                    if row["state"] == "present" and old_port != new_ports[environment]:
                        raise ResourceError("cannot revise an installed Cloudflare mapping")
                    identity["service"] = f"http://127.0.0.1:{new_ports[environment]}"
                    break
    data["app_identity"]["main"]["port"] = main_port
    if isinstance(preview, dict):
        preview["port"] = preview_port
    _atomic_json(manifest_path(root), data)
    return data


def load_manifest(root, *, expected_repository=None):
    root = _safe_root(root)
    path = manifest_path(root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ResourceError("application resource manifest is missing or unsafe") from None
    except OSError as exc:
        raise ResourceError("application resource manifest is missing or unsafe") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or stat.S_IMODE(st.st_mode) & 0o077 or st.st_size > 1_000_000):
                raise ResourceError("application resource manifest ownership, type, or permissions are unsafe")
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        raise ResourceError("application resource manifest is unreadable") from exc
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("root") != str(root)
            or not isinstance(data.get("repository"), str) or not REPOSITORY.fullmatch(data["repository"])
            or data.get("app_id") != __import__("hashlib").sha256(data["repository"].lower().encode()).hexdigest()
            or not isinstance(data.get("resources"), list)
            or data.get("state") not in {"provisioning", "ready", "uninstalling", "uninstall_failed", "uninstalled"}
            or not isinstance(data.get("completed"), dict)
            or data.get("last_error") is not None and not isinstance(data.get("last_error"), str)):
        raise ResourceError("application resource manifest identity is invalid")
    if expected_repository is not None and data["repository"] != expected_repository:
        raise ResourceError("application repository differs from the resource manifest")
    identity = data.get("app_identity")
    expected_label = "com.appinit." + __import__("hashlib").sha256(
        data["repository"].lower().encode()).hexdigest()[:12]
    if not isinstance(identity, dict) or identity.get("label") != expected_label:
        raise ResourceError("application resource label identity is invalid")
    main = identity.get("main")
    if (not isinstance(main, dict) or type(main.get("port")) is not int
            or not 1024 <= main["port"] <= 65535 or not isinstance(main.get("domain"), str)
            or not DOMAIN.fullmatch(main["domain"])):
        raise ResourceError("application Main identity is invalid")
    preview = identity.get("preview")
    if preview is not None and (not isinstance(preview, dict) or type(preview.get("port")) is not int
                                or not 1024 <= preview["port"] <= 65535
                                or not isinstance(preview.get("domain"), str)
                                or not DOMAIN.fullmatch(preview["domain"])):
        raise ResourceError("application Preview identity is invalid")
    if data.get("provider") not in {"github", "gitea"}:
        raise ResourceError("application forge provider is invalid")
    lifecycle = data.get("lifecycle", {})
    if not isinstance(lifecycle, dict) or set(lifecycle) - {"scheduler/main", "agent/preview"}:
        raise ResourceError("application lifecycle journal is invalid")
    for key, entry in lifecycle.items():
        if (key not in {"scheduler/main", "agent/preview"} or not isinstance(entry, dict)
                or not _valid_lifecycle_identity(entry.get("identity"), data["repository"],
                                                 data["provider"], key.split("/", 1)[1])
                or not isinstance(entry.get("registration_request_id"), str)
                or not _is_uuid(entry["registration_request_id"])
                or entry.get("registration_generation") is not None
                and (type(entry["registration_generation"]) is not int or entry["registration_generation"] < 1)
                or entry.get("state") not in {"planned", "registering", "active", "quiescing", "draining",
                                               "drained", "unregistering", "unregister_failed", "removed", "failed"}
                or not isinstance(entry.get("operation_ids", {}), dict)
                or set(entry.get("operation_ids", {})) - (LIFECYCLE_OPERATIONS | {"credential", "source"})):
            raise ResourceError("application lifecycle journal identity is invalid")
        flat_operation_ids = entry.get("operation_ids", {})
        if (any(not _is_uuid(value) for value in flat_operation_ids.values())
                or len(set(flat_operation_ids.values())) != len(flat_operation_ids)):
            raise ResourceError("application lifecycle operation id is invalid")
        operation_sets = entry.get("operation_sets", [])
        active_set_id = entry.get("active_operation_set")
        if not isinstance(operation_sets, list) or len(operation_sets) > 64:
            raise ResourceError("application lifecycle operation history is invalid")
        seen_set_ids = set()
        seen_operation_ids = set()
        active_matches = 0
        for operation_set in operation_sets:
            if (not isinstance(operation_set, dict) or not _is_uuid(operation_set.get("id"))
                    or operation_set["id"] in seen_set_ids
                    or operation_set.get("state") not in {"in_progress", "restored", "removed"}
                    or not isinstance(operation_set.get("operation_ids"), dict)
                    or set(operation_set["operation_ids"]) - LIFECYCLE_OPERATIONS):
                raise ResourceError("application lifecycle operation history is invalid")
            seen_set_ids.add(operation_set["id"])
            if operation_set["id"] == active_set_id:
                active_matches += 1
                if operation_set["state"] != "in_progress":
                    raise ResourceError("active lifecycle operation set is not in progress")
            for action_id in operation_set["operation_ids"].values():
                if not _is_uuid(action_id) or action_id in seen_operation_ids:
                    raise ResourceError("application lifecycle operation id is invalid or reused")
                seen_operation_ids.add(action_id)
        if (active_set_id is not None and (not _is_uuid(active_set_id) or active_matches != 1)
                or active_set_id is None and active_matches):
            raise ResourceError("active lifecycle operation set is invalid")
    cf = identity.get("cloudflare")
    if not isinstance(cf, dict) or set(cf) != {"account_id", "zone_id", "tunnel_id"}:
        raise ResourceError("Cloudflare resource identity is invalid")
    main_meta = {"repository": data["repository"], "label": expected_label,
                 "domain": main["domain"], "port": main["port"]}
    preview_meta = ({"repository": data["repository"], "label": expected_label + ".preview",
                     "domain": preview["domain"], "port": preview["port"], "environment": "preview",
                     "root": str(root.with_name(root.name + "-preview"))} if preview else None)
    expected_rows = build_manifest(root, main_meta, provider=data["provider"], preview_meta=preview_meta,
                                   cloudflare=cf)["resources"]
    expected_keys = {(row["kind"], json.dumps(row["identity"], sort_keys=True)) for row in expected_rows}
    seen = set()
    for row in data["resources"]:
        if (not isinstance(row, dict) or row.get("kind") not in RESOURCE_KINDS
                or not isinstance(row.get("identity"), dict) or not row["identity"]
                or row.get("disposition") not in {"remove", "preserve", "external"}
                or row.get("state", "planned") not in {"planned", "present", "removed", "preserved", "blocked"}):
            raise ResourceError("application resource manifest contains an invalid entry")
        key = (row["kind"], json.dumps(row["identity"], sort_keys=True))
        if key not in expected_keys or key in seen:
            raise ResourceError("application resource identity is outside the app allowlist")
        seen.add(key)
    missing = [row for row in expected_rows
               if (row["kind"], json.dumps(row["identity"], sort_keys=True)) not in seen]
    # Older app-init versions installed this same deterministic helper without journaling it.
    if any(row["identity"].get("purpose") != "forge-runtime-helper" for row in missing):
        raise ResourceError("application resource manifest is incomplete")
    data["resources"].extend(missing)
    return data


def record(root, *, state=None, resource=None, kind=None, resource_state=None, disposition=None, error=None):
    """Atomic, resumable transition used by install and uninstall alike."""
    data = load_manifest(root)
    if resource is not None:
        key = json.dumps(resource, sort_keys=True, separators=(",", ":"))
        if resource_state not in {"planned", "present", "removed", "preserved", "blocked"}:
            raise ResourceError("invalid resource transition")
        data.setdefault("completed", {})[key] = resource_state
        matches = [row for row in data["resources"]
                   if row["identity"] == resource and (kind is None or row["kind"] == kind)]
        if len(matches) != 1:
            raise ResourceError("resource is not registered in the manifest")
        matches[0]["state"] = resource_state
        if disposition is not None:
            if disposition not in {"remove", "preserve", "external"}:
                raise ResourceError("invalid resource ownership disposition")
            matches[0]["disposition"] = disposition
    if state is not None:
        if state not in {"provisioning", "ready", "uninstalling", "uninstall_failed", "uninstalled"}:
            raise ResourceError("invalid application lifecycle state")
        data["state"] = state
    data["last_error"] = str(error)[:300] if error else None
    _atomic_json(manifest_path(root), data)
    return data


def _is_uuid(value):
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def _valid_lifecycle_identity(identity, repository, provider, environment):
    if (not isinstance(identity, dict)
            or set(identity) != {"app_id", "provider", "forge_instance", "repository", "environment"}
            or identity.get("repository") != repository.lower()
            or identity.get("provider") != provider or identity.get("environment") != environment
            or not isinstance(identity.get("forge_instance"), str)):
        return False
    base = identity["forge_instance"]
    try:
        parsed = urlsplit(base)
        host = parsed.hostname.encode("idna").decode("ascii").lower() if parsed.hostname else ""
        port = parsed.port
    except (ValueError, UnicodeError, AttributeError):
        return False
    if (parsed.scheme not in {"http", "https"} or parsed.scheme != parsed.scheme.lower()
            or not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "?" in base or "#" in base or "%" in base
            or port == (80 if parsed.scheme == "http" else 443)):
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if any(part in {".", ".."} for part in parts) or base.endswith("/") or "//" in parsed.path:
        return False
    rendered_host = f"[{host}]" if ":" in host else host
    expected_netloc = rendered_host + (f":{port}" if port is not None else "")
    expected_path = "/" + "/".join(parts) if parts else ""
    if parsed.netloc != expected_netloc or base != f"{parsed.scheme}://{expected_netloc}{expected_path}":
        return False
    expected = __import__("hashlib").sha256(
        f"app-init-lifecycle-v1\n{provider}\n{base}\n{repository.lower()}".encode("utf-8")
    ).hexdigest()
    return identity.get("app_id") == expected


def lifecycle_registration(root, service, identity, *, request_id=None):
    """Persist a stable public-service registration request before its side effect."""
    if service not in {"scheduler/main", "agent/preview"}:
        raise ResourceError("invalid application lifecycle service")
    if request_id is not None and not _is_uuid(request_id):
        raise ResourceError("invalid approved lifecycle registration request id")
    if (not isinstance(identity, dict) or not isinstance(identity.get("repository"), str)
            or not REPOSITORY.fullmatch(identity["repository"])
            or not _valid_lifecycle_identity(identity, identity["repository"], identity.get("provider"),
                                             service.split("/", 1)[1])):
        raise ResourceError("invalid public lifecycle identity")
    data = load_manifest(root)
    if identity["repository"].lower() != data["repository"].lower() or identity["provider"] != data["provider"]:
        raise ResourceError("public lifecycle identity differs from the app resource manifest")
    lifecycle = data.setdefault("lifecycle", {})
    current = lifecycle.get(service)
    if current:
        if current.get("identity") != identity:
            raise ResourceError("public lifecycle identity changed")
        if current.get("state") == "removed":
            # A terminal registration is never revived. A reinstall starts a fresh
            # request and the remote service must allocate a strictly newer generation.
            if request_id is not None and request_id == current["registration_request_id"]:
                raise ResourceError("removed registration request id cannot be reused")
            current = None
        elif request_id is not None and request_id != current["registration_request_id"]:
            raise ResourceError("approved registration request differs from the pending lifecycle request")
    if current is None:
        current = {"identity": identity, "registration_request_id": request_id or str(uuid.uuid4()),
                   "registration_generation": None, "state": "planned", "operation_ids": {},
                   "operation_sets": [], "active_operation_set": None}
        lifecycle[service] = current
    _atomic_json(manifest_path(root), data)
    return dict(current)


def record_lifecycle(root, service, *, state=None, registration_generation=None,
                     operation=None, operation_id=None):
    """Atomically journal lifecycle API progress and stable retry identifiers."""
    if service not in {"scheduler/main", "agent/preview"}:
        raise ResourceError("invalid application lifecycle service")
    if state is not None and state not in {"planned", "registering", "active", "quiescing", "draining",
                                          "drained", "unregistering", "unregister_failed", "removed", "failed"}:
        raise ResourceError("invalid public lifecycle state")
    if registration_generation is not None and (type(registration_generation) is not int
                                                 or registration_generation < 1):
        raise ResourceError("invalid public lifecycle generation")
    if operation is not None and (not isinstance(operation, str)
                                  or operation not in LIFECYCLE_OPERATIONS | {"credential", "source"}):
        raise ResourceError("invalid public lifecycle operation")
    if operation_id is not None and not _is_uuid(operation_id):
        raise ResourceError("invalid public lifecycle operation id")
    data = load_manifest(root)
    entry = data.get("lifecycle", {}).get(service)
    if not isinstance(entry, dict):
        raise ResourceError("public lifecycle registration has not been journaled")
    if registration_generation is not None:
        previous = entry.get("registration_generation")
        if previous is not None and previous != registration_generation:
            raise ResourceError("public lifecycle generation changed")
        entry["registration_generation"] = registration_generation
    if operation is not None:
        operations = entry.setdefault("operation_ids", {})
        if operation in LIFECYCLE_OPERATIONS:
            if operation == "restore" and entry.get("state") not in {
                    "quiescing", "draining", "drained", "unregister_failed", "unregistering"}:
                raise ResourceError("public lifecycle restore requires a fenced registration")
            operation_sets = entry.setdefault("operation_sets", [])
            active_set_id = entry.get("active_operation_set")
            active_set = next((item for item in operation_sets if item.get("id") == active_set_id), None)
            if active_set is None:
                if entry.get("state") == "removed":
                    raise ResourceError("removed registration cannot start another lifecycle operation set")
                previous_set = operation_sets[-1] if operation_sets else None
                if previous_set and previous_set.get("state") == "in_progress":
                    # Recover an interrupted local journal update without rotating IDs.
                    active_set = previous_set
                    entry["active_operation_set"] = active_set["id"]
                else:
                    if previous_set and previous_set.get("state") == "removed":
                        raise ResourceError("removed registration cannot start another lifecycle operation set")
                    if len(operation_sets) >= 64:
                        raise ResourceError("public lifecycle operation history is full")
                    # Upgrade the pre-operation-set journal without changing IDs
                    # already sent to a public service during an interrupted run.
                    legacy_operations = ({name: value for name, value in operations.items()
                                          if name in LIFECYCLE_OPERATIONS}
                                         if not operation_sets else {})
                    if previous_set and previous_set.get("state") == "restored":
                        for name in LIFECYCLE_OPERATIONS:
                            operations.pop(name, None)
                    active_set = {"id": str(uuid.uuid4()), "state": "in_progress",
                                  "operation_ids": legacy_operations}
                    operation_sets.append(active_set)
                    entry["active_operation_set"] = active_set["id"]
            set_operations = active_set.setdefault("operation_ids", {})
            if operation_id is None:
                operation_id = set_operations.get(operation) or operations.get(operation) or str(uuid.uuid4())
            previous = set_operations.get(operation)
            if previous is not None and previous != operation_id:
                raise ResourceError("public lifecycle operation id changed")
            prior_ids = {value for item in operation_sets if item is not active_set
                         for value in item.get("operation_ids", {}).values()}
            other_ids = {value for name, value in operations.items() if name not in LIFECYCLE_OPERATIONS}
            if ((operation_id in set_operations.values() and previous != operation_id)
                    or operation_id in prior_ids or operation_id in other_ids):
                raise ResourceError("public lifecycle operation id cannot be reused across actions")
            set_operations[operation] = operation_id
            operations[operation] = operation_id
        else:
            if operation_id is None:
                operation_id = operations.get(operation) or str(uuid.uuid4())
            previous = operations.get(operation)
            if previous is not None and previous != operation_id:
                raise ResourceError("public lifecycle operation id changed")
            operations[operation] = operation_id
    if state is not None:
        entry["state"] = state
        operation_set = next((item for item in entry.get("operation_sets", [])
                              if item.get("id") == entry.get("active_operation_set")), None)
        if operation_set is not None and state == "active" and "restore" in operation_set["operation_ids"]:
            operation_set["state"] = "restored"
            entry["active_operation_set"] = None
        elif operation_set is not None and state == "removed":
            operation_set["state"] = "removed"
            entry["active_operation_set"] = None
    _atomic_json(manifest_path(root), data)
    return dict(entry)


def uninstall_plan(root, *, purge_data=False):
    """Return an explicit dry-run plan; no host or remote changes are made."""
    return uninstall_plan_from_manifest(load_manifest(root), purge_data=purge_data)


def uninstall_plan_from_manifest(data, *, purge_data=False):
    actions = {"quiesce": [], "drain": [], "stop": [], "unregister": [], "delete": [],
               "preserve": [], "unknown": []}
    for row in data["resources"]:
        kind, identity = row["kind"], row["identity"]
        if row.get("state", "planned") in {"planned", "blocked"}:
            actions["unknown"].append(row)
        if row["disposition"] == "external":
            actions["preserve"].append(row)
        elif row["disposition"] == "preserve" and not purge_data:
            actions["preserve"].append(row)
        elif row["disposition"] == "preserve" and purge_data:
            actions["delete"].append(row)
        elif kind == "launchd":
            actions["stop"].append(row)
            actions["delete"].append(row)
        elif kind in {"agent_application", "agent_source", "scheduler_registration"}:
            actions["quiesce"].append(row)
            actions["drain"].append(row)
            actions["unregister"].append(row)
        else:
            actions["delete"].append(row)
    actions["unregister"].sort(key=lambda row: {"agent_source": 0, "agent_application": 1,
                                                "scheduler_registration": 2}.get(row["kind"], 3))
    actions["quiesce"].sort(key=lambda row: {"scheduler_registration": 0, "agent_application": 1,
                                              "agent_source": 2}.get(row["kind"], 3))
    actions["drain"].sort(key=lambda row: {"scheduler_registration": 0, "agent_application": 1,
                                            "agent_source": 2}.get(row["kind"], 3))
    actions["preserve"].extend([
        {"kind": "remote_repository", "identity": {"repository": data["repository"]}},
        {"kind": "shared_host_services", "identity": {"scope": "host-wide"}},
    ])
    return {"schema": 1, "repository": data["repository"], "root": data["root"],
            "mode": "purge" if purge_data else "preserve-data", "state": data["state"], **actions}


def execute_uninstall(root, plan, handlers, *, lifecycle_gate=None):
    """Run a reviewed resource plan in order and journal each idempotent step.

    Host/remote handlers must verify exact ownership before mutating anything.
    A failure leaves the journal resumable and never advances later resources.
    """
    data = load_manifest(root, expected_repository=plan.get("repository"))
    if plan.get("root") != data["root"] or plan.get("mode") not in {"preserve-data", "purge"}:
        raise ResourceError("uninstall plan identity changed")
    record(root, state="uninstalling")
    try:
        if lifecycle_gate is not None:
            # Fence and drain all shared public automation before unregistering,
            # stopping services, or deleting any application-owned resource.
            lifecycle_gate(load_manifest(root), plan)
        for phase in ("unregister", "stop", "delete", "preserve"):
            for row in plan.get(phase, []):
                kind, identity = row.get("kind"), row.get("identity")
                if kind not in RESOURCE_KINDS:
                    # Descriptive entries such as the remote repo are never actionable.
                    continue
                current = load_manifest(root)
                manifest_row = next((item for item in current["resources"]
                                     if item["kind"] == kind and item["identity"] == identity), None)
                if manifest_row is None:
                    raise ResourceError("uninstall resource is no longer registered")
                if manifest_row.get("state") == "removed":
                    continue
                if manifest_row.get("state") == "preserved" and not (
                        plan["mode"] == "purge" and kind in {"path", "credential"}):
                    continue
                if phase == "preserve":
                    record(root, resource=identity, kind=kind, resource_state="preserved")
                    continue
                handler = handlers.get(kind)
                if handler is None:
                    raise ResourceError(f"no safe uninstall handler for {kind}")
                outcome = handler(row, phase)
                if outcome not in {"removed", "preserved"}:
                    raise ResourceError(f"uninstall handler did not confirm {kind}")
                record(root, resource=identity, kind=kind, resource_state=outcome)
        record(root, state="uninstalled")
        return load_manifest(root)
    except Exception as exc:
        try:
            record(root, state="uninstall_failed", error=type(exc).__name__ + ": " + str(exc))
        except Exception:
            pass
        raise

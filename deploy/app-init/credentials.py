"""Credential slot vault for the protected maintenance service (W09-B1).

Root-only storage and consumer deployment for the three external GitHub PATs
configured through the trusted entry (web_pat / forge_pat / macci_pat).
Internal scoped tokens (controller/application/executor/macci) are issued by
the agent service itself and appear here only as status projections.

Frozen review contracts implemented here (subset for this sub-delivery):
- secrets live in root-owned 0600 files, never in a candidate-readable
  database; the registry stores metadata and a verification digest only;
- generation + compare-and-set on every write; activation is atomic per
  consumer file; a failed multi-consumer deployment rolls back to the
  previous generation file while it is still within its retiring window;
- revocation (disable) never revives a previous generation;
- consumer paths are fixed at authorize time inside the policy, never taken
  from a request; write verification is never claimed without a real probe.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler

SLOT_ROOT = Path("/private/var/db/base-credentials")
EXTERNAL_SLOTS = ("web_pat", "forge_pat", "macci_pat",
                  "notify_smtp", "notify_wecom", "notify_webhook")
INTERNAL_SLOTS = ("controller", "application", "executor", "macci_scoped")
TOKEN = re.compile(r"\A(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\Z")
# A local Gitea access token is exactly 40 lowercase hex characters; the
# provider is explicit configuration, never guessed from the value.
GITEA_TOKEN = re.compile(r"\A[0-9a-f]{40}\Z")
GITHUB_SLOTS = ("web_pat", "forge_pat", "macci_pat")
NOTIFY_VALUE = re.compile(r"\A[^\x00-\x1f\x7f]{8,2048}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")


class CredentialError(RuntimeError):
    pass


def slot_root():
    return SLOT_ROOT


def _root_ok():
    return bool(os.environ.get("CREDENTIAL_TEST")) or os.geteuid() == 0


def _private(path, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        return False
    return ((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and (info.st_uid == 0 or _root_ok()) and not (info.st_mode & 0o077))


def registry_path():
    return SLOT_ROOT / "registry.json"


def secret_path(slot, generation):
    return SLOT_ROOT / "secrets" / f"{slot}.{generation}"


def read_registry():
    try:
        fd = os.open(registry_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise CredentialError(f"credential registry unreadable: {error}") from None
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or (info.st_uid != 0 and not _root_ok())
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise CredentialError("unsafe credential registry")
        data = json.load(stream)
    if (not isinstance(data, dict) or data.get("schema") != 1
            or not isinstance(data.get("slots"), dict)):
        raise CredentialError("invalid credential registry")
    for name, entry in data["slots"].items():
        if (name not in EXTERNAL_SLOTS or not isinstance(entry, dict)
                or type(entry.get("generation")) is not int or entry["generation"] < 0
                or not ((entry.get("digest") == "" and entry["generation"] == 0)
                        or SHA.fullmatch(str(entry.get("digest", ""))))
                or not isinstance(entry.get("consumers"), list)
                or not all(isinstance(item, dict) and isinstance(item.get("path"), str)
                           and isinstance(item.get("owner_uid"), int)
                           and item.get("kind") in {"token_file", "env_file"}
                           and item.get("activate") in {"atomic_replace", "bounded_restart"}
                           for item in entry["consumers"])):
            raise CredentialError(f"invalid credential slot {name!r}")
    return data


def write_registry(data):
    staged = SLOT_ROOT / ".registry.staging"
    staged.write_text(json.dumps(data, sort_keys=True, indent=1))
    os.chmod(staged, 0o600)
    os.replace(staged, registry_path())
    fd = os.open(SLOT_ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def initialize(consumers):
    """One-time vault bootstrap with the authorize-time consumer bindings."""
    SLOT_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _private(SLOT_ROOT, directory=True):
        raise CredentialError("unsafe credential vault root")
    (SLOT_ROOT / "secrets").mkdir(mode=0o700, exist_ok=True)
    if not _private(SLOT_ROOT / "secrets", directory=True):
        raise CredentialError("unsafe credential secrets directory")
    if registry_path().exists():
        raise CredentialError("credential vault already initialized")
    slots = {}
    for name in EXTERNAL_SLOTS:
        slots[name] = {"generation": 0, "digest": "", "source": "", "verified": "unknown",
                       "disabled": False, "consumers": list(consumers.get(name, []))}
    write_registry({"schema": 1, "slots": slots})


def validate_consumer(item):
    if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
        raise CredentialError("invalid consumer binding")
    if item.get("kind") not in {"token_file", "env_file"}:
        raise CredentialError("unsupported consumer kind")
    if item.get("activate") not in {"atomic_replace", "bounded_restart"}:
        raise CredentialError("unsupported consumer activation")
    if not isinstance(item.get("owner_uid"), int) or not 0 <= item["owner_uid"] < 2**32:
        raise CredentialError("invalid consumer owner uid")
    if item.get("activate") == "bounded_restart" and not isinstance(item.get("restart_command"), str):
        raise CredentialError("bounded restart requires a fixed restart command")
    return item


def _replace_consumer_file(target, content, owner_uid):
    """Atomic owner-scoped replacement of one consumer file."""
    target = Path(target)
    if ".." in target.parts or not target.is_absolute():
        raise CredentialError("consumer path must be an absolute registered path")
    staged = target.parent / ("." + target.name + "." + os.urandom(6).hex())
    staged.write_text(content)
    os.chown(staged, owner_uid, -1)
    os.chmod(staged, 0o600)
    os.replace(staged, target)
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def store(slot, value, expected_generation, source):
    """CAS store + multi-consumer activation with bounded rollback.

    Consumer bindings come from the authorize-time registry only; a request
    can never override paths, owners or activation."""
    if slot not in EXTERNAL_SLOTS:
        raise CredentialError("slot is not an external PAT slot")
    value = str(value).strip()
    if slot in GITHUB_SLOTS:
        provider = str(os.getenv("APP_FORGE_PROVIDER", "")).strip().lower()
        pattern = GITEA_TOKEN if provider == "gitea" else TOKEN
    else:
        pattern = NOTIFY_VALUE
    if not pattern.fullmatch(value):
        raise CredentialError("token format is invalid")
    data = read_registry()
    entry = data["slots"][slot]
    if entry.get("disabled"):
        raise CredentialError("slot is disabled; a fresh authorization is required")
    if expected_generation is None:
        if entry["generation"] != 0:
            raise CredentialError("slot already has an active generation")
    elif type(expected_generation) is not int or expected_generation != entry["generation"]:
        raise CredentialError("generation mismatch; the slot changed concurrently")
    digest = hashlib.sha256(value.encode()).hexdigest()
    if digest == entry["digest"] and entry["generation"]:
        return {"slot": slot, "generation": entry["generation"], "status": "unchanged"}
    generation = entry["generation"] + 1
    consumers = [validate_consumer(item) for item in entry["consumers"]]
    (SLOT_ROOT / "secrets").mkdir(mode=0o700, exist_ok=True)
    staged = secret_path(slot, generation)
    staged.write_text(value)
    os.chmod(staged, 0o600)
    deployed = []
    previous = entry["generation"]
    try:
        for item in consumers:
            _replace_consumer_file(item["path"], value, item["owner_uid"])
            deployed.append(item["path"])
            if item["activate"] == "bounded_restart":
                result = subprocess.run(item["restart_command"].split(), capture_output=True,
                                        text=True, timeout=60, check=False,
                                        stdin=subprocess.DEVNULL)
                if result.returncode:
                    raise CredentialError("consumer restart refused the new credential")
        entry.update({"generation": generation, "digest": digest, "source": source,
                      "verified": "unknown", "disabled": False})
        write_registry(data)
        if previous:
            retiring = secret_path(slot, previous)
            if retiring.exists():
                retiring.chmod(0o600)
                retiring.rename(retiring.with_name(retiring.name + ".retiring"))
        return {"slot": slot, "generation": generation, "status": "stored",
                "consumers": len(consumers)}
    except (OSError, CredentialError, subprocess.SubprocessError) as error:
        # Bounded rollback: restore the previous generation file where it
        # still exists; a first store removes its partial deployments.
        for path in deployed:
            try:
                if previous:
                    _replace_consumer_file(path, secret_path(slot, previous).read_text(),
                                           consumers[deployed.index(path)]["owner_uid"])
                else:
                    Path(path).unlink(missing_ok=True)
            except (OSError, ValueError):
                continue
        staged.unlink(missing_ok=True)
        raise CredentialError(f"activation failed: {error}") from None


def public_status():
    """Redacted slot projection for the web UI: names, generations, health and
    provider only — never a secret, a path or a digest."""
    data = read_registry()
    provider = str(os.getenv("APP_FORGE_PROVIDER", "")).strip().lower() or "github"
    return {"schema": 1, "provider": provider,
            "slots": [{"slot": name,
                       "generation": entry["generation"],
                       "source": str(entry.get("source", ""))[:120],
                       "verified": str(entry.get("verified", "unknown"))[:40],
                       "disabled": bool(entry.get("disabled")),
                       "configured": bool(entry["generation"])}
                      for name, entry in sorted(data["slots"].items())]}


def write_public_status(path):
    """Publish the redacted projection to a web-readable file (0644)."""
    target = Path(path)
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    staged = target.parent / ("." + target.name + "." + os.urandom(6).hex())
    staged.write_text(json.dumps(public_status(), ensure_ascii=False, sort_keys=True),
                      encoding="utf-8")
    os.chmod(staged, 0o644)
    os.replace(staged, target)
    return {"written": str(target)}


def verify(slot, consumers):
    """Real read-only probe for GitHub PAT slots; notification secrets are
    verified by their channel test delivery, never by a GitHub probe."""
    if slot not in EXTERNAL_SLOTS:
        raise CredentialError("slot is not an external PAT slot")
    data = read_registry()
    entry = data["slots"][slot]
    if not entry["generation"]:
        raise CredentialError("slot has no stored credential")
    secret = secret_path(slot, entry["generation"]).read_text().strip()
    if slot not in GITHUB_SLOTS:
        # The channel test delivery is the authoritative verification; a
        # GitHub probe against an SMTP password would be a false signal.
        entry["verified"] = "stored"
        write_registry(data)
        return {"slot": slot, "generation": entry["generation"], "verified": "stored"}
    provider = str(os.getenv("APP_FORGE_PROVIDER", "")).strip().lower()
    base = str(os.getenv("APP_FORGE_BASE_URL", "https://api.github.com")).strip().rstrip("/")
    if provider == "gitea":
        request = Request(base + "/user",
                          headers={"Authorization": "token " + secret,
                                   "Accept": "application/json",
                                   "User-Agent": "base-credential-verify"})
    else:
        request = Request(base + "/user",
                          headers={"Authorization": "Bearer " + secret,
                                   "Accept": "application/vnd.github+json",
                                   "User-Agent": "base-credential-verify"})
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=20) as response:
            result = json.loads(response.read(4097))
        if not isinstance(result, dict) or "login" not in result:
            raise CredentialError("unexpected verification response")
        entry["verified"] = "authenticated"
        write_registry(data)
        return {"slot": slot, "generation": entry["generation"], "verified": "authenticated",
                "login": str(result.get("login"))[:80]}
    except HTTPError as error:
        entry["verified"] = "http_" + str(error.code)
        write_registry(data)
        return {"slot": slot, "generation": entry["generation"],
                "verified": entry["verified"], "error": "http_" + str(error.code)}
    except (URLError, OSError, ValueError, UnicodeDecodeError) as error:
        entry["verified"] = "network_error"
        write_registry(data)
        return {"slot": slot, "generation": entry["generation"], "verified": "network_error",
                "error": type(error).__name__}


def disable(slot, reason):
    """Disable a slot; consumers lose the deployed file, revocation is final."""
    if slot not in EXTERNAL_SLOTS:
        raise CredentialError("slot is not an external PAT slot")
    data = read_registry()
    entry = data["slots"][slot]
    if entry["disabled"]:
        return {"slot": slot, "status": "already_disabled"}
    entry["disabled"] = True
    entry["verified"] = "revoked"
    write_registry(data)
    removed = []
    for item in entry["consumers"]:
        try:
            Path(item["path"]).unlink(missing_ok=True)
            removed.append(item["path"])
        except OSError:
            continue
    return {"slot": slot, "status": "disabled", "reason": str(reason)[:120], "consumers": removed}


def status(slot=None):
    """Metadata projection; never includes secret values or files."""
    data = read_registry()
    if slot:
        if slot not in EXTERNAL_SLOTS:
            raise CredentialError("unknown slot")
        entry = data["slots"][slot]
        return {slot: {key: entry[key] for key in ("generation", "source", "verified", "disabled")}}
    return {name: {"generation": entry["generation"], "source": entry["source"],
                   "verified": entry["verified"], "disabled": entry["disabled"]}
            for name, entry in data["slots"].items()}

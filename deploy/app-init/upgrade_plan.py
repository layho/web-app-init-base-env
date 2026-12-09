"""Deterministic, read-only three-way foundation upgrade planner.

Inputs are old/new *rendered* app templates and tracked app commit blobs.
Never execute a template, change a checkout, publish a ref or modify a database.
The next coordinator must verify the sources are accepted foundation commits.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory

MAX_FILE = 8 * 1024 * 1024
PROTECTED = {".app-init.json", "README.md", "app/project_info.json", "app/release_notes.json"}
GUIDE_KEYS = ("operating_guide", "development_loop")
_ABSENT = object()
ROOT_FILES = {".gitignore", "requirements.txt", "frontend/index.html", "frontend/package.json",
              "deploy/macci/preview_journal.py",
              "frontend/package-lock.json", "frontend/tsconfig.json", "frontend/vite.config.ts"}
APP_OWNED_PREFIXES = ("app_modules/", "frontend/src/app-modules/", "migrations/modules/")
MODULE_SEEDS = {"app_modules/__init__.py", "app_modules/registry.py"}
PREFIXES = ("app/", "frontend/src/", "frontend/tests/", "scripts/", "deploy/macmini/", "migrations/", "tests/")


def app_owned(path):
    return isinstance(path, str) and path.casefold().startswith(APP_OWNED_PREFIXES)


def managed(path):
    p = PurePosixPath(path)
    if (not path or p.is_absolute() or ".." in p.parts or p.as_posix() != path
            or app_owned(path) or path in PROTECTED or any(x.startswith(".") for x in p.parts if path != ".gitignore")
            or any(x in {"__pycache__", "node_modules", "dist", "logs", "data", "secrets"} for x in p.parts)
            or p.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12"}):
        return False
    if p.suffix in {".mjs", ".mts"}:
        return path.startswith(("frontend/src/", "frontend/tests/"))
    return path in ROOT_FILES or (path.startswith(PREFIXES) and p.suffix in {".py", ".ts", ".tsx", ".css", ".json", ".sql", ".sh", ".html", ".md"})


def refresh_project_guide(current, old_rendered, new_rendered):
    """Return updated bytes, the original bytes, or None.

    A foundation-owned guide key is replaced only when that key changed in the
    new render and the application still has the previous value. A key the
    foundation did not change keeps the application's text, including a local
    edit. A key the new template omits stays as the application left it.
    Name, summary, tasks, and every other key stay. None means a changed guide
    key was customized, or the documents are not safe to rewrite. The path
    stays outside the managed planner set.
    """
    if not all(isinstance(item, (bytes, bytearray)) for item in (current, old_rendered, new_rendered)):
        return None
    try:
        app = json.loads(current)
        old = json.loads(old_rendered)
        new = json.loads(new_rendered)
    except (UnicodeError, json.JSONDecodeError, TypeError):
        return None
    if not all(isinstance(doc, dict) for doc in (app, old, new)):
        return None
    changed = False
    for key in GUIDE_KEYS:
        if key not in new:
            continue
        new_value = new[key]
        old_value = old[key] if key in old else _ABSENT
        if old_value == new_value:
            continue
        current_value = app[key] if key in app else _ABSENT
        if current_value == new_value:
            continue
        if current_value != old_value:
            return None
        app[key] = new_value
        changed = True
    if not changed:
        return bytes(current)
    return (json.dumps(app, ensure_ascii=False, indent=2) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


@dataclass(frozen=True)
class Decision:
    path: str
    action: str
    reason: str
    old: bytes | None
    new: bytes | None
    local: bytes | None
    result: bytes | None = None

    def summary(self):
        return {"path": self.path, "action": self.action, "reason": self.reason,
                "old_sha256": digest(self.old), "new_sha256": digest(self.new),
                "app_sha256": digest(self.local), "result_sha256": digest(self.result)}


def merge_text(old, new, local):
    if any(b"\0" in data for data in (old, new, local)):
        return None
    try:
        for data in (old, new, local):
            data.decode("utf-8")
    except UnicodeError:
        return None
    with TemporaryDirectory(prefix="foundation-merge-") as folder:
        paths = [Path(folder) / name for name in ("app", "old", "new")]
        for path, data in zip(paths, (local, old, new)):
            path.write_bytes(data)
        proc = subprocess.run(["git", "merge-file", "-p", *map(str, paths)],
                              capture_output=True, timeout=30)
        if proc.returncode != 0:
            return None
        return proc.stdout


# Only this already-templated host script may be resolved automatically.
# Runtime installers, service launchers other than manage.sh, and SQL migrations
# retain mandatory review; never auto-delete any host file.
SAFE_HOST_MERGE = frozenset({"deploy/macmini/manage.sh"})
HOST_IDENTITY_KEYS = ("LABEL_PREFIX", "PORT", "TRACK_BRANCH", "EXPECTED_ORIGIN")


_DEFAULT_BRANCH = "main"
_FALLBACK_BRANCH = '"${TRACK_BRANCH:-main}"'


def _exact_assignment(content, key):
    """Return the one unindented KEY=value line. Do not strip the value.

    Split only on LF. CR and Unicode line separators stay in the line so they
    cannot compare equal to a value Bash would keep.
    """
    import re
    if not isinstance(content, (bytes, bytearray)):
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        return None
    found = None
    # A raw-string \u2028 is the letters u2028, not the line separator.
    separators = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    pattern = re.escape(key) + "=[^" + separators + "]+"
    prefix = key + "="
    for line in text.split("\n"):
        if not line.startswith(prefix):
            continue
        # Bash still runs this assignment when a separator hides it from fullmatch.
        if found is not None or re.fullmatch(pattern, line) is None:
            return None
        found = line
    return found


def _physical_lines(content):
    """Split on LF only. Do not join a backslash or decode $'...'.

    Bash keeps the next line when a trailing backslash sits in a comment, and
    it keeps $'...' inside one word. Joining or decoding those forms lets the
    next command look like a comment or plain echo.
    """
    if not isinstance(content, (bytes, bytearray)):
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        return None
    return text.split("\n")


_OLD_ORIGIN_CHECK = '  test "$APP_PUBLIC_ORIGIN" = "$EXPECTED_ORIGIN" || { log \'Wrong origin\'; exit 1; }'
_NEW_ORIGIN_CHECK = '  test "$APP_PUBLIC_ORIGIN" = "$expected_origin" || { log \'Wrong origin\'; exit 1; }'
_FEEDBACK_PREVIEW = (
    '    if test "${TRACK_BRANCH:-main}" = preview; then',
    "      export APP_PREVIEW_FEEDBACK=1",
    "    fi",
)
_OLD_APP_FETCH = (
    "  # Preview auto-deploy accepts the canonical GitHub remote or the one loopback",
    "  # foundation repository. The display host and the contract fixture stay rejected.",
    '  if test "${TRACK_BRANCH:-}" = preview; then',
    '    case "$origin" in',
    "      git@github.com:layho/web-app-init-base-env.git|https://github.com/layho/web-app-init-base-env.git|http://127.0.0.1:3000/layho/web-app-init-base-env.git) ;;",
    "      *)",
    "        UPDATE_DETAIL=repository_access",
    "        log 'Preview origin is not the canonical repository'",
    "        return 1",
    "        ;;",
    "    esac",
    "  fi",
)
_APP_REPO_PREFIX = '  local app_repo="'
_APP_REPO_SUFFIX = '" app_base="${APP_FORGE_BASE_URL:-}"'
_REPO_VALUE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
_ORIGIN_HOST = re.compile(
    r'EXPECTED_ORIGIN="https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"\Z')


def _replace_span(lines, old, new):
    """Replace one exact contiguous span. Leave the list unchanged when absent."""
    if not old:
        return lines
    width = len(old)
    found = None
    for index in range(len(lines) - width + 1):
        if tuple(lines[index:index + width]) != old:
            continue
        if found is not None:
            return None
        found = index
    if found is None:
        return lines
    return lines[:found] + list(new) + lines[found + width:]


def _origin_host(lines):
    found = None
    for line in lines:
        match = _ORIGIN_HOST.fullmatch(line)
        if match is None:
            continue
        if found is not None:
            return None
        found = match.group(1)
    return found


def _rendered_app_repo(lines):
    found = None
    for line in lines:
        if not (line.startswith(_APP_REPO_PREFIX) and line.endswith(_APP_REPO_SUFFIX)):
            continue
        if found is not None:
            return None
        found = line[len(_APP_REPO_PREFIX):-len(_APP_REPO_SUFFIX)]
    if found is None or _REPO_VALUE.fullmatch(found) is None:
        return None
    return found


def _preview_port_block(host):
    return [
        'if test -n "${APP_INIT_PORT:-}"; then',
        '  test "${TRACK_BRANCH:-main}" = preview && test "${APP_BASE_PREVIEW:-0}" != 1 &&',
        '    [[ "$APP_INIT_PORT" =~ ^[0-9]{5}$ ]] &&',
        '    test "$APP_INIT_PORT" -ge 18000 && test "$APP_INIT_PORT" -lt 29000 || {',
        "      echo 'Unsafe application Preview port' >&2",
        "      exit 2",
        "    }",
        '  PORT="$APP_INIT_PORT"',
        '  LABEL_PREFIX="$LABEL_PREFIX.preview"',
        "fi",
        'expected_origin="$EXPECTED_ORIGIN"',
        'if test "$TRACK_BRANCH" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then',
        f'  expected_origin="https://pre-{host}"',
        "fi",
    ]


def _app_fetch_block(repo):
    return [
        "  # Generated apps use their own repository and existing path-scoped credentials.",
        f'  local app_repo="{repo}" app_base="${{APP_FORGE_BASE_URL:-}}"',
        '  if test "${TRACK_BRANCH:-}" = preview && test "${APP_BASE_PREVIEW:-0}" != 1; then',
        '    case "${APP_FORGE_PROVIDER:-github}" in',
        "      gitea)",
        '        if [[ ! "$app_base" =~ ^http://127[.]0[.]0[.]1:[0-9]{1,5}/api/v1$ ]] ||',
        '           test "$origin" != "${app_base%/api/v1}/$app_repo.git"; then',
        "          UPDATE_DETAIL=repository_access",
        "          log 'Application Preview origin mismatch'",
        "          return 1",
        "        fi",
        "        transport+=(-c http.proxy= -c http.followRedirects=false -c credential.useHttpPath=true)",
        "        bypass='localhost,127.0.0.1,::1'",
        "        ;;",
        "      github)",
        '        if test "$origin" != "https://github.com/$app_repo.git" &&',
        '           test "$origin" != "git@github.com:$app_repo.git"; then',
        "          UPDATE_DETAIL=repository_access",
        "          log 'Application Preview origin mismatch'",
        "          return 1",
        "        fi",
        "        ;;",
        "      *) UPDATE_DETAIL=repository_access; return 1 ;;",
        "    esac",
        '  elif test "${TRACK_BRANCH:-}" = preview; then',
        '    case "$origin" in',
        "      git@github.com:layho/web-app-init-base-env.git|https://github.com/layho/web-app-init-base-env.git|http://127.0.0.1:3000/layho/web-app-init-base-env.git) ;;",
        "      *)",
        "        UPDATE_DETAIL=repository_access",
        "        log 'Preview origin is not the canonical repository'",
        "        return 1",
        "        ;;",
        "    esac",
        "  fi",
    ]


def _upgrade_known_host(lines, result_lines):
    """Apply only the reviewed manage.sh upgrades. None means the shape is unsafe.

    The application label, port, and origin lines are not rewritten here.
    A generated app may gain the preview port block, the derived preview
    origin, the app-repository fetch check, and may drop the retired preview
    feedback export. Anything else stays review.
    """
    host = _origin_host(lines)
    if host is None or _origin_host(result_lines) != host:
        return None
    repo = _rendered_app_repo(result_lines)
    if repo is None:
        repo = _rendered_app_repo(lines)
    upgraded = list(lines)
    fallback = "TRACK_BRANCH=" + _FALLBACK_BRANCH
    if fallback in result_lines:
        upgraded = _replace_span(upgraded, ("TRACK_BRANCH=" + _DEFAULT_BRANCH,), (fallback,))
        if upgraded is None:
            return None
    block = tuple(_preview_port_block(host))
    if block in _windows(result_lines, len(block)) and block not in _windows(upgraded, len(block)):
        agent = 'AGENT_DIR="$HOME/Library/LaunchAgents"'
        indexes = [index for index, line in enumerate(upgraded) if line == agent]
        if len(indexes) != 1:
            return None
        at = indexes[0]
        upgraded = upgraded[:at] + list(block) + upgraded[at:]
    if _NEW_ORIGIN_CHECK in result_lines:
        upgraded = _replace_span(upgraded, (_OLD_ORIGIN_CHECK,), (_NEW_ORIGIN_CHECK,))
        if upgraded is None:
            return None
    if _FEEDBACK_PREVIEW not in _windows(result_lines, len(_FEEDBACK_PREVIEW)):
        upgraded = _replace_span(upgraded, _FEEDBACK_PREVIEW, ())
        if upgraded is None:
            return None
    if repo is not None and tuple(_app_fetch_block(repo)) in _windows(result_lines, len(_app_fetch_block(repo))):
        upgraded = _replace_span(upgraded, _OLD_APP_FETCH, tuple(_app_fetch_block(repo)))
        if upgraded is None:
            return None
    return upgraded


def _windows(lines, width):
    return {tuple(lines[index:index + width]) for index in range(len(lines) - width + 1)}


def _assignment_preserved(current, result):
    """Allow the branch spelling and the reviewed preview-origin script edits.

    A blank line, comment, or echo can split a join, an ``&&`` list, or a
    here-document. Those edits are not one of the known foundation upgrades
    and stay review. The application's label, port, and main origin cannot
    move, and the preview origin has to be ``pre-`` plus that same host.
    """
    current_lines = _physical_lines(current)
    result_lines = _physical_lines(result)
    if current_lines is None or result_lines is None:
        return False
    upgraded = _upgrade_known_host(current_lines, result_lines)
    return upgraded == result_lines


def _exact_branch_line(content):
    """Return the one unindented TRACK_BRANCH line, with no whitespace folding."""
    return _exact_assignment(content, "TRACK_BRANCH")


def _stable_identity_lines(content):
    """Exact label, port, and origin lines. NBSP survives str.strip()."""
    lines = {key: _exact_assignment(content, key) for key in HOST_IDENTITY_KEYS if key != "TRACK_BRANCH"}
    if any(value is None for value in lines.values()):
        return None
    return lines


def _identity_preserved(current, result, original_line, result_line):
    """Keep the application's exact label, port, and origin lines.

    host_identity() strips the RHS, so an NBSP-prefixed port compares equal
    while the shell keeps that byte. Only the exact branch fallback is allowed.
    """
    current_lines = _stable_identity_lines(current)
    result_lines = _stable_identity_lines(result)
    if current_lines is None or result_lines is None or current_lines != result_lines:
        return False
    if original_line == result_line:
        return True
    return (original_line == "TRACK_BRANCH=" + _DEFAULT_BRANCH
            and result_line == "TRACK_BRANCH=" + _FALLBACK_BRANCH)


def _replace_unindented_branch(content, rhs):
    """Rewrite the single top-level TRACK_BRANCH assignment.

    Indented preview and acceptance overrides stay byte-for-byte.
    """
    import re
    lines = content.decode("utf-8").splitlines(keepends=True)
    found = None
    for index, line in enumerate(lines):
        bare = line.rstrip("\r\n")
        if not re.fullmatch(r"TRACK_BRANCH=[^\r\n]+", bare):
            continue
        if found is not None:
            return None
        found = index
        lines[index] = "TRACK_BRANCH=" + rhs + line[len(bare):]
    if found is None:
        return None
    return "".join(lines).encode("utf-8")


def _align_default_branch_spelling(old, new, current):
    """Separate a default-main spelling change from adjacent instance lines.

    Generated applications replace the label, port, and origin on the lines
    next to TRACK_BRANCH. A three-way merge then conflicts the whole block
    even when the template only changes ``TRACK_BRANCH=main`` into the
    equivalent ``${TRACK_BRANCH:-main}`` fallback. Align that one line before
    merging. A custom branch, a retargeted port, label, or origin, or a second
    top-level assignment is left for the normal conflict path.
    """
    old_lines = _stable_identity_lines(old)
    new_lines = _stable_identity_lines(new)
    current_lines = _stable_identity_lines(current)
    old_line, new_line, current_line = (_exact_branch_line(old), _exact_branch_line(new),
                                        _exact_branch_line(current))
    if not old_lines or not new_lines or not current_lines or old_lines != new_lines:
        return old, current
    if (old_line != "TRACK_BRANCH=" + _DEFAULT_BRANCH
            or current_line != "TRACK_BRANCH=" + _DEFAULT_BRANCH
            or new_line != "TRACK_BRANCH=" + _FALLBACK_BRANCH):
        return old, current
    aligned_old = _replace_unindented_branch(old, _FALLBACK_BRANCH)
    aligned_current = _replace_unindented_branch(current, _FALLBACK_BRANCH)
    if aligned_old is None or aligned_current is None:
        return old, current
    return aligned_old, aligned_current


def host_identity(content):
    """Protect the real deployed app's instance-specific service settings."""
    import re
    if content is None:
        return None
    lines = content.decode("utf-8", "strict").splitlines()
    values = {}
    for key in HOST_IDENTITY_KEYS:
        matches = [line for line in lines if re.fullmatch(key + r"=[^\r\n]+", line)]
        if len(matches) != 1:
            return None
        values[key] = matches[0].split("=", 1)[1].strip()
    return values


def resolve_host_script(path, old, new, current):
    """Only syntactically safe, identity-preserving, provable three-way changes.

    A conflict, local deletion, changed app identity, or unrecognized host
    script is never patched silently. Runs bash syntax checking only, not code.
    """
    if path not in SAFE_HOST_MERGE or old is None or new is None or current is None:
        return None
    if any(b"\0" in data for data in (old, new, current)):
        return None
    try:
        original_line = _exact_branch_line(current)
        if _stable_identity_lines(current) is None or original_line is None:
            return None
        old_merge, current_merge = _align_default_branch_spelling(old, new, current)
        result = new if current_merge == old_merge else merge_text(old_merge, new, current_merge)
        if result is None or not _identity_preserved(
                current, result, original_line, _exact_branch_line(result)):
            return None
        if not _assignment_preserved(current, result):
            return None
        result.decode("utf-8", "strict")
    except (UnicodeError, ValueError):
        return None
    # -n validates syntax without running installer commands or making writes.
    try:
        check = subprocess.run(["bash", "-n"], input=result, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result if check.returncode == 0 else None


def plan(old, new, app):
    """Only paths owned by the rendered templates are eligible; preserve app-only files."""
    decisions = []
    for path in sorted(old.keys() | new.keys()):
        if not managed(path):
            continue
        before, after, current = old.get(path), new.get(path), app.get(path)
        if before == after or current == after:
            continue
        if path in SAFE_HOST_MERGE and before != after:
            result = resolve_host_script(path, before, after, current)
            if result is None:
                action, reason = "review", "host script requires review: unsafe merge or changed instance settings"
            else:
                action = "replace" if current == before else "merge"
                reason = "verified host script three-way merge, bash syntax and app identity"
        elif path.startswith(("deploy/macmini/", "migrations/")) or after is None:
            action, reason, result = "review", "host/migration/deletion requires explicit review", None
        elif path == "app/verify.py" and before is None and current is not None:
            # Generated applications own their narrow quality-gate adapter.
            # Preserve it only when it is the reviewed application stub, not an
            # arbitrary file; upstream changes to the foundation verifier then
            # remain a normal review/conflict.
            if (b"R-APP-CI" in current and b"class Snapshot" in current
                    and b"necessary_failures" in current):
                action, reason, result = "keep", "application-owned quality gate", None
            else:
                action, reason, result = "conflict", "overlapping add or local removal", None
        elif current == before:
            action, reason, result = ("add" if before is None else "replace"), "app matches old template", after
        elif before is None or current is None:
            action, reason, result = "conflict", "overlapping add or local removal", None
        else:
            result = merge_text(before, after, current)
            if result is None:
                action, reason = "conflict", "overlapping or non-text edits"
            else:
                action, reason = "merge", "non-overlapping three-way merge"
        decisions.append(Decision(path, action, reason, before, after, current, result))
    return decisions


def module_seed_snapshot(root):
    """Read only exact starter files; never adopt business content as templates."""
    root = Path(root).resolve(strict=True)
    result = {}
    for relative in sorted(MODULE_SEEDS):
        path = root / relative
        if not path.exists() and not path.is_symlink():
            continue
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
            raise ValueError("Unsafe application module seed: " + relative)
        result[relative] = path.read_bytes()
    return result


def module_seed_decisions(new_seeds, observed):
    """Seed missing files once; an existing exact path is always app-owned."""
    if not set(new_seeds).issubset(MODULE_SEEDS):
        raise ValueError("Unexpected application module seed")
    decisions = []
    for path, content in sorted(new_seeds.items()):
        if path in observed:
            if observed[path] not in {"100644", "100755"}:
                raise ValueError("Non-regular application module seed: " + path)
            continue
        if any(other.casefold() == path.casefold() or other.casefold().startswith(path.casefold()+"/") or path.casefold().startswith(other.casefold()+"/") for other in observed):
            raise ValueError("Application module seed path collision: " + path)
        decisions.append(Decision(path, "add", "initialize missing app-owned module seed", None, content, None, content))
    return decisions


def generated_snapshot(root):
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Template snapshot is not a directory")
    result = {}
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"__pycache__", "node_modules", "dist", "logs", "data", "secrets"}]
        for name in names:
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            if not managed(relative):
                continue
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
                raise ValueError("Unsafe generated file: " + relative)
            result[relative] = path.read_bytes()
    return result


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], timeout=30)


def tracked_snapshot(root, ref, wanted):
    """Read exact committed regular blobs only, never working files or symlinks."""
    sha = git(root, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
    entries = git(root, "ls-tree", "-rz", sha).split(b"\0")
    result = {}
    for entry in entries:
        if not entry:
            continue
        fields, name = entry.split(b"\t", 1)
        path = name.decode("utf-8", "surrogateescape")
        if path not in wanted or not managed(path):
            continue
        mode, kind, oid = fields.decode().split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError("Non-regular app entry: " + path)
        size = int(git(root, "cat-file", "-s", oid))
        if size > MAX_FILE:
            raise ValueError("Oversized app file: " + path)
        result[path] = git(root, "cat-file", "blob", oid)
    return sha, result


def report(old, new, root, ref="HEAD"):
    sha, app = tracked_snapshot(root, ref, old.keys() | new.keys())
    decisions = plan(old, new, app)
    return {"schema": 1, "app_sha": sha, "read_only": True,
            "source_verification": "required before creating upgrade PR",
            "blocked": any(d.action in {"review", "conflict"} for d in decisions),
            "changes": [d.summary() for d in decisions]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-generated", required=True, type=Path)
    parser.add_argument("--new-generated", required=True, type=Path)
    parser.add_argument("--app", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(report(generated_snapshot(args.old_generated), generated_snapshot(args.new_generated), args.app), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

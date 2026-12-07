#!/usr/bin/env python3
"""Update only existing reviewed MacCI runtime modules, without restart."""
import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import re
import hashlib
import json
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

INSTALL_ROOT = Path("/usr/local")
TRUSTED_INSTALLER = INSTALL_ROOT / "libexec/macmini-pr-tests/runtime-installer.py"
TRUSTED_INSTALLER_PIN = INSTALL_ROOT / "etc/macmini-pr-tests/runtime-installer.sha256"
ROOT = Path.home() / ".local/share/macmini-pr-tests"
REQUIRED_EXISTING = ("runner.py", "merge_preview.py")
NAMES = (*REQUIRED_EXISTING, "preview_journal.py")
# These stay beside the dispatcher. A generation directory that contains any
# other name is rejected by the lock-handoff reader, and launchd executes
# publish_main.py directly rather than through a stub.
COMPANIONS = ("merge_refresh.py", "github_read_cache.py", "publish_main.py")
COMPANION_STATE = "runtime-companions.json"
LOCKS = ("worker.lock", "preview-merge.lock", "main-publish.lock", "receipt-delivery.lock")
MAX_MODULE_BYTES = 1024 * 1024


def verify_trusted_installer(installer_path=None, pin_path=None, install_root=None, trusted_uid=0,
                             executed_path=None):
    """Require a root-owned, nonwritable installer and separately pinned digest."""
    installer_path = Path(installer_path or TRUSTED_INSTALLER)
    pin_path = Path(pin_path or TRUSTED_INSTALLER_PIN)
    install_root = Path(install_root or INSTALL_ROOT)
    executed_path = Path(executed_path or __file__)
    if executed_path.absolute() != installer_path.absolute():
        raise SystemExit("Refusing to run installer from a candidate checkout")
    if installer_path.absolute() != TRUSTED_INSTALLER.absolute() and install_root == INSTALL_ROOT:
        raise SystemExit("Refusing installer outside the fixed trusted path")
    for path in (installer_path, pin_path):
        try:
            relative = path.relative_to(install_root)
        except ValueError:
            raise SystemExit("Trusted installer path escapes its installation root")
        directory = install_root
        chain = [directory]
        for part in relative.parts[:-1]:
            directory = directory / part
            chain.append(directory)
        for directory in chain:
            try:
                info = directory.lstat()
            except OSError:
                raise SystemExit("Trusted installer path is unavailable")
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != trusted_uid
                    or info.st_mode & 0o022):
                raise SystemExit("Unsafe trusted installer directory")
    try:
        script_info = installer_path.lstat()
        pin_info = pin_path.lstat()
    except OSError:
        raise SystemExit("Trusted installer or digest pin is unavailable")
    if (not stat.S_ISREG(script_info.st_mode) or script_info.st_uid != trusted_uid
            or script_info.st_mode & 0o222 or script_info.st_size>2*1024*1024
            or not stat.S_ISREG(pin_info.st_mode)
            or pin_info.st_uid != trusted_uid or pin_info.st_mode & 0o222
            or pin_info.st_size > 128):
        raise SystemExit("Trusted installer and digest pin must be root-owned and read-only")
    try:
        fd = os.open(pin_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != trusted_uid
                    or opened.st_mode & 0o222 or opened.st_size > 128):
                raise SystemExit("Unsafe trusted installer digest pin")
            pin = stream.read(129).decode("ascii").strip()
        fd = os.open(installer_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != trusted_uid
                    or opened.st_mode & 0o222):
                raise SystemExit("Unsafe trusted installer file")
            digest = hashlib.sha256(stream.read()).hexdigest()
    except (OSError, UnicodeError):
        raise SystemExit("Could not verify trusted installer")
    if not re.fullmatch(r"[0-9a-f]{64}", pin) or digest != pin:
        raise SystemExit("Trusted installer digest does not match root-owned pin")
    return True


def git(source, *args):
    # Do not inherit Git overrides, Python module paths, or caller PATH.
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.check_output(
        ["/usr/bin/git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
         "-c", "core.fsmonitor=false", "-C", str(source), *args],
        env=env, timeout=30,
    )


def owned_private(path, file=True):
    info = path.lstat()
    kind = stat.S_ISREG if file else stat.S_ISDIR
    return kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def replace_file(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            os.fchmod(out.fileno(), 0o700)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


DISPATCH = b"""from _runtime_dispatch import execute as _execute_runtime
_execute_runtime(globals())
"""

DISPATCH_HELPER = b"""import json
from pathlib import Path
import re

_root = Path(__file__).parent
_pointer = json.loads((_root / "runtime-active.json").read_bytes())
_generation = _pointer["active"]
if not re.fullmatch(r"[0-9a-f]{64}", _generation):
    raise RuntimeError("Invalid MacCI runtime pointer")
_directory = _root / "runtime-generations" / _generation

def execute(namespace):
    source = _directory / Path(namespace["__file__"]).name
    if not source.is_file():
        raise ModuleNotFoundError(source.name)
    exec(compile(source.read_bytes(), str(source), "exec"), namespace)
"""


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def generation_id(modules):
    manifest = {name: hashlib.sha256(body).hexdigest() for name, body in modules.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode("ascii")).hexdigest()


def stage_generation(root, modules):
    if not set(REQUIRED_EXISTING) <= set(modules) <= set(NAMES):
        raise ValueError("Invalid MacCI generation contents")
    store = root / "runtime-generations"
    store.mkdir(mode=0o700, exist_ok=True)
    if not owned_private(store, False):
        raise ValueError("Unsafe MacCI generation store")
    sync_directory(root)
    generation = generation_id(modules)
    target = store / generation
    if not os.path.lexists(target):
        with TemporaryDirectory(prefix=".staging-", dir=store) as temporary:
            staging = Path(temporary) / "generation"
            staging.mkdir(mode=0o700)
            for name, body in modules.items():
                replace_file(staging / name, body)
            sync_directory(staging)
            os.rename(staging, target)
            sync_directory(store)
    if not owned_private(target, False) or set(entry.name for entry in target.iterdir()) != set(modules):
        raise ValueError("Invalid MacCI generation directory")
    for name, body in modules.items():
        path = target / name
        if not owned_private(path) or path.read_bytes() != body:
            raise ValueError("MacCI generation digest mismatch")
    return generation


def read_generation(root, generation):
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{64}", generation):
        raise ValueError("Invalid MacCI generation identifier")
    directory = root / "runtime-generations" / generation
    if not owned_private(directory, False):
        raise ValueError("Unsafe MacCI generation directory")
    modules = {}
    for path in directory.iterdir():
        if path.name not in NAMES or not owned_private(path):
            raise ValueError("Unsafe MacCI generation module")
        modules[path.name] = path.read_bytes()
    if not set(REQUIRED_EXISTING) <= set(modules) or generation_id(modules) != generation:
        raise ValueError("MacCI generation digest mismatch")
    return modules


def read_pointer(root):
    path = root / "runtime-active.json"
    if not os.path.lexists(path):
        return None
    if not owned_private(path):
        raise ValueError("Unsafe MacCI pointer")
    pointer = json.loads(path.read_bytes())
    if not isinstance(pointer, dict) or set(pointer) != {"active", "previous"}:
        raise ValueError("Invalid MacCI pointer")
    return pointer


def set_pointer(root, active, previous):
    replace_file(root / "runtime-active.json", json.dumps(
        {"active": active, "previous": previous}, sort_keys=True
    ).encode("ascii"))
    sync_directory(root)


def activate_generation(root, desired):
    """Called under all existing workload locks."""
    pointer = read_pointer(root)
    if pointer is None:
        previous = {
            name: (root / name).read_bytes()
            for name in NAMES if os.path.lexists(root / name)
        }
        if DISPATCH in previous.values():
            raise ValueError("MacCI dispatcher present without a generation pointer")
        legacy = stage_generation(root, previous)
        set_pointer(root, legacy, None)
        pointer = {"active": legacy, "previous": None}
    active = pointer["active"]
    read_generation(root, active)
    if pointer["previous"] is not None:
        read_generation(root, pointer["previous"])
    candidate = stage_generation(root, desired)
    helper = root / "_runtime_dispatch.py"
    if os.path.lexists(helper) and (
        not owned_private(helper) or helper.read_bytes() != DISPATCH_HELPER
    ):
        raise ValueError("Unexpected MacCI dispatcher helper")
    if not helper.exists():
        replace_file(helper, DISPATCH_HELPER)
        sync_directory(root)
    for name in NAMES:
        path = root / name
        if not path.exists() or path.read_bytes() != DISPATCH:
            replace_file(path, DISPATCH)
            sync_directory(root)
    if candidate != active:
        set_pointer(root, candidate, active)
    return candidate


def companion_blobs(root):
    store = root / "runtime-companions"
    blobs = store / "blobs"
    for path in (store, blobs):
        if os.path.lexists(path):
            if not owned_private(path, False):
                raise ValueError("Unsafe companion store")
        else:
            path.mkdir(mode=0o700)
    return blobs


def store_companion_blob(root, body):
    digest = hashlib.sha256(body).hexdigest()
    path = companion_blobs(root) / digest
    if os.path.lexists(path):
        if not owned_private(path) or path.read_bytes() != body:
            raise ValueError("Companion blob mismatch")
    else:
        replace_file(path, body)
    return digest


def save_companion_plan(root, new_generation, new_files, previous_generation):
    """Record predecessor and candidate bytes before either file is replaced."""
    if set(new_files) != set(COMPANIONS):
        raise ValueError("Invalid companion set")
    for generation in (new_generation, previous_generation):
        if not re.fullmatch(r"[0-9a-f]{64}", generation):
            raise ValueError("Invalid companion generation")
    previous_entry = {}
    for name in COMPANIONS:
        path = root / name
        if not os.path.lexists(path):
            previous_entry[name] = None
            continue
        if not owned_private(path):
            raise ValueError("Unsafe companion module: " + name)
        previous_entry[name] = store_companion_blob(root, path.read_bytes())
    new_entry = {}
    for name in COMPANIONS:
        body = new_files[name]
        if not isinstance(body, (bytes, bytearray)) or not body:
            raise ValueError("Invalid companion module: " + name)
        new_entry[name] = store_companion_blob(root, bytes(body))
    state = {"generations": {previous_generation: previous_entry, new_generation: new_entry}}
    replace_file(root / COMPANION_STATE, json.dumps(state, sort_keys=True).encode("ascii"))
    sync_directory(root)


def read_companion_state(root):
    path = root / COMPANION_STATE
    if not os.path.lexists(path):
        return None
    if not owned_private(path):
        raise ValueError("Unsafe companion rollback state")
    state = json.loads(path.read_bytes())
    generations = state.get("generations") if isinstance(state, dict) and set(state) == {"generations"} else None
    if not isinstance(generations, dict) or not generations:
        raise ValueError("Invalid companion rollback state")
    for generation, entry in generations.items():
        if (not re.fullmatch(r"[0-9a-f]{64}", generation) or not isinstance(entry, dict)
                or set(entry) != set(COMPANIONS)):
            raise ValueError("Invalid companion rollback state")
        for digest in entry.values():
            if digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid companion rollback state")
    return state


def apply_companion_generation(root, generation):
    """Install the companion bytes recorded for one generation. Missing state is unchanged."""
    state = read_companion_state(root)
    if state is None:
        return
    entry = state["generations"].get(generation)
    if entry is None:
        raise ValueError("Companion record missing for generation")
    blobs = companion_blobs(root)
    for name in COMPANIONS:
        digest = entry[name]
        path = root / name
        if digest is None:
            if not os.path.lexists(path):
                continue
            if not owned_private(path):
                raise ValueError("Unsafe companion module: " + name)
            path.unlink()
            continue
        blob = blobs / digest
        if not owned_private(blob):
            raise ValueError("Unsafe companion blob")
        body = blob.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("Companion blob mismatch")
        replace_file(path, body)
    sync_directory(root)


def rollback_generation(root, expected_active):
    pointer = read_pointer(root)
    if pointer is None or pointer["active"] != expected_active or pointer["previous"] is None:
        raise ValueError("Rollback requires the exact active generation and an existing predecessor")
    read_generation(root, pointer["active"])
    read_generation(root, pointer["previous"])
    # Restore companions before the pointer swap so a retry still sees the expected generation.
    apply_companion_generation(root, pointer["previous"])
    set_pointer(root, pointer["previous"], pointer["active"])
    return pointer["previous"]


def read_exact_blob(source, sha, name):
    """Read one immutable Git blob as data; never import or run it."""
    path = "deploy/macci/" + name
    entry = git(source, "ls-tree", "--full-tree", sha, "--", path).decode("ascii").rstrip("\n")
    if not re.fullmatch(r"100(?:644|755) blob [0-9a-f]{40}\t" + re.escape(path), entry):
        raise ValueError("Candidate module is not a regular Git blob: " + name)
    obj = entry.split()[2]
    size = int(git(source, "cat-file", "-s", obj))
    if not 0 < size <= MAX_MODULE_BYTES:
        raise ValueError("Candidate module size rejected: " + name)
    data = git(source, "cat-file", "blob", obj)
    if len(data) != size:
        raise ValueError("Candidate module size changed: " + name)
    # Compile for syntax only. No execution, imports, or bytecode files.
    compile(data, name, "exec", dont_inherit=True)
    return data


def read_candidate_modules(source, sha):
    """Read immutable Git blobs as data; never import or run candidate modules."""
    return {name: read_exact_blob(source, sha, name) for name in NAMES}


def read_companion_modules(source, sha):
    return {name: read_exact_blob(source, sha, name) for name in COMPANIONS}


def verify_reviewed_digests(modules, runner_digest, merge_digest, journal_digest=None):
    expected = {"runner.py": runner_digest, "merge_preview.py": merge_digest, "preview_journal.py": journal_digest}
    for name in NAMES:
        digest = expected[name]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Independent reviewed SHA-256 required for " + name)
        if hashlib.sha256(modules[name]).hexdigest() != digest:
            raise ValueError("Reviewed module digest mismatch: " + name)


def verify_companion_digests(modules, refresh_digest, cache_digest, publisher_digest):
    expected = {
        "merge_refresh.py": refresh_digest,
        "github_read_cache.py": cache_digest,
        "publish_main.py": publisher_digest,
    }
    if set(modules) != set(expected):
        raise ValueError("Independent reviewed SHA-256 required for every companion")
    for name, digest in expected.items():
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Independent reviewed SHA-256 required for " + name)
        if hashlib.sha256(modules[name]).hexdigest() != digest:
            raise ValueError("Reviewed module digest mismatch: " + name)


def verify_source_git_config(source):
    """Reject execution-capable repository config before querying the checkout."""
    git_dir = source / ".git"
    config = git_dir / "config"
    for path, kind in ((git_dir, stat.S_ISDIR), (config, stat.S_ISREG)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise SystemExit("MacCI source must be the checkout root") from None
        if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise SystemExit("Unsafe MacCI Git metadata")
    if os.path.lexists(git_dir / "commondir"):
        raise SystemExit("Linked MacCI Git metadata is not accepted")
    keys = git(Path("/"), "config", "--file", str(config.resolve()), "--no-includes",
               "--null", "--name-only", "--list").split(b"\0")
    core = {
        b"core.repositoryformatversion", b"core.filemode", b"core.bare",
        b"core.logallrefupdates", b"core.ignorecase", b"core.precomposeunicode",
        b"core.symlinks",
    }
    for key in filter(None, keys):
        if key in core or re.fullmatch(rb"remote\.origin\.(url|fetch)", key):
            continue
        if re.fullmatch(rb"branch\.[A-Za-z0-9_./-]+\.(remote|merge)", key):
            continue
        raise SystemExit("Unsupported MacCI source Git configuration")


def verify_source_checkout(source, sha):
    source_info = source.lstat()
    if not stat.S_ISDIR(source_info.st_mode) or source_info.st_uid != os.getuid() or source_info.st_mode & 0o022:
        raise SystemExit("Unsafe MacCI source checkout")
    verify_source_git_config(source)
    root = Path(os.fsdecode(git(source, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if root != source.resolve():
        raise SystemExit("MacCI source must be the checkout root")
    actual = git(source, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if actual != sha:
        raise SystemExit("Checkout is not the exact reviewed SHA")
    if git(source, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=all"):
        raise SystemExit("MacCI source checkout contains changes; refuse upgrade")
    return actual


def main():
    if not sys.flags.isolated:
        raise SystemExit("Invoke the fixed installer with /usr/bin/python3 -I")
    verify_trusted_installer()
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, help="independent reviewed checkout root")
    parser.add_argument("--sha", help="exact reviewed source commit")
    parser.add_argument("--runner-sha256", help="independently reviewed runner.py digest")
    parser.add_argument("--merge-sha256", help="independently reviewed merge_preview.py digest")
    parser.add_argument("--journal-sha256", help="independently reviewed preview_journal.py digest")
    parser.add_argument("--refresh-sha256", help="independently reviewed merge_refresh.py digest")
    parser.add_argument("--cache-sha256", help="independently reviewed github_read_cache.py digest")
    parser.add_argument("--publisher-sha256", help="independently reviewed publish_main.py digest")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--rollback", metavar="ACTIVE_GENERATION")
    args = parser.parse_args()
    os.umask(0o077)
    if args.rollback is None:
        if args.source is None or not re.fullmatch(r"[0-9a-f]{40}", args.sha or ""):
            parser.error("--check and --apply require --source and an exact --sha")
        actual = verify_source_checkout(args.source, args.sha)
    if not owned_private(ROOT, False):
        raise SystemExit("Existing private MacCI data directory required")
    for name in (*REQUIRED_EXISTING, "publish_main.py", "github-token"):
        if not owned_private(ROOT / name):
            raise SystemExit("Unsafe or missing existing file: " + name)
    optional = ROOT / "preview_journal.py"
    if os.path.lexists(optional) and not owned_private(optional):
        raise SystemExit("Unsafe existing journal module")
    for name in ("merge_refresh.py", "github_read_cache.py"):
        path = ROOT / name
        if os.path.lexists(path) and not owned_private(path):
            raise SystemExit("Unsafe existing file: " + name)
    if args.rollback is None:
        desired = read_candidate_modules(args.source, args.sha)
        companions = read_companion_modules(args.source, args.sha)
        if args.check:
            print("Candidate module syntax checked only; no runtime changes or test approval")
            return 0
        verify_reviewed_digests(desired, args.runner_sha256, args.merge_sha256, args.journal_sha256)
        verify_companion_digests(
            companions, args.refresh_sha256, args.cache_sha256, args.publisher_sha256)
    if sys.platform != "darwin":
        raise SystemExit("Apply is restricted to existing macOS runtime")
    with ExitStack() as stack:
        for name in LOCKS:
            fd = os.open(ROOT/name, os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
            stream = stack.enter_context(os.fdopen(fd,"r+"))
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SystemExit("Unsafe lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("MacCI job active; no files changed; retry when idle")
        for name in (*REQUIRED_EXISTING, *COMPANIONS):
            path = ROOT / name
            must_exist = name in REQUIRED_EXISTING or name == "publish_main.py"
            if must_exist or os.path.lexists(path):
                if not os.path.lexists(path) or not owned_private(path):
                    raise SystemExit("Runtime changed before lock acquisition")
        if os.path.lexists(optional) and not owned_private(optional):
            raise SystemExit("Unsafe existing journal module")
        if args.rollback is not None:
            generation = rollback_generation(ROOT, args.rollback)
            print("Runtime restored to previous generation")
        else:
            pointer = read_pointer(ROOT)
            new_id = generation_id(desired)
            if pointer is None:
                raise SystemExit("Existing MacCI generation pointer required")
            # A repeated apply of the active generation must not snapshot the new
            # files as their own predecessor. The first attempt records that plan.
            if pointer["active"] != new_id:
                if not isinstance(pointer.get("previous"), str):
                    raise SystemExit("Companion install requires a rollback predecessor")
                save_companion_plan(ROOT, new_id, companions, pointer["active"])
            generation = activate_generation(ROOT, desired)
            if generation != new_id:
                raise SystemExit("MacCI generation id changed before activation")
            apply_companion_generation(ROOT, generation)
            print("Runtime updated to reviewed SHA", actual)
        print("Active generation:", generation)
        print("Existing launchd services will use new scripts on their next invocation.")
    return 0

if __name__=="__main__":
    raise SystemExit(main())

"""Root-owned entry for the selected immutable Linux Preview Web release."""
import json
import os
from pathlib import Path
import pwd
import re
import sys

CONFIG = Path("/etc/basepreview")
PROGRAM = CONFIG / "launcher" / "preview_immutable_web.py"
RUNTIME = PROGRAM.parent / "runtime"


def main():
    if (sys.platform != "linux" or os.geteuid() != 0 or not sys.flags.isolated
            or not sys.flags.no_site or Path(__file__) != PROGRAM):
        raise PermissionError("use the fixed protected Preview Web launcher")
    if any(name.startswith("LD_") or name in {"GLIBC_TUNABLES", "GCONV_PATH", "LOCPATH", "NLSPATH"}
           for name in os.environ):
        raise PermissionError("untrusted Preview launcher environment")
    import stat

    program = PROGRAM.lstat()
    if (not stat.S_ISREG(program.st_mode) or program.st_uid != 0 or program.st_nlink != 1
            or program.st_mode & 0o222):
        raise PermissionError("Preview launcher entry is not protected")
    for part in (RUNTIME, *RUNTIME.parents):
        entry = part.lstat()
        if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != 0 or entry.st_mode & 0o022:
            raise PermissionError("Preview launcher runtime is not protected")
    # The administrator stages the independently reviewed package, which
    # must contain only the pinned launcher dependencies and no symlinks.
    for root, directories, files in os.walk(RUNTIME):
        for name in directories + files:
            entry = (Path(root) / name).lstat()
            if (not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode))
                    or entry.st_uid != 0 or entry.st_mode & 0o022):
                raise PermissionError("unsafe Preview launcher dependency")
    sys.path.insert(0, str(RUNTIME))

    from deploy.hostops.preview_observer import STATE, load_target, protected_directory, read
    from deploy.hostops.preview_recovery_witness import launch_immutable_linux, manifest_digest
    from deploy.macci.preview_recovery_ipc import require_protection_policy

    require_protection_policy(CONFIG)
    target = load_target()
    account = pwd.getpwuid(target["service_uid"])
    if account.pw_name != "basepreview":
        raise PermissionError("Preview Web executor differs from the isolated service account")
    selected = json.loads(read(CONFIG / "web-activation.json", 0, 4096, protected=True))
    if (selected.keys() != {"sha", "manifest_sha256", "interpreter_sha256"}
            or any(not isinstance(selected[key], str) or re.fullmatch(pattern, selected[key]) is None
                   for key, pattern in (("sha", "[0-9a-f]{40}"), ("manifest_sha256", "[0-9a-f]{64}"),
                                        ("interpreter_sha256", "[0-9a-f]{64}")))):
        raise ValueError("invalid protected Preview Web activation")
    sha = selected["sha"]
    manifests = CONFIG / "manifests"
    protected_directory(manifests)
    manifest = json.loads(read(manifests / (sha + ".json"), 0, 16 * 1024 * 1024, protected=True))
    if manifest_digest(manifest) != selected["manifest_sha256"]:
        raise PermissionError("Preview Web manifest digest differs")
    launch_immutable_linux(
        slot_root=Path("/var/lib/basepreview-releases"), sha=sha, manifest=manifest,
        interpreter_sha256=selected["interpreter_sha256"], uid=account.pw_uid, gid=account.pw_gid,
        host_id=target["host_id"], invocation=os.environ.get("INVOCATION_ID", ""),
        evidence=STATE / "activation.json",
        service_environment={
            "DATABASE_URL": "postgresql+psycopg://basepreview@/basepreview?host=/run/basepreview-postgres",
            "APP_PUBLIC_ORIGIN": "https://base.layho.com",
            "APP_PREVIEW_WEB_PORT": "18000",
        },
    )


if __name__ == "__main__":
    main()

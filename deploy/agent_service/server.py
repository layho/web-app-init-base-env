"""Versioned local HTTP API over a Unix socket."""

import argparse
from contextlib import contextmanager
import fcntl
from http.server import BaseHTTPRequestHandler
import json
import os
import re
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread
import socketserver
import stat
import subprocess
import sys

from . import budget, execution, hostops_lifecycle, hosts, macci, notifications, notify_channels, sessions
from .polling import load_sources, start_polling
from .store import PROTOCOL, ServiceError, Store

_RELEASE_DIRECTORY = Path(__file__).resolve().parents[2].name
RELEASE = _RELEASE_DIRECTORY if re.fullmatch(r"[0-9a-f]{64}", _RELEASE_DIRECTORY) else None

MAX_BODY = 64 * 1024
MAX_CLIENTS = 8
ROUTES = {
    ("POST", "/v1/application/lifecycle/register"): (
        "controller", "lifecycle_register", ("identity", "project", "registration_request_id")),
    ("POST", "/v1/application/lifecycle/credential"): (
        "controller", "lifecycle_credential",
        ("identity", "registration_generation", "project", "credential_request_id", "token")),
    ("POST", "/v1/application/lifecycle/grant"): (
        "controller", "lifecycle_grant", ("identity", "registration_generation", "agent", "enabled")),
    ("POST", "/v1/application/lifecycle/source"): (
        "controller", "lifecycle_source",
        ("identity", "registration_generation", "operation_id", "source", "kind", "location", "scope")),
    ("POST", "/v1/application/lifecycle/status"): (
        "controller", "lifecycle_status", None),
    ("POST", "/v1/application/lifecycle/summary"): (
        "controller", "lifecycle_summary", ("project", "environment", "registration_generation")),
    ("POST", "/v1/application/lifecycle/quiesce"): (
        "controller", "lifecycle_quiesce", ("identity", "registration_generation", "operation_id")),
    ("POST", "/v1/application/lifecycle/drain"): (
        "controller", "lifecycle_drain", ("identity", "registration_generation", "operation_id")),
    ("POST", "/v1/application/lifecycle/unregister"): (
        "controller", "lifecycle_unregister", ("identity", "registration_generation", "operation_id")),
    ("POST", "/v1/application/lifecycle/restore"): (
        "controller", "lifecycle_restore", ("identity", "registration_generation", "operation_id")),
    ("POST", "/v1/register"): ("controller", "register", ("project", "environment", "repository")),
    ("POST", "/v1/credential"): ("controller", "credential", ("project", "environment", "enabled")),
    ("POST", "/v1/source"): ("controller", "source", ("project", "source", "kind", "location", "scope", "environment")),
    ("POST", "/v1/source/control"): ("controller", "source_control", ("project", "source", "environment", "action")),
    ("POST", "/v1/application/control"): ("controller", "application_control", ("project", "environment", "action")),
    ("POST", "/v1/source/link"): ("controller", "link_source", ("project", "source", "external_id", "task")),
    ("POST", "/v1/resources"): ("controller", "resource", None),
    ("GET", "/v1/pool"): ("controller", "pool", ()),
    ("GET", "/v1/resources"): ("controller", "resources", ()),
    ("GET", "/v1/sources"): ("application", "app_sources", ()),
    ("POST", "/v1/sources/cursor"): ("application", "record_cursor", ("source", "since")),
    ("POST", "/v1/events"): ("application", "ingest", None),
    ("GET", "/v1/events"): ("application", "pending", ()),
    ("POST", "/v1/events/ack"): ("application", "acknowledge", ("sequence",)),
    ("POST", "/v1/enroll"): ("application", "enroll", ("repository", "environment")),
    ("GET", "/v1/identity"): ("application", "identity", ()),
}


HOST_ROUTES = {
    ("POST", "/v1/execution/handoff"): ("controller", execution.handoff, ("project", "environment", "expected", "owner")),
    ("POST", "/v1/execution/automatic"): ("controller", execution.automatic, ("project", "environment", "enabled")),
    ("POST", "/v1/execution/credential"): ("controller", execution.provision, ("agent", "enabled")),
    ("POST", "/v1/execution/grant"): ("controller", execution.allow, ("agent", "project", "environment", "enabled")),
    ("POST", "/v1/execution/request"): ("application", execution.request_development, ("sequence",)),
    ("POST", "/v1/scheduling"): ("controller", execution.configure_policy, None),
    ("POST", "/v1/execution/claim"): ("executor", execution.claim, ()),
    ("POST", "/v1/execution/sessions/record"): ("executor", sessions.record_remote, ("id", "generation", "lease", "session")),
    ("POST", "/v1/execution/sessions/checkpoint"): ("executor", sessions.checkpoint_remote, ("id", "generation", "lease", "stage", "summary", "workspace", "next_action", "external_wait", "side_effects", "acceptance")),
    ("POST", "/v1/execution/sessions/finish"): ("executor", sessions.finish_remote, ("id", "generation", "lease", "outcome", "summary")),
    ("POST", "/v1/execution/sessions/message"): ("executor", sessions.message_remote, ("id", "generation", "lease", "role", "kind", "summary")),
    ("POST", "/v1/execution/history"): ("application", execution.history, ("limit",)),
    ("POST", "/v1/execution/sessions/messages"): ("application", sessions.messages_remote, ("execution", "after", "limit")),
    ("GET", "/v1/execution/sessions"): ("application", sessions.activity, ()),
    ("POST", "/v1/execution/sessions/takeover"): ("application", sessions.takeover_summary, ("execution",)),
    ("POST", "/v1/execution/sessions/takeover-verify"): ("application", sessions.takeover_verify_remote, ("execution", "current_head")),
    ("POST", "/v1/execution/quota"): ("executor", execution.report_quota, ("windows",)),
    ("POST", "/v1/execution/heartbeat"): ("executor", execution.heartbeat, ("id", "generation", "lease", "session")),
    ("POST", "/v1/execution/integrate"): ("application", execution.request_integration, ("id", "base")),
    ("POST", "/v1/execution/repair"): ("application", execution.repair_checked_failure,
                                       ("id", "run_id", "pr", "head", "base", "merge", "tree", "phase", "failures")),
    ("POST", "/v1/execution/reopen-uncommitted"): ("application", execution.reopen_uncommitted, ("id",)),
    ("POST", "/v1/execution/defer"): ("executor", execution.defer, ("id", "generation", "lease", "reason")),
    ("POST", "/v1/execution/stop"): ("executor", execution.stop, ("id", "generation", "lease")),
    ("POST", "/v1/execution/control"): ("application", execution.control, ("id", "action")),
    ("POST", "/v1/execution/prioritize"): ("application", execution.prioritize, ("id",)),
    ("POST", "/v1/execution/instruction"): ("application", execution.instruct, ("id", "instruction_id", "text")),
    ("GET", "/v1/execution/activity"): ("application", execution.activity, ()),
    ("GET", "/v1/execution/feedback"): ("application", execution.feedback_activity, ()),
    ("GET", "/v1/grants"): ("application", execution.granted_agents, ()),
    ("GET", "/v1/execution/checked"): ("application", execution.pending_checks, ()),
    ("POST", "/v1/execution/checked"): ("executor", execution.checked, ("id", "generation", "lease", "head")),
    ("POST", "/v1/execution/no-change"): ("executor", execution.accept_no_change, ("id", "generation", "lease", "reason")),
    ("POST", "/v1/execution/delivered"): ("application", macci.submit_checked_candidate, ("id", "candidate")),
    ("POST", "/v1/execution/actions-receipt"): (
        "application", macci.record_actions_receipt, ("pr", "head", "base", "merge", "tree", "run_id")),
    ("POST", "/v1/execution/finish"): ("executor", execution.finish, ("id", "generation", "lease", "outcome")),
    ("POST", "/v1/macci/credential"): ("controller", macci.install_credential, ("project", "environment", "enabled")),
    ("POST", "/v1/macci/candidate"): ("controller", macci.register_candidate, None),
    ("POST", "/v1/macci/resolve"): ("macci", macci.runner_candidate, None),
    ("POST", "/v1/macci/results"): ("macci", macci.result, None),
    ("PUT", "/v1/hosts"): ("controller", hosts.register, ("host", "version", "capabilities", "ownership")),
    ("GET", "/v1/hosts"): ("controller", hosts.status, ()),
    ("POST", "/v1/hosts/heartbeat"): ("controller", hosts.heartbeat, ("host",)),
    ("POST", "/v1/hosts/reconcile"): ("controller", hosts.reconcile, ()),
    ("GET", "/v1/macci/results"): ("application", macci.pending, ()),
    ("GET", "/v1/notifications"): ("application", notifications.list_messages, ()),
    ("POST", "/v1/notifications/query"): ("application", notifications.query_messages, None),
    ("GET", "/v1/notifications/stats"): ("application", notifications.stats_endpoint, ()),
    ("POST", "/v1/notifications/detail"): ("application", notifications.message_detail, ("sequence",)),
    ("GET", "/v1/notifications/channels"): ("application", notify_channels.status, ()),
    ("GET", "/v1/notifications/channels/list"): ("application", notify_channels.list_channels, ()),
    ("PUT", "/v1/notifications/channels"): ("application", notify_channels.register, ("channel", "name", "config", "enabled")),
    ("PUT", "/v1/notifications/channels/instance"): ("application", notify_channels.register_instance_endpoint, None),
    ("POST", "/v1/notifications/channels/test"): ("application", notify_channels.test_send, ("channel",)),
    ("POST", "/v1/notifications/channels/test-instance"): ("application", notify_channels.test_instance_endpoint, None),
    ("POST", "/v1/notifications/channels/delete"): ("application", notify_channels.delete_channel, ("id",)),
    ("POST", "/v1/notifications/channels/references"): ("application", notify_channels.channel_references, ("id",)),
    ("POST", "/v1/notifications/read"): ("application", notifications.mark_read, ("sequence",)),
    ("POST", "/v1/notifications/read-all"): ("application", notifications.mark_all_read, ()),
    ("POST", "/v1/notifications/archive"): ("application", notifications.archive_endpoint, None),
    ("POST", "/v1/notifications/clear"): ("application", notifications.clear_endpoint, None),
    ("GET", "/v1/notifications/subscriptions"): ("application", notifications.list_subscriptions, ()),
    ("PUT", "/v1/notifications/subscriptions"): ("application", notifications.set_subscription, ("event", "enabled", "quiet_start", "quiet_end", "digest", "digest_hour")),
    ("PUT", "/v1/notifications/subscriptions/rule"): ("application", notifications.put_subscription_rule, None),
    ("POST", "/v1/notifications/subscriptions/delete"): ("application", notifications.delete_subscription, ("event",)),
    ("POST", "/v1/notifications/subscriptions/reset"): ("application", notifications.reset_subscriptions, ()),
    ("GET", "/v1/notifications/settings"): ("application", notifications.settings_endpoint, ()),
    ("PUT", "/v1/notifications/settings"): ("application", notifications.put_settings, None),
    ("POST", "/v1/notifications/deliveries"): ("application", notify_channels.deliveries_endpoint, None),
    ("POST", "/v1/notifications/deliveries/retry"): ("application", notify_channels.retry_delivery, ("sequence",)),
    ("GET", "/v1/delivery/status"): ("application", macci.delivery_status, ()),
    ("POST", "/v1/delivery/accept"): ("application", macci.accept_delivery, ("merge",)),
    ("POST", "/v1/delivery/report"): ("application", macci.report_delivery, ("merge", "state")),
    ("POST", "/v1/macci/published"): ("application", macci.confirm_published, ("merge",)),
    ("POST", "/v1/macci/results/ack"): ("application", macci.acknowledge, ("sequence",)),
    ("POST", "/v1/github/budget/bind"): ("controller", budget.bind, ("project", "environment", "consumer", "subject", "reserve")),
    ("POST", "/v1/github/budget/reserve"): ("budget-client", budget.reserve, ("consumer", "bucket", "operation", "critical")),
    ("POST", "/v1/github/budget/finish"): ("budget-client", budget.finish, ("lease", "observation")),
    ("POST", "/v1/github/budget/cache-hit"): ("budget-client", budget.cache_hit, ("consumer", "bucket")),
    ("GET", "/v1/github/budget/status"): ("application", budget.status, ()),
    ("GET", "/v1/github/budget/host"): ("controller", budget.status, ()),
}


def dispatch(store, method, path, token, data, *, guard_root=None):
    if (method, path) == ("GET", "/v1/health"):
        return {**({"release": RELEASE} if RELEASE else {}), "protocol": PROTOCOL}
    if (method, path) == ("POST", hostops_lifecycle.ROUTE):
        if (isinstance(data, dict) and isinstance(data.get("operation"), str)
                and data["operation"] in hostops_lifecycle.REGISTRATION_OPERATIONS):
            return hostops_lifecycle.register_application(store, token, data)
        def check_business(repository, request):
            # No Agent Service transaction stays open while the host operation runs.
            with store.transaction() as db:
                if request.get("operation") == "automation.prepare":
                    applicant = store.authenticate(db, request["credentials"]["application"])
                    if applicant.lifecycle_generation != request["generation"] or not applicant.enrolled:
                        return False
                    binding = store.identity(db, applicant)
                    if binding["repository"] != repository or binding["environment"] != "preview":
                        return False
                    try:
                        store.authenticate(db, request["credentials"]["forge"])
                    except ServiceError as error:
                        if error.status != 401:
                            raise
                    else:
                        return False
                return hostops_lifecycle.match_registered_application(db, repository, request)
        return hostops_lifecycle.forward(token, data, check_business=check_business)
    route = ROUTES.get((method, path)) or HOST_ROUTES.get((method, path))
    if route is None:
        raise ServiceError(404, "unknown endpoint")
    role, operation, fields = route
    if not isinstance(data, dict) or (fields is not None and set(data) != set(fields)):
        raise ServiceError(400, "invalid request fields")
    with store.transaction() as db:
        principal = store.authenticate(db, token)
        if principal.controller:
            actual_role = "controller"
        elif principal.macci:
            actual_role = "macci"
        else:
            actual_role = "executor" if principal.agent else "application"
        if actual_role != role and not (role == "budget-client" and actual_role in ("application", "macci")):
            raise ServiceError(403, "credential is out of scope")
        if actual_role == "application" and principal.lifecycle_app_id is not None and method != "GET":
            lifecycle = db.execute(
                """SELECT state, registration_generation FROM application_lifecycle
                   WHERE app_id=? AND environment=? ORDER BY registration_generation DESC LIMIT 1""",
                (principal.lifecycle_app_id, principal.environment),
            ).fetchone()
            if (lifecycle is None or lifecycle["state"] != "active"
                    or lifecycle["registration_generation"] != principal.lifecycle_generation):
                raise ServiceError(409, "lifecycle_fenced_or_stale_generation")
        if actual_role == "application" and not principal.enrolled and operation != "enroll":
            raise ServiceError(403, "application must enroll with its installation identity")
        arguments = (data,) if fields is None else tuple(data[key] for key in fields)
        if operation == "ingest":
            receipt = store.ingest(db, principal, data)
            execution.from_source(db, principal, data["source"], receipt["sequence"])
            return receipt
        if isinstance(operation, str):
            operation = getattr(store, operation)
        if actual_role == "controller":
            return operation(db, *arguments)
        if operation is execution.claim:
            return operation(db, principal, guard_root)
        return operation(db, principal, *arguments)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def do_GET(self):
        self.run_request()

    def do_POST(self):
        self.run_request()

    def do_PUT(self):
        self.run_request()

    def _read_body(self):
        if self.command not in {"POST", "PUT"}:
            return {}
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                or len(lengths[0]) > 6 or self.headers.get("Transfer-Encoding") is not None):
            raise ServiceError(400, "invalid Content-Length")
        size = int(lengths[0])
        lifecycle = self.path == hostops_lifecycle.ROUTE
        limit = hostops_lifecycle.MAX_BODY if lifecycle else MAX_BODY
        if size > limit:
            raise ServiceError(413, "request too large")
        try:
            body = self.rfile.read(size)
            if lifecycle:
                return json.loads(body, object_pairs_hook=hostops_lifecycle._strict_object,
                                  parse_constant=self.invalid_constant)
            return json.loads(body, parse_constant=self.invalid_constant)
        except (ValueError, RecursionError):
            raise ServiceError(400, "invalid JSON body") from None

    def run_request(self):
        try:
            body = self._read_body()
            authorization = self.headers.get("Authorization", "")
            token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else None
            result = dispatch(self.server.store, self.command, self.path, token, body,
                              guard_root=self.server.guard_root)
            status = 200
        except ServiceError as error:
            status, result = error.status, {"error": str(error)}
        except notify_channels.ChannelError as error:
            status, result = 400, {"error": str(error)}
        except ValueError as error:
            status, result = 400, {"error": str(error)}
        except TimeoutError:
            status, result = 408, {"error": "request timed out"}
        except Exception as unexpected:
            import traceback
            print("agent-service: UNHANDLED " + traceback.format_exc(limit=6), file=sys.stderr, flush=True)
            status, result = 500, {"error": "internal service error"}
        response = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
        except (ConnectionError, TimeoutError):
            pass

    @staticmethod
    def invalid_constant(_value):
        raise ValueError("not JSON")

    def log_message(self, *_args):
        # The payload, URI and Authorization header are never written to the service log.
        pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, store, guard_root=None):
        self.store = store
        self.guard_root = guard_root
        self.slots = BoundedSemaphore(MAX_CLIENTS)
        super().__init__(str(path), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, _request, _client_address):
        print("agent-service: local request failed", file=sys.stderr, flush=True)


def checked_directory(path, forbidden):
    value = path.lstat()
    if (not stat.S_ISDIR(value.st_mode) or value.st_uid != os.getuid()
            or value.st_mode & forbidden or path.resolve() != path):
        raise RuntimeError(f"unsafe service directory: {path}")


@contextmanager
def instance_lock(path):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def _named_account(writer):
    if not isinstance(writer, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", writer):
        raise RuntimeError("unsafe socket writer")
    return writer


def _acl_entries(path):
    completed = subprocess.run(
        ["/bin/ls", "-lde", str(path)], check=False, capture_output=True, text=True, timeout=10,
    )
    if completed.returncode:
        raise RuntimeError("socket access grant failed")
    entries = []
    for line in completed.stdout.splitlines():
        text = line.strip()
        if text[:1].isdigit() and ": " in text:
            entries.append(text.split(": ", 1)[1])
    return entries


def grant_directory_search(directory, writer):
    """Rebuild search on the service-owned socket directory after a restart.

    Search is not inherited and does not include list or write. The root-owned
    parent is granted by the installer; this process cannot own that directory.
    A replacement socket inode does not keep this directory ACE, so each start
    adds it again only when the exact entry is missing.
    """
    writer = _named_account(writer)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_ISLNK(info.st_mode) or directory.resolve() != directory
            or info.st_mode & 0o022):
        raise RuntimeError("directory search grant requires the owning directory")
    ace = f"user:{writer} allow search"
    entries = _acl_entries(directory)
    if any(item.startswith(f"user:{writer} ") and item != ace for item in entries):
        raise RuntimeError("directory search grant refuses a wider named ACE")
    if ace in entries:
        return
    before = stat.S_IMODE(info.st_mode)
    result = subprocess.run(
        ["/bin/chmod", "+a", ace, str(directory)], check=False, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        raise RuntimeError("directory search grant failed")
    current = directory.lstat()
    confirmed = _acl_entries(directory)
    others = [item for item in entries if item != ace]
    if (stat.S_IMODE(current.st_mode) != before or current.st_uid != info.st_uid
            or [item for item in confirmed if item != ace] != others
            or confirmed.count(ace) != entries.count(ace) + 1):
        raise RuntimeError("directory search grant failed")


def grant_socket_writer(socket_path, writer):
    """Grant one account write on this socket inode. Caller must own the socket.

    The ACE is not inherited, so the sibling lock file does not receive it.
    Bind replaces the inode, so the entry is written again after every chmod.
    """
    writer = _named_account(writer)
    info = socket_path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_ISLNK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o660):
        raise RuntimeError("socket writer grant requires the owning socket")
    ace = f"user:{writer} allow write"
    result = subprocess.run(
        ["/bin/chmod", "+a", ace, str(socket_path)],
        check=False, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        raise RuntimeError("socket writer grant failed")
    current = socket_path.lstat()
    confirmed = _acl_entries(socket_path)
    if (stat.S_IMODE(current.st_mode) != 0o660 or current.st_uid != info.st_uid
            or ace not in confirmed or any("inherit" in item for item in confirmed)):
        raise RuntimeError("socket writer grant failed")


def serve(socket_path, state, host, token_path=None, source_config=None, guard_root=None,
          socket_writer=None):
    socket_writers = ((socket_writer,) if isinstance(socket_writer, str) else socket_writer or ())
    os.umask(0o077)
    # Create the service directories during installation, using the service account.
    checked_directory(state, 0o077)
    checked_directory(socket_path.parent, 0o022)
    if guard_root is not None:
        checked_directory(guard_root, 0o027)
    sources = load_sources(source_config) if source_config else []
    # The socket directory is fixed by the installer; lock it independently of the DB.
    with instance_lock(socket_path.with_name(socket_path.name + ".lock")):
        with instance_lock(state / "service.lock"):
            store = Store(state / "state.sqlite3")
            token = None
            if token_path:
                token_stat = token_path.lstat()
                if (not stat.S_ISREG(token_stat.st_mode) or token_stat.st_uid != os.getuid()
                        or token_stat.st_mode & 0o077 or token_stat.st_size > 80):
                    raise RuntimeError("unsafe controller credential file")
                token = token_path.read_text(encoding="ascii").strip()
            store.initialize(host, token, extensions=macci.SCHEMA + execution.SCHEMA + budget.SCHEMA + notifications.SCHEMA + notify_channels.SCHEMA + hosts.SCHEMA + sessions.SCHEMA)
            try:
                socket_stat = socket_path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(socket_stat.st_mode) or socket_stat.st_uid != os.getuid():
                    raise RuntimeError("socket path is occupied")
                socket_path.unlink()
            for writer in dict.fromkeys(socket_writers):
                grant_directory_search(socket_path.parent, writer)
            os.environ["NOTIFY_STATE_DIR"] = str(state)
            with Server(socket_path, store, guard_root) as server:
                stop = Event()
                notification_stop = Event()

                def notification_pass():
                    # Best-effort projection inside the existing service; a
                    # failure never breaks delivery or the poll loop.
                    while not notification_stop.wait(60):
                        try:
                            with store.transaction() as db:
                                notifications.sync(db)
                                notifications.digest_pass(db)
                                notify_channels.process_outbox(db, state)
                        except (OSError, ValueError):
                            continue

                worker = Thread(target=notification_pass, daemon=True, name="notification-pass")
                worker.start()
                try:
                    socket_path.chmod(0o660)
                    for writer in dict.fromkeys(socket_writers):
                        grant_socket_writer(socket_path, writer)
                    print(f"agent-service: ready (protocol {PROTOCOL})", flush=True)
                    if sources:
                        start_polling(socket_path, sources, stop)
                    server.serve_forever()
                finally:
                    stop.set()
                    notification_stop.set()
                    socket_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--controller-token-file", type=Path)
    parser.add_argument("--github-sources-file", type=Path)
    parser.add_argument("--execution-guards", type=Path)
    parser.add_argument("--socket-writer", action="append")
    args = parser.parse_args()
    try:
        serve(args.socket, args.state, args.host, args.controller_token_file,
              args.github_sources_file, args.execution_guards, args.socket_writer)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"agent-service: {error}\n")


if __name__ == "__main__":
    main()

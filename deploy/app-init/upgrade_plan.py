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


def _replace_exact_line(content, source, target):
    """Replace one physical assignment line. A repeated line is not identity."""
    if source == target:
        return content
    if not isinstance(content, (bytes, bytearray)):
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeError:
        return None
    needle = source + "\n"
    if text.count(needle) != 1:
        return None
    return text.replace(needle, target + "\n", 1).encode("utf-8")


def _with_template_identity(content, source_lines, template_lines):
    """Put the template label, port, and origin back onto one rendered script."""
    rendered = content
    for key in ("LABEL_PREFIX", "PORT", "EXPECTED_ORIGIN"):
        rendered = _replace_exact_line(rendered, source_lines[key], template_lines[key])
        if rendered is None:
            return None
    return rendered


_SIMPLE_HEREDOC = re.compile(
    r"<<\s*(?:'([^'\n]*)'|\"([^\"\n]*)\"|([A-Za-z0-9_]+))\s*$")


_WORD_BREAK = set(" \t;|&(")


def _line_scan(line):
    """Find a real comment, or a hash Bash would not treat as one.

    An unescaped hash starts a comment only at the beginning of a word.
    Any other hash, and a hash after a backtick, can hide an operator.
    """
    quote = None
    saw_backtick = False
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "`":
            saw_backtick = True
            index += 1
            continue
        if char == "$" and index + 1 < length and line[index + 1] == "{":
            depth = 1
            index += 2
            while index < length and depth:
                inner = line[index]
                if inner == "\\":
                    index += 2
                    continue
                if inner in ("'", '"'):
                    closing = inner
                    index += 1
                    while index < length and line[index] != closing:
                        if line[index] == "\\" and closing == '"':
                            index += 2
                            continue
                        index += 1
                    if index >= length:
                        return "open", None
                    index += 1
                    continue
                if inner in ("&", "|"):
                    return "ambiguous", None
                if inner == "#":
                    index += 1
                    continue
                if inner == "$" and index + 1 < length and line[index + 1] == "{":
                    depth += 1
                    index += 2
                    continue
                if inner == "}":
                    depth -= 1
                index += 1
            if depth:
                return "open", None
            continue
        if char == "#":
            previous = line[index - 1] if index else ""
            if saw_backtick:
                return "ambiguous", None
            if not (index == 0 or previous in _WORD_BREAK):
                index += 1
                continue
            return "comment", index
        index += 1
    if quote:
        return "open", None
    return "code", None


def _unquoted_code(line):
    """Line text outside quotes, before a real comment. None if ambiguous."""
    text = line.rstrip(" \t\r")
    kind, index = _line_scan(text)
    if kind in ("ambiguous", "open"):
        return None
    if kind == "comment":
        text = text[:index]
    return text.rstrip()


def _continues_command(line):
    """True when this physical line does not finish its command.

    A trailing backslash still joins the next physical line when it sits
    inside a comment. Bash keeps that join inside ``$(...)`` and backticks.
    """
    raw = line.rstrip(" \t\r")
    if (len(raw) - len(raw.rstrip("\\"))) % 2 == 1:
        return True
    code = _unquoted_code(line)
    if code is None:
        return True
    if code.endswith(("&&", "||")) or code.endswith("|"):
        return True
    return _group_stays_open(code)


def _feed_groups(code, stack, quote=None):
    """Update an open-group stack. Return a quote that stays open.

    Command substitution still starts inside double quotes.
    """
    index = 0
    length = len(code)
    while index < length:
        char = code[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
                index += 1
                continue
            if char == "$" and index + 1 < length and code[index + 1] == "(":
                stack.append("$")
                index += 2
                continue
            if char == "`":
                if stack and stack[-1] == "`":
                    stack.pop()
                else:
                    stack.append("`")
                index += 1
                continue
            if char == ")" and stack and stack[-1] == "$":
                stack.pop()
                index += 1
                continue
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "`":
            if stack and stack[-1] == "`":
                stack.pop()
            else:
                stack.append("`")
            index += 1
            continue
        if char == "$" and index + 1 < length and code[index + 1] == "(":
            stack.append("$")
            index += 2
            continue
        if char == "(":
            stack.append("(")
            index += 1
            continue
        if char == ")" and stack and stack[-1] in ("(", "$"):
            stack.pop()
            index += 1
            continue
        index += 1
    return quote


def _group_stays_open(code):
    """True when ``$(``, a backtick, or ``(`` is still open after this text."""
    stack = []
    return _feed_groups(code, stack) is not None or bool(stack)


def _line_ends_join(text):
    """True for a trailing &&, ||, or a single |."""
    if text.endswith(("&&", "||")):
        return True
    return text.endswith("|")


def _shell_structure(code):
    """Command-position case, list, operator-rhs, and brace deltas.

    ``echo done``, ``echo }``, and words inside ``$(...)``, backticks, or
    ``${...}`` are not the reserved word that closes an outer compound.
    ``!`` and ``time`` leave the next word in command position. An ``if``
    after ``&&`` / ``||`` / ``|`` is. An ``if`` before that operator is only
    a condition.
    """
    case_net = list_kw = rhs = brace = 0
    index = 0
    length = len(code)
    quote = None
    command = True
    after_op = False
    after_function = False
    frames = []
    while index < length:
        char = code[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            command = False
            after_op = False
            continue
        if char in ("'", '"'):
            quote = char
            command = False
            after_op = False
            index += 1
            continue
        if char in " \t":
            index += 1
            continue
        if char == "#" and (index == 0 or code[index - 1] in _WORD_BREAK):
            break
        if char == "$" and index + 1 < length and code[index + 1] == "{":
            depth = 1
            index += 2
            while index < length and depth:
                if code[index] == "\\":
                    index += 2
                    continue
                if code[index] == "{":
                    depth += 1
                elif code[index] == "}":
                    depth -= 1
                index += 1
            command = False
            after_op = False
            continue
        if char == ";" or (char == "&" and not code.startswith("&&", index)):
            command = True
            after_op = False
            index += 1
            continue
        if not frames and (code.startswith(("&&", "||"), index) or char == "|"):
            command = True
            after_op = True
            index += 2 if code.startswith(("&&", "||"), index) else 1
            continue
        if (char == "!" and not frames and command
                and (index + 1 >= length or code[index + 1] in " \t;|&")):
            index += 1
            continue
        if char == "`":
            if frames and frames[-1] == "b":
                frames.pop()
            else:
                frames.append("b")
            index += 1
            continue
        if char == "(":
            frames.append("p")
            command = True
            after_op = False
            index += 1
            continue
        if char == ")":
            if frames and frames[-1] == "p":
                frames.pop()
            command = True
            index += 1
            continue
        if char in "{}":
            if not frames and command:
                brace += 1 if char == "{" else -1
                if char == "{" and after_op:
                    rhs += 1
                elif char == "}" and rhs > 0:
                    rhs -= 1
            command = True
            after_op = False
            index += 1
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < length and (code[end].isalnum() or code[end] == "_"):
                end += 1
            word = code[index:end]
            delimited = end >= length or code[end] in " \t;|&"
            if not frames and after_function and delimited:
                after_function = False
                index = end
                continue
            after_function = False
            if not frames and command and delimited and word in {"time", "function"}:
                after_function = word == "function"
                index = end
                continue
            if not frames and command and delimited:
                if word == "case":
                    case_net += 1
                elif word == "esac":
                    case_net -= 1
                elif word in {"if", "while", "for", "until", "select"}:
                    list_kw += 1
                    if after_op:
                        rhs += 1
                elif word in {"fi", "done"}:
                    list_kw -= 1
                    if rhs > 0:
                        rhs -= 1
            command = False
            after_op = False
            index = end
            continue
        command = False
        after_op = False
        index += 1
    return case_net, list_kw, rhs, brace


def _join_open_before(lines, index):
    """True when a command before index is still open.

    A blank line or a comment does not finish an ``&&`` / ``||`` / ``|`` list,
    an unclosed ``$(``, backtick, or ``(``, a ``case``, or a compound command
    that belongs to that list. A function body on its own does not.
    """
    stack = []
    quote = None
    operator = False
    case_depth = 0
    list_depth = 0
    for line in lines[:index]:
        raw = line.rstrip(" \t\r")
        slash = (len(raw) - len(raw.rstrip("\\"))) % 2 == 1
        if quote is not None:
            quote = _feed_groups(line, stack, quote)
            if quote is not None or stack or slash or case_depth or list_depth:
                operator = True
            continue
        code = _unquoted_code(line)
        if code is None:
            quote = _feed_groups(line, stack, None)
            if slash or _line_ends_join(raw) or stack or quote is not None or case_depth or list_depth:
                operator = True
            else:
                operator = False
            continue
        if code == "":
            if case_depth or list_depth:
                operator = True
            continue
        case_net, list_kw, rhs, brace_delta = _shell_structure(code)
        case_depth = max(0, case_depth + case_net)
        # "if cond || cond; then" is a condition. "false && if" is a list body.
        pending = operator or list_depth > 0
        if pending:
            list_depth = max(0, list_depth + list_kw + brace_delta)
        else:
            list_depth = max(0, list_depth + rhs)
        quote = _feed_groups(code, stack, None)
        if quote is not None or slash or _line_ends_join(code) or stack or case_depth or list_depth:
            operator = True
        else:
            operator = False
    return operator or bool(stack) or quote is not None or case_depth > 0 or list_depth > 0


def _operator_suffix(line):
    """Raw text from the first unquoted && or ||. True when the line is ambiguous."""
    kind, cut = _line_scan(line)
    if kind in ("ambiguous", "open"):
        return True
    if kind == "comment":
        line = line[:cut]
    quote = None
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "#":
            return True
        if line.startswith(("&&", "||"), index) or line.startswith("|", index):
            return line[index:].rstrip(" \t\r")
        index += 1
    if quote:
        return True
    return None


def _heredoc_operator_count(line):
    """Count real here-document openers, not shifts, quotes, or comments."""
    kind, cut = _line_scan(line)
    if kind in ("ambiguous", "open"):
        return 2 if "<<" in line else 0
    text = line[:cut] if kind == "comment" else line
    count = 0
    quote = None
    arith = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if arith:
            if text.startswith("))", index):
                arith -= 1
                index += 2
                continue
            if text.startswith("$((", index):
                arith += 1
                index += 3
                continue
            index += 1
            continue
        if text.startswith("$((", index):
            arith += 1
            index += 3
            continue
        if text.startswith("<<<", index):
            index += 3
            continue
        if text.startswith("<<", index):
            count += 1
            index += 2
            continue
        index += 1
    return count


def _heredoc_signature(lines):
    """Start line, quoting, and body of each here-document. None if ambiguous."""
    signature = []
    index = 0
    while index < len(lines):
        count = _heredoc_operator_count(lines[index])
        if count == 0:
            index += 1
            continue
        if count != 1 or "<<-" in lines[index]:
            return None
        match = _SIMPLE_HEREDOC.search(lines[index])
        if match is None:
            return None
        delimiter = next(group for group in match.groups() if group is not None)
        quote = "'" if match.group(1) is not None else '"' if match.group(2) is not None else ""
        start = lines[index]
        index += 1
        body = []
        while index < len(lines) and lines[index] != delimiter:
            body.append(lines[index])
            index += 1
        if index >= len(lines):
            return None
        signature.append((start, quote, delimiter, tuple(body)))
        index += 1
    return tuple(signature)


def _backslash_joins(line):
    """A final odd backslash joins the next physical line.

    A backslash before a blank only escapes that blank, and a comment
    backslash does not continue. Treating either as a join hides ``<<``.
    """
    raw = line.rstrip("\r")
    if not raw.endswith("\\") or (len(raw) - len(raw.rstrip("\\"))) % 2 == 0:
        return False
    kind, index = _line_scan(raw)
    if kind == "comment" and isinstance(index, int) and index <= len(raw.rstrip("\\")):
        return False
    return True


def _logical_lines(lines):
    """Join a real trailing backslash so a split here-document opener is visible."""
    logical = []
    pending = None
    for line in lines:
        text = line if pending is None else pending + line
        if _backslash_joins(line):
            pending = text[:-1]
            continue
        logical.append(text)
        pending = None
    if pending is not None:
        return None
    return logical


def _span_ends_open(span):
    """True when this hunk still has a list, group, or brace open at the end.

    The closer may be a later hunk. An unchanged command between them would
    then run inside the new group.
    """
    stack = []
    quote = None
    operator = False
    brace = 0
    case_depth = 0
    compound = 0
    for line in span:
        raw = line.rstrip(" \t\r")
        slash = (len(raw) - len(raw.rstrip("\\"))) % 2 == 1
        if quote is not None:
            quote = _feed_groups(line, stack, quote)
            operator = True
            continue
        code = _unquoted_code(line)
        if code is None:
            return True
        if code == "":
            continue
        case_net, list_kw, rhs, brace_delta = _shell_structure(code)
        case_depth = max(0, case_depth + case_net)
        quote = _feed_groups(code, stack, None)
        brace += brace_delta
        if operator or compound:
            compound = max(0, compound + list_kw + brace_delta)
        else:
            compound = max(0, compound + rhs)
        if (quote is not None or slash or _line_ends_join(code) or stack or brace
                or case_depth or compound):
            operator = True
        else:
            operator = False
    return (operator or bool(stack) or quote is not None or brace != 0
            or case_depth > 0 or compound > 0)


def _trailing_join(span):
    """True when blanks or comments still leave a join onto the next command."""
    for line in reversed(span):
        code = _unquoted_code(line)
        if code is None:
            return True
        if code == "":
            continue
        return _continues_command(line)
    return False


def _no_trailing_payload(old_lines, new_lines):
    """Reject a non-empty line placed after the old file's last command."""
    import difflib
    last_real = max((index for index, line in enumerate(old_lines) if line != ""), default=-1)
    if last_real < 0:
        return all(line == "" for line in new_lines)
    mapped = None
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if not (i1 <= last_real < i2):
            continue
        if tag == "equal":
            mapped = j1 + (last_real - i1)
        elif tag == "replace":
            mapped = j1 + (last_real - i1)
            if mapped >= j2 or any(line != "" for line in new_lines[mapped + 1:j2]):
                return False
        else:
            return False
        break
    if mapped is None:
        return False
    return all(line == "" for line in new_lines[mapped + 1:])


def _command_segments(text):
    """Split on a command-ending semicolon. Quotes stay in one segment."""
    parts = []
    buf = []
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = None
            buf.append(char)
            index += 1
            continue
        if char in "'\"":
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            buf.append(char)
            buf.append(text[index + 1])
            index += 2
            continue
        if char == ";":
            piece = "".join(buf).strip()
            if piece:
                parts.append(piece)
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    piece = "".join(buf).strip()
    if piece:
        parts.append(piece)
    return parts


def _inner_command_rows(code, base):
    """Commands after ``then`` or ``do`` on this line sit one level deeper."""
    rows = []
    depth = base
    for segment in _command_segments(code):
        body = segment
        if body == "then" or body.startswith("then "):
            depth += 1
            body = body[4:].strip()
        elif body == "do" or body.startswith("do "):
            depth += 1
            body = body[2:].strip()
        if body and depth != base:
            rows.append((depth, body))
        head = body.split()[:1]
        if head in (["fi"], ["done"], ["esac"]):
            depth = max(base, depth - 1)
    return rows


def _depth_rows(lines):
    """Depth before each real command. Quotes and here-documents are not shell.

    The number is brace depth plus ``if`` / loop / ``case`` depth. A command
    that moves to a smaller number runs outside the group that used to skip it.
    """
    brace = compound = 0
    quote = None
    stack = []
    rows = []
    pending = None
    for line in lines:
        if pending is not None:
            if line == pending:
                pending = None
            continue
        if quote is not None:
            quote = _feed_groups(line, stack, quote)
            continue
        code = _unquoted_code(line)
        if code is None:
            quote = _feed_groups(line, stack, None)
            continue
        if code:
            base = brace + compound
            rows.append((base, line.strip()))
            rows.extend(_inner_command_rows(code, base))
            case_net, list_kw, _rhs, brace_delta = _shell_structure(code)
            brace = max(0, brace + brace_delta)
            compound = max(0, compound + list_kw + case_net)
        count = _heredoc_operator_count(line)
        if count == 1 and "<<-" not in line:
            match = _SIMPLE_HEREDOC.search(line)
            if match is not None:
                pending = next(group for group in match.groups() if group is not None)
        quote = _feed_groups(code, stack, None)
    return rows


def _moved_out_of_compound(old_lines, new_lines):
    """True when the same command sits at a different compound depth.

    Shallower means it now runs outside the group that used to skip it.
    Deeper means a closer such as ``fi`` was replaced by an ordinary word
    and the command now sits inside the group.
    """
    from collections import Counter
    skip = {"fi", "done", "esac", "else", "then", "do", "{", "}"}
    old_rows = Counter((depth, text) for depth, text in _depth_rows(old_lines)
                       if text and text not in skip)
    new_rows = Counter((depth, text) for depth, text in _depth_rows(new_lines)
                       if text and text not in skip)
    for text in {item for _depth, item in old_rows}:
        old_depths = Counter(depth for (depth, item), count in old_rows.items() if item == text
                             for _copy in range(count))
        new_depths = Counter(depth for (depth, item), count in new_rows.items() if item == text
                             for _copy in range(count))
        for depth in list(old_depths):
            matched = min(old_depths[depth], new_depths[depth])
            old_depths[depth] -= matched
            new_depths[depth] -= matched
        leftover_old = [depth for depth, count in old_depths.items() if count]
        leftover_new = [depth for depth, count in new_depths.items() if count]
        if leftover_old and leftover_new:
            return True
    return False


def _closed_compound_text(line):
    """Body of a compound that opens and closes on this line. None if it stays open."""
    code = _unquoted_code(line)
    if code is None:
        return None
    if code == "":
        return ()

    def depth(prefix):
        if not prefix:
            return 0
        case_net, list_kw, _rhs, brace = _shell_structure(prefix)
        paren = 0
        for index, char in enumerate(prefix):
            if char == "(" and not (index and prefix[index - 1] == "$"):
                paren += 1
            elif char == ")" and paren:
                paren -= 1
        return max(0, brace) + max(0, list_kw) + max(0, case_net) + paren

    if depth(code) != 0:
        return None
    parts = []
    start = None
    for index in range(1, len(code) + 1):
        current = depth(code[:index])
        if current > 0 and start is None:
            start = index - 1
        elif current == 0 and start is not None:
            parts.append(code[start:index])
            start = None
    return tuple(parts)


def _closed_compounds_preserved(old_lines, new_lines):
    """A one-line group may change around the braces, not inside them."""
    import difflib
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_bodies = []
        for line in old_lines[i1:i2]:
            body = _closed_compound_text(line)
            if body:
                old_bodies.append(body)
        new_bodies = []
        for line in new_lines[j1:j2]:
            body = _closed_compound_text(line)
            if body:
                new_bodies.append(body)
        for body in old_bodies:
            if body not in new_bodies:
                return False
            new_bodies.remove(body)
    return True


def _exit_barrier(segment):
    """True when this segment runs ``exit`` or ``return``.

    ``false || return`` stops the commands before it. ``echo return`` does not.
    """
    pieces = []
    buf = []
    quote = None
    index = 0
    while index < len(segment):
        char = segment[index]
        if quote:
            buf.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(segment):
            buf.append(char)
            buf.append(segment[index + 1])
            index += 2
            continue
        if segment.startswith(("&&", "||"), index) or char == "|":
            pieces.append("".join(buf).strip())
            buf = []
            index += 2 if segment.startswith(("&&", "||"), index) else 1
            continue
        buf.append(char)
        index += 1
    pieces.append("".join(buf).strip())
    return any(piece.split()[:1] in (["exit"], ["return"]) for piece in pieces)


def _exit_order_crossed(old_lines, new_lines):
    """True when a command moves to the other side of ``exit`` or ``return``.

    Editing one copy of a repeated command stays eligible. Only a copy that
    leaves the live side and appears after the barrier, or the reverse, is a move.
    """
    from collections import defaultdict
    def sequences(lines):
        grouped = defaultdict(list)
        for depth, text in _depth_rows(lines):
            for segment in _command_segments(text):
                grouped[depth].append(segment)
        return grouped

    def placed(sequence, text):
        before = after = 0
        for index, line in enumerate(sequence):
            if line != text:
                continue
            if any(_exit_barrier(later) for later in sequence[index + 1:]):
                before += 1
            elif any(_exit_barrier(earlier) for earlier in sequence[:index]):
                after += 1
        return before, after

    old_groups = sequences(old_lines)
    new_groups = sequences(new_lines)
    for depth in set(old_groups) | set(new_groups):
        old_seq = old_groups.get(depth, [])
        new_seq = new_groups.get(depth, [])
        if old_seq == new_seq:
            continue
        for text in set(old_seq) & set(new_seq):
            if text in {"fi", "done", "esac", "else", "then", "do", "{", "}"}:
                continue
            if text.split()[:1] in (["exit"], ["return"]):
                continue
            old_before, old_after = placed(old_seq, text)
            new_before, new_after = placed(new_seq, text)
            if ((new_before < old_before and new_after > old_after)
                    or (new_before > old_before and new_after < old_after)):
                return True
    return False


_PREVIEW_ORIGIN_HOST = re.compile(r'^\s*expected_origin="https://([^"]*)"\s*$')


def _preview_origin_consistent(content):
    """A preview origin host must be ``pre-`` plus this file's own origin host.

    The grafted result may still name the template host. This check is for the
    template itself, so a retargeted preview host cannot ride along with it.
    """
    identity = _stable_identity_lines(content)
    lines = _physical_lines(content)
    if not identity or lines is None:
        return False
    origin = re.fullmatch(r'EXPECTED_ORIGIN="https://([^"]+)"', identity["EXPECTED_ORIGIN"])
    if origin is None:
        return False
    previews = [match.group(1) for line in lines if (match := _PREVIEW_ORIGIN_HOST.fullmatch(line))]
    return not previews or all(host == "pre-" + origin.group(1) for host in previews)


def _substitution_marks(line):
    """Count command substitutions. Single quotes hide them; double quotes do not."""
    count = 0
    single = False
    index = 0
    while index < len(line):
        char = line[index]
        if single:
            if char == "'":
                single = False
            index += 1
            continue
        if char == "'":
            single = True
            index += 1
            continue
        if line.startswith("$(", index) or char == "`":
            count += 1
        index += 1
    return count


def _template_edit_keeps_commands(old, new):
    """Reject a template edit that can change which command runs.

    A generated script may receive the rest of a reviewed template. It may
    not receive an edit that splits a continued line, an &&/|| list, or a
    here-document, or that moves a command into or out of a group or past ``exit``.
    Same-depth edits inside a function stay eligible.
    """
    import difflib
    old_lines = _physical_lines(old)
    new_lines = _physical_lines(new)
    if old_lines is None or new_lines is None:
        return False
    if not _no_trailing_payload(old_lines, new_lines):
        return False
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_span = old_lines[i1:i2]
        new_span = new_lines[j1:j2]
        if _join_open_before(old_lines, i1):
            return False
        for line in old_span:
            if _continues_command(line) or _unquoted_code(line) is None:
                return False
        for line in new_span:
            raw = line.rstrip(" \t\r")
            if (len(raw) - len(raw.rstrip("\\"))) % 2 == 1:
                return False
            code = _unquoted_code(line)
            if code is None:
                return False
            if (len(code) - len(code.rstrip("\\"))) % 2 == 1:
                return False
        if _span_ends_open(old_span) or _trailing_join(new_span) or _span_ends_open(new_span):
            return False
        if any(_operator_suffix(line) is True for line in old_span):
            return False
        if sum(_substitution_marks(line) for line in new_span) > sum(
                _substitution_marks(line) for line in old_span):
            return False
        if len(old_span) == len(new_span):
            for left, right in zip(old_span, new_span):
                if _operator_suffix(left) != _operator_suffix(right):
                    return False
                old_host = _PREVIEW_ORIGIN_HOST.fullmatch(left)
                new_host = _PREVIEW_ORIGIN_HOST.fullmatch(right)
                if old_host and new_host and old_host.group(1) != new_host.group(1):
                    return False
        elif any(_operator_suffix(line) for line in old_span):
            return False
    old_logical = _logical_lines(old_lines)
    new_logical = _logical_lines(new_lines)
    if old_logical is None or new_logical is None:
        return False
    old_docs = _heredoc_signature(old_logical)
    new_docs = _heredoc_signature(new_logical)
    if old_docs is None or old_docs != new_docs:
        return False
    return not (
        _moved_out_of_compound(old_lines, new_lines)
        or not _closed_compounds_preserved(old_lines, new_lines)
        or _exit_order_crossed(old_lines, new_lines))


def _rendered_template(old, new, current, result):
    """True when the app script is the old template plus its own identity.

    The result is then the new template with that same label, port, and
    origin. A second local edit is not overwritten. The grafted script is
    checked again, so an identity line that continues a list cannot retarget
    the next command.
    """
    old_lines = _stable_identity_lines(old)
    new_lines = _stable_identity_lines(new)
    current_lines = _stable_identity_lines(current)
    result_lines = _stable_identity_lines(result)
    if not old_lines or not new_lines or not current_lines or not result_lines:
        return False
    if old_lines != new_lines:
        return False
    old_branch = _exact_branch_line(old)
    new_branch = _exact_branch_line(new)
    if old_branch != new_branch and not (
            old_branch == "TRACK_BRANCH=" + _DEFAULT_BRANCH
            and new_branch == "TRACK_BRANCH=" + _FALLBACK_BRANCH):
        return False
    restored_current = _with_template_identity(current, current_lines, old_lines)
    restored_result = _with_template_identity(result, result_lines, new_lines)
    if restored_current != old or restored_result != new:
        return False
    return (_template_edit_keeps_commands(old, new)
            and _template_edit_keeps_commands(current, result))


def _assignment_preserved(current, result):
    """Allow only the one branch spelling change. Any other line stays review.

    A blank line, comment, or echo can split a join, an ``&&`` list, or a
    here-document. Those edits are not safe on a host script.
    """
    import difflib
    current_lines = _physical_lines(current)
    result_lines = _physical_lines(result)
    if current_lines is None or result_lines is None:
        return False
    allowed = "TRACK_BRANCH=" + _DEFAULT_BRANCH
    fallback = "TRACK_BRANCH=" + _FALLBACK_BRANCH
    changed = False
    matcher = difflib.SequenceMatcher(a=current_lines, b=result_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        left = current_lines[i1:i2]
        right = result_lines[j1:j2]
        if not changed and left == [allowed] and right == [fallback]:
            changed = True
            continue
        return False
    return True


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
        if not _preview_origin_consistent(new):
            return None
        old_merge, current_merge = _align_default_branch_spelling(old, new, current)
        if current_merge == old_merge:
            result = new
        else:
            result = merge_text(old_merge, new, current_merge)
        if result is None:
            # The identity lines sit next to the edit, so merge-file conflicts.
            # Accept only the new template with this app's own three lines.
            current_identity = _stable_identity_lines(current)
            template_identity = _stable_identity_lines(new)
            synthesized = None
            if current_identity and template_identity:
                synthesized = _with_template_identity(new, template_identity, current_identity)
            if synthesized is not None and _rendered_template(old, new, current, synthesized):
                result = synthesized
        if result is None or not _identity_preserved(
                current, result, original_line, _exact_branch_line(result)):
            return None
        # A second local edit must stay review. The rendered template may update.
        if not _assignment_preserved(current, result) and not _rendered_template(
                old, new, current, result):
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

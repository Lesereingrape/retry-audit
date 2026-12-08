"""Find retry loops that re-issue a side-effecting request the server already accepted.

The bug class: a loop posts a request that creates something (a session, a reservation,
an invoice, a job), reads the response body, and an `except` clause in the same loop
treats a *decode* failure as a *transport* failure. The request landed, so the next
iteration creates a second copy of whatever the endpoint creates.

The domain knowledge that makes this findable statically is which exceptions reading a
body can raise. `aiohttp`'s `response.json()` raises `json.JSONDecodeError` (a
`ValueError`) *or* `aiohttp.ContentTypeError` (an `aiohttp.ClientError`, **not** a
`ValueError`). So a loop that guards `except ValueError: raise non_retryable` and then
handles `except aiohttp.ClientError` by sleeping still re-posts -- the one shape that
reaches the transport handler is the one the guard did not name.

Catching the decode error is not enough to call it a bug: the clause also has to run the
loop around again. `_retries()` walks the clause with the exception type bound, so an
`if not is_recoverable: break` whose flag came from `isinstance(e, (ClientConnectionError,
TimeoutError))` counts as an exit for a body-decoding failure and is left alone, while a
clause that reaches its sleep is reported.
"""

from __future__ import annotations

import ast
import io
import tokenize
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

# child -> direct parents, enough to answer "does `except P` also catch C?"
_EXCEPTION_PARENTS: dict[str, set[str]] = {
    "json.JSONDecodeError": {"ValueError"},
    "ValueError": {"Exception"},
    "UnicodeDecodeError": {"ValueError"},
    "aiohttp.ContentTypeError": {"aiohttp.ClientError"},
    "aiohttp.ClientError": {"Exception"},
    "aiohttp.ClientConnectorError": {"aiohttp.ClientOSError"},
    "aiohttp.ClientOSError": {"aiohttp.ClientConnectionError"},
    "aiohttp.ClientConnectionError": {"aiohttp.ClientError"},
    "aiohttp.ServerConnectionError": {"aiohttp.ClientConnectionError"},
    "aiohttp.ServerDisconnectedError": {"aiohttp.ServerConnectionError"},
    "aiohttp.ServerTimeoutError": {"aiohttp.ServerConnectionError", "asyncio.TimeoutError"},
    "aiohttp.ClientPayloadError": {"aiohttp.ClientError"},
    "asyncio.TimeoutError": {"OSError", "Exception"},
    "TimeoutError": {"OSError", "Exception"},
    "ConnectionError": {"OSError"},
    "OSError": {"Exception"},
    "httpx.HTTPError": {"Exception"},
    "httpx.DecodingError": {"httpx.HTTPError"},
    "httpx.JSONDecodeError": {"ValueError", "httpx.HTTPError"},
    "requests.RequestException": {"Exception"},
    "requests.HTTPError": {"requests.RequestException"},
    "requests.JSONDecodeError": {"ValueError", "requests.RequestException"},
    "Exception": {"BaseException"},
}

# what can escape from each spelling of "read the response body"
DECODE_RAISES: dict[str, set[str]] = {
    "json": {"json.JSONDecodeError"},
    "loads": {"json.JSONDecodeError"},
    "model_validate_json": {"json.JSONDecodeError", "ValueError"},
}
# `await response.json()` is the aiohttp API, and aiohttp checks the Content-Type before
# parsing, so a JSON body served as text/plain fails as ContentTypeError (an ClientError,
# not a ValueError). httpx and requests parse synchronously and raise neither.
ASYNC_JSON_RAISES = {"aiohttp.ContentTypeError"}
# requests re-raises the decode failure as its own error type, which is a RequestException
# as well as a ValueError, so `except requests.RequestException` catches it too.
SYNC_JSON_RAISES = {"requests.JSONDecodeError"}

SIDE_EFFECT_METHODS = {"post", "patch"}
# `mock.patch()` stands in for an attribute, it does not send a PATCH request. Matching the
# verb on the attribute name alone counted 102 of pip's 103 `.patch(` sites as mutating requests.
MOCK_ROOT_NAMES = {"mock", "mocker"}
MOCK_PATCH_MODULES = {"mock", "unittest.mock"}
RETRY_WORDS = ("retry", "retries", "attempt", "attempts", "backoff")
IGNORE_MARKER = "retry-audit: idempotent"
_KNOWN_TYPES = set(_EXCEPTION_PARENTS) | {
    parent for parents in _EXCEPTION_PARENTS.values() for parent in parents
}


def catches(parent: str, child: str) -> bool:
    """True when `except <parent>` also catches an exception raised as `<child>`."""
    if parent in ("bare", "BaseException"):
        return True
    if parent == child:
        return True
    seen = {child}
    frontier = [child]
    while frontier:
        for up in _EXCEPTION_PARENTS.get(frontier.pop(), ()):
            if up == parent:
                return True
            if up not in seen:
                seen.add(up)
                frontier.append(up)
    return False


@dataclass(frozen=True)
class Finding:
    file: str
    func: str
    loop_line: int
    call_line: int
    verb: str
    decode: str
    handler_line: int
    caught: tuple[str, ...]
    escaped: str
    """The exception that reaches the clause, as it is actually raised."""
    clause: str = ""
    """How the retry is spelled: `except Exception`, `@retry`, ..."""

    @property
    def message(self) -> str:
        return (
            f"{self.verb.upper()} at line {self.call_line} is sent again when `{self.decode}()` "
            f"raises {self.escaped}, retried by `{self.clause}` at line {self.handler_line}"
        )

    def __str__(self) -> str:
        return f"{self.file}:{self.call_line}: {self.func}: {self.message}"


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        base = _call_name(func.value)
        return f"{base}.{func.attr}" if base else func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _attr(func: ast.expr) -> str:
    name = _call_name(func)
    return name.rsplit(".", 1)[-1] if name else ""


def _mock_patcher_names(tree: ast.AST) -> set[str]:
    """Names in this file that spell the mocking patcher instead of an HTTP verb."""
    out = set(MOCK_ROOT_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(
                (alias.asname or alias.name).split(".")[0]
                for alias in node.names
                if alias.name in MOCK_PATCH_MODULES
            )
        elif isinstance(node, ast.ImportFrom) and node.module in MOCK_PATCH_MODULES:
            out.update(alias.asname or alias.name for alias in node.names)
    return out


def _is_mock_patching(func: ast.expr, mock_names: set[str]) -> bool:
    """True for `mock.patch(...)` and the bare `patch(...)` imported from a mocking module."""
    parts = _call_name(func).split(".")
    if len(parts) == 1:
        return parts[0] in mock_names
    return any(part in mock_names for part in parts[:-1])


def _handler_names(node: ast.ExceptHandler) -> tuple[str, ...]:
    if node.type is None:
        return ("bare",)
    elts = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
    named = tuple(_call_name(e) for e in elts if isinstance(e, (ast.Attribute, ast.Name)))
    return named or ("bare",)


def _assigned_names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            out.update(t.id for t in targets if isinstance(t, ast.Name))
    return out


def _value(node: ast.expr, state: dict, escaped: str, binder: str | None) -> bool | None:
    """Three-valued (True / False / None=unknown) value of `node` for `escaped`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name):
        return state.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _value(node.operand, state, escaped, binder)
        return None if inner is None else not inner
    if isinstance(node, ast.BoolOp):
        vals = [_value(v, state, escaped, binder) for v in node.values]
        if isinstance(node.op, ast.And):
            return False if False in vals else (True if all(v is True for v in vals) else None)
        return True if True in vals else (False if all(v is False for v in vals) else None)
    if isinstance(node, ast.Call) and _attr(node.func) == "isinstance" and len(node.args) == 2:
        arg = node.args[0]
        if binder is None or not (isinstance(arg, ast.Name) and arg.id == binder):
            return None
        tested = node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]]
        names = [_call_name(t) for t in tested if isinstance(t, (ast.Name, ast.Attribute))]
        if not names:
            return None
        if any(n and catches(n, escaped) for n in names):
            return True
        return False if all(n in _KNOWN_TYPES for n in names) else None
    return None


def _reaches(stmts: Iterable[ast.stmt], state: dict, escaped: str, binder: str | None) -> bool:
    """True when control can get past `stmts`, i.e. reach the next iteration of the loop."""
    for st in stmts:
        if isinstance(st, ast.Continue):
            return True
        if isinstance(st, (ast.Break, ast.Raise, ast.Return)):
            return False
        if isinstance(st, ast.If):
            test = _value(st.test, state, escaped, binder)
            if test is None:
                past = _reaches(st.body, dict(state), escaped, binder) or (
                    _reaches(st.orelse, dict(state), escaped, binder) if st.orelse else True
                )
                for name in _assigned_names(st):
                    state[name] = None
            elif test:
                past = _reaches(st.body, state, escaped, binder)
            else:
                past = _reaches(st.orelse, state, escaped, binder) if st.orelse else True
            if not past:
                return False
            continue
        if (
            isinstance(st, ast.Assign)
            and len(st.targets) == 1
            and isinstance(st.targets[0], ast.Name)
        ):
            state[st.targets[0].id] = _value(st.value, state, escaped, binder)
    return True


def _retries(handler: ast.ExceptHandler, escaped: str) -> bool:
    """Whether this clause really sends the request again when `escaped` is the failure."""
    return _reaches(handler.body, {}, escaped, handler.name)


def _commented_lines(source: str) -> dict[int, str]:
    """Trailing comment text per line, for the `retry-audit: idempotent` opt-out."""
    out: dict[int, str] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                out[token.start[0]] = out.get(token.start[0], "") + token.string
    except (tokenize.TokenError, IndentationError):
        pass
    return out


def _skips_content_type_check(node: ast.Call) -> bool:
    """`await resp.json(content_type=None)` never raises ContentTypeError.

    aiohttp guards the mimetype check with a truthiness test on the argument, so a
    literal ``None`` (or an empty string) removes that failure mode from the call.
    """
    for kw in node.keywords:
        if kw.arg == "content_type" and isinstance(kw.value, ast.Constant) and not kw.value.value:
            return True
    return False


def _decode_raises(
    spelling: str, awaited: bool, imports: set[str], *, skips_content_type: bool = False
) -> set[str]:
    out = set(DECODE_RAISES[spelling])
    if spelling == "json":
        if awaited:
            if not skips_content_type:
                out |= ASYNC_JSON_RAISES
        elif "requests" in imports:
            out |= SYNC_JSON_RAISES
    return out


class _Analyzer:
    """One retry region: which decode failures can still reach the construct that retries."""

    def __init__(
        self,
        file: str,
        func: str,
        region: ast.For | ast.While | ast.FunctionDef | ast.AsyncFunctionDef,
        comments: dict[int, str],
        imports: set[str],
        mock_names: set[str],
    ) -> None:
        self.file = file
        self.func = func
        self.region = region
        self.comments = comments
        self.imports = imports
        self.mock_names = mock_names
        self.awaited: set[int] = set()
        self.side_effects: list[tuple[int, str]] = []
        self.findings: list[Finding] = []

    def analyze(self) -> list[Finding]:
        for child in ast.iter_child_nodes(self.region):
            self.walk(child, {})
        return self.analyze_deduped()

    def walk(self, node: ast.AST, pending: dict[str, str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            self.awaited.add(id(node.value))
        if isinstance(node, ast.Call):
            attr = _attr(node.func)
            if attr in SIDE_EFFECT_METHODS:
                if not (attr == "patch" and _is_mock_patching(node.func, self.mock_names)):
                    self.side_effects.append((node.lineno, attr))
            elif attr in DECODE_RAISES:
                raises = _decode_raises(
                    attr,
                    id(node) in self.awaited,
                    self.imports,
                    skips_content_type=_skips_content_type_check(node),
                )
                for exc in raises:
                    pending.setdefault(exc, attr)
        if isinstance(node, ast.Try):
            self.visit_try(node, pending)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Try):
                self.visit_try(child, pending)
            else:
                self.walk(child, pending)

    def visit_try(self, node: ast.Try, pending: dict[str, str]) -> None:
        inner: dict[str, str] = {}
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ExceptHandler):
                continue
            if isinstance(child, ast.Try):
                self.visit_try(child, inner)
            else:
                self.walk(child, inner)
        for handler in node.handlers:
            if not inner:
                break
            names = _handler_names(handler)
            handled = {e for e in inner if any(catches(n, e) for n in names)}
            clause = "except " + ", ".join(names)
            for exc in sorted(handled):
                if _retries(handler, exc):
                    self.report(clause, names, handler.lineno, {exc}, inner)
            for exc in handled:
                inner.pop(exc, None)
        for child in list(node.orelse) + list(node.finalbody):
            if isinstance(child, ast.Try):
                self.visit_try(child, inner)
            else:
                self.walk(child, inner)
        pending.update(inner)

    def report(
        self,
        clause: str,
        names: tuple[str, ...],
        at_line: int,
        handled: set[str],
        decode_of: dict[str, str],
        call: tuple[str, int] | None = None,
    ) -> None:
        verb, call_line = call if call is not None else self.nearest_post(at_line)
        if not call_line:
            # Nothing in this region creates anything, so a retry cannot duplicate a record.
            return
        if IGNORE_MARKER in self.comments.get(call_line, ""):
            return
        for escaped in sorted(handled):
            self.findings.append(
                Finding(
                    file=self.file,
                    func=self.func,
                    loop_line=self.region.lineno,
                    call_line=call_line,
                    verb=verb,
                    decode=decode_of.get(escaped, "json"),
                    handler_line=at_line,
                    caught=names,
                    escaped=escaped,
                    clause=clause,
                )
            )

    def analyze_decorator(self, deco: tuple[int, str, tuple[str, ...]]) -> list[Finding]:
        """A `@retry` decorator re-runs the whole call, POST included."""
        line, clause, types = deco
        pending: dict[str, str] = {}
        for stmt in self.region.body:
            self.walk(stmt, pending)
        escaping = {e for e in pending if any(catches(t, e) for t in types)}
        side = self.side_effects[0] if self.side_effects else (0, "")
        first = (side[1], side[0])
        for exc in sorted(escaping):
            self.report(clause, types, line, {exc}, pending, call=first)
        return self.analyze_deduped()

    def analyze_deduped(self) -> list[Finding]:
        unique: dict[tuple[int, int, str], Finding] = {}
        for f in self.findings:
            unique.setdefault((f.call_line, f.handler_line, f.escaped), f)
        return sorted(unique.values(), key=lambda f: (f.call_line, f.handler_line, f.escaped))

    def nearest_post(self, before_line: int) -> tuple[str, int]:
        earlier = [s for s in self.side_effects if s[0] <= before_line] or self.side_effects
        return (earlier[-1][1], earlier[-1][0]) if earlier else ("", 0)


RETRY_DECORATORS = {"retry", "retry_async", "retry_sync", "on_exception"}


def _type_names(node: ast.expr) -> tuple[str, ...]:
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return tuple(_call_name(e) for e in elts if isinstance(e, (ast.Name, ast.Attribute)))


def _retried_types(call: ast.Call | None) -> tuple[str, ...]:
    """Which exceptions make the decorator run the function again; tenacity's default is all."""
    if call is not None and _attr(call.func) == "on_exception" and len(call.args) > 1:
        names = _type_names(call.args[1])
        if names:
            return names
    for kw in call.keywords if call is not None else ():
        if kw.arg != "retry":
            continue
        names = _picker_types(kw.value)
        if names:
            return names
        break
    return ("Exception",)


def _picker_types(picker: ast.expr) -> tuple[str, ...]:
    """The types named by `retry=retry_if_exception_type(...)`; empty for any other policy."""
    if not isinstance(picker, ast.Call) or not _attr(picker.func).startswith(
        "retry_if_exception_type"
    ):
        return ()
    return _type_names(picker.args[0]) if picker.args else ()


def _retry_decorator(
    decorators: list[ast.expr],
) -> tuple[int, str, tuple[str, ...]] | None:
    """(line, how it is spelled, exception types it retries on) for a retry decorator."""
    for node in decorators:
        head = node.func if isinstance(node, ast.Call) else node
        if _attr(head) not in RETRY_DECORATORS:
            continue
        clause = "@" + (_call_name(head) or "retry")
        types = _retried_types(node if isinstance(node, ast.Call) else None)
        return getattr(node, "lineno", 0), clause, types
    return None


def _is_retry_loop(loop: ast.For | ast.While) -> bool:
    body = " ".join(ast.dump(child).lower() for child in ast.iter_child_nodes(loop))
    if "sleep" in body:
        return True
    keyed = loop.target if isinstance(loop, ast.For) else loop.test
    return any(word in ast.dump(keyed).lower() for word in RETRY_WORDS)


def _imports(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            out.add(node.module.split(".")[0])
    return out


def scan_source(source: str, path: str = "<string>") -> list[Finding]:
    """Every place where a retry loop can re-send a request because reading its reply failed."""
    return _analyze(ast.parse(source, filename=path), path, source)


def _analyze(tree: ast.AST, path: str, source: str) -> list[Finding]:
    comments = _commented_lines(source)
    imports = _imports(tree)
    mock_names = _mock_patcher_names(tree)
    findings: list[Finding] = []
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    for func in funcs:
        deco = _retry_decorator(func.decorator_list)
        if deco:
            analyzer = _Analyzer(path, func.name, func, comments, imports, mock_names)
            findings.extend(analyzer.analyze_decorator(deco))
        for loop in [n for n in ast.walk(func) if isinstance(n, (ast.For, ast.While))]:
            if not _is_retry_loop(loop):
                continue
            analyzer = _Analyzer(path, func.name, loop, comments, imports, mock_names)
            findings.extend(analyzer.analyze())

    unique: dict[tuple[str, int, int, str], Finding] = {}
    for f in findings:
        unique.setdefault((f.file, f.call_line, f.handler_line, f.escaped), f)
    return sorted(unique.values(), key=lambda f: (f.file, f.call_line, f.handler_line, f.escaped))


@dataclass
class Stats:
    """What the checker actually sees in a tree, so a published count can be re-run."""

    files: int = 0
    unparsed: int = 0
    loops: int = 0
    decorators: int = 0
    posts: int = 0
    patches: int = 0
    mock_patches: int = 0
    findings: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    def merge(self, other: Stats) -> None:
        for key, value in other.as_dict().items():
            setattr(self, key, getattr(self, key) + value)

    def __str__(self) -> str:
        return (
            f"files={self.files} unparsed={self.unparsed} retry_loops={self.loops} "
            f"retry_decorators={self.decorators} post={self.posts} patch={self.patches} "
            f"mock_patch={self.mock_patches} findings={self.findings}"
        )


def stats_source(source: str, path: str = "<string>") -> Stats:
    """The same single pass the checker makes, counted rather than reported."""
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError):
        return Stats(unparsed=1)
    stats = Stats(files=1, findings=len(_analyze(tree, path, source)))
    mock_names = _mock_patcher_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            attr = _attr(node.func)
            if attr == "post":
                stats.posts += 1
            elif attr == "patch":
                key = "mock_patches" if _is_mock_patching(node.func, mock_names) else "patches"
                setattr(stats, key, getattr(stats, key) + 1)
        elif isinstance(node, (ast.For, ast.While)):
            stats.loops += _is_retry_loop(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stats.decorators += _retry_decorator(node.decorator_list) is not None
    return stats


def collect_stats(paths: Iterable[str | Path]) -> Stats:
    total = Stats()
    for file in _python_files(paths):
        try:
            source = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            total.unparsed += 1
            continue
        total.merge(stats_source(source, str(file)))
    return total


def _python_files(paths: Iterable[str | Path]) -> Iterable[Path]:
    for raw in paths:
        path = Path(raw)
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path]
        for file in files:
            if not _skip_path(file):
                yield file


def _skip_path(file: Path) -> bool:
    hidden = {".git", "node_modules", "build", ".venv"}
    return any(part.startswith(".") or part in hidden for part in file.parts)


def scan_paths(paths: Iterable[str | Path]) -> list[Finding]:
    out: list[Finding] = []
    for file in _python_files(paths):
        try:
            out.extend(scan_source(file.read_text(encoding="utf-8"), str(file)))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
    return out

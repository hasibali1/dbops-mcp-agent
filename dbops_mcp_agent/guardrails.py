"""Guardrails: the reason this server is safe to point an LLM at.

Defense in depth, because no single layer is trustworthy on its own:

1. The tools themselves only run fixed, parameterized catalog queries.
   There is no "run arbitrary SQL" tool.
2. Every statement still passes ``validate_readonly_sql`` before execution,
   so a future tool (or a compromised prompt) cannot smuggle a write past
   the backend. The validator rejects non-SELECT statements, multi-statement
   batches, data-modifying CTEs, SELECT ... INTO, and comment-obfuscated
   writes.
3. The database session is opened read-only where the engine supports it
   (PostgreSQL ``default_transaction_read_only``), with a statement timeout.
4. Results are row-capped before they reach the model.
5. The single write tool needs two independent switches: an operator
   config flag *and* a caller-presented approval token.

The validator is a belt, not the whole outfit: the real boundary is a
least-privilege database login. See the threat model in the README.
"""

from __future__ import annotations

import hmac
import re

from .config import HARD_MAX_ROWS, Config


class GuardrailError(Exception):
    """Raised when a statement or action violates a guardrail."""

    code = "guardrail_violation"


class WriteDisabledError(GuardrailError):
    code = "write_disabled"


# Keywords that must never appear as whole words in a read-only statement.
# INTO is included to block SELECT ... INTO (which creates a table).
_FORBIDDEN_KEYWORDS = frozenset(
    {
        "insert", "update", "delete", "merge", "upsert",
        "drop", "alter", "create", "truncate", "rename",
        "grant", "revoke", "deny",
        "exec", "execute", "call", "do",
        "copy", "into", "set", "use", "attach", "detach",
        "vacuum", "analyze", "reindex", "cluster",
        "backup", "restore", "shutdown", "kill",
        "pragma", "replace",
    }
)

# Stored-procedure / extended-procedure invocation prefixes (SQL Server).
_FORBIDDEN_PREFIXES = ("xp_", "sp_")

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _strip_literals_and_comments(sql: str) -> str:
    """Replace string literals, quoted identifiers, and comments with spaces.

    This runs before keyword checks so that ``WHERE note = 'delete me'`` is
    allowed while ``/* harmless */ DELETE ...`` is not. Comments become a
    single space (matching SQL semantics, where a comment is whitespace),
    so ``SEL/**/ECT`` stays two tokens and is rejected rather than being
    reassembled into SELECT.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "'" or ch == '"':
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:  # escaped '' or ""
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ? " if quote == "'" else " ident ")
        elif ch == "[":
            end = sql.find("]", i)
            i = n if end == -1 else end + 1
            out.append(" ident ")
        elif ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            i = n if end == -1 else end
            out.append(" ")
        elif ch == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
        elif ch == "$":
            # PostgreSQL dollar-quoting: $tag$ ... $tag$
            m = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", sql[i:])
            if m:
                tag = m.group(0)
                end = sql.find(tag, i + len(tag))
                i = n if end == -1 else end + len(tag)
                out.append(" ? ")
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> str:
    """Validate that ``sql`` is a single read-only statement.

    Returns the original SQL unchanged on success; raises GuardrailError
    otherwise. Allowed shapes: SELECT, WITH ... SELECT (no data-modifying
    CTE), and EXPLAIN SELECT / EXPLAIN WITH (never EXPLAIN ANALYZE, which
    executes the statement).
    """
    if not sql or not sql.strip():
        raise GuardrailError("empty statement")

    cleaned = _strip_literals_and_comments(sql).strip()

    # One statement only; a single trailing semicolon is fine.
    body = cleaned[:-1].strip() if cleaned.endswith(";") else cleaned
    if ";" in body:
        raise GuardrailError("multiple statements are not allowed")
    if not body:
        raise GuardrailError("empty statement")

    words = [w.lower() for w in _WORD_RE.findall(body)]
    if not words:
        raise GuardrailError("no recognizable statement")

    for word in words:
        if word in _FORBIDDEN_KEYWORDS:
            raise GuardrailError(f"forbidden keyword in read-only statement: {word.upper()}")
        if word.startswith(_FORBIDDEN_PREFIXES):
            raise GuardrailError(f"procedure invocation is not allowed: {word}")

    first = words[0]
    if first == "explain":
        # EXPLAIN ANALYZE executes; plain EXPLAIN of a SELECT does not.
        # ("analyze" is already in the forbidden set, belt and braces.)
        if len(words) < 2 or words[1] not in {"select", "with"}:
            raise GuardrailError("only EXPLAIN SELECT / EXPLAIN WITH is allowed")
    elif first == "with":
        if "select" not in words:
            raise GuardrailError("WITH must terminate in a SELECT")
    elif first != "select":
        raise GuardrailError(f"only SELECT statements are allowed, got: {first.upper()}")

    return sql


def clamp_limit(requested: int | None, config: Config) -> int:
    """Clamp a caller-requested limit to [1, effective row cap]."""
    cap = config.effective_max_rows
    if requested is None:
        return min(10, cap)
    try:
        value = int(requested)
    except (TypeError, ValueError):
        raise GuardrailError(f"limit must be an integer, got {requested!r}") from None
    return max(1, min(value, cap, HARD_MAX_ROWS))


def cap_rows(rows: list[dict], config: Config) -> tuple[list[dict], bool]:
    """Truncate ``rows`` to the configured cap; report whether it bit."""
    cap = config.effective_max_rows
    if len(rows) > cap:
        return rows[:cap], True
    return rows, False


def check_write_gate(config: Config, presented_token: str | None) -> None:
    """Enforce the two-switch rule for the write tool.

    Both must hold: the operator set DBOPS_ALLOW_WRITES=1, and the caller
    presents a token matching DBOPS_APPROVAL_TOKEN (constant-time compare).
    Either one alone is not enough, and the error says which switch is off
    without revealing the token.
    """
    if not config.allow_writes:
        raise WriteDisabledError(
            "write tools are disabled (set DBOPS_ALLOW_WRITES=1 to enable)"
        )
    if not config.approval_token:
        raise WriteDisabledError(
            "no approval token configured (set DBOPS_APPROVAL_TOKEN)"
        )
    if not presented_token or not hmac.compare_digest(
        presented_token, config.approval_token
    ):
        raise WriteDisabledError("missing or incorrect approval token")

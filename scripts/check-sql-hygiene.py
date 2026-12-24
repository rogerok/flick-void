#!/usr/bin/env python3
"""Enforce Void SQL hygiene invariants (`VOID-07`) across Flick sources and compiled SQL.

Checks two independent layers:
- Layer A (Flick source AST/token scan across `packages/` and `examples/`):
  - SQL-01: `is_null` / `is_not_null` applied to a `$capture` or `<binder>.<param>`
            inside `sql { ... }` (catch-all optional filter anti-pattern).
  - SQL-02: `coalesce` applied to a `$capture` or `<binder>.<param>` inside a `where`
            clause (`WHERE col = COALESCE($1, col)` bypass).
  - SQL-03: `is_in` subquery querying the same table as the enclosing `from ... in T`
            (inline or via a local module template helper such as `matching`).
  - SQL-04: `Sql.unsafe_query` / `Sql.unsafe_text` outside `packages/void-query/src/`.
  - SQL-05: 2+ `left_join` clauses combined with `group_by` and `count`/`count_all`
            in the same `sql { ... }` block (Cartesian row multiplication hazard).
- Layer B (Compiled SQL inspection via `flick inspect --emit output`):
  - SQL-06: Emitted SQL string literals containing dynamic-placeholder `IS NULL` /
            `IS NOT NULL` or `WHERE ... COALESCE($n, ...)` catch-all predicates.

Scope boundary: this script automates the mechanical `SQL-01`–`SQL-06` checks;
semantic `VOID-07` rules (such as separating flat `Option`-field `Filter` bags into
distinct `find`/`list`/`feed` operations) are enforced via Sych review (`.sych/rules.yaml`)
and structural query tests tracked under Issue #32.

Legacy violations in `Conduit.Server.Articles` and `Conduit.Server.Comments` are frozen
in `LEGACY_BASELINE` (tracked exclusively by Issue #32) under a strict ratchet:
- Any new violation anywhere fails immediately.
- Any increase above the frozen count fails immediately.
- Fixing a legacy violation without shrinking/removing its baseline entry also fails.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SQL_CLAUSES: frozenset[str] = frozenset(
    {
        "from",
        "join",
        "left_join",
        "on",
        "where",
        "group_by",
        "having",
        "order_by",
        "limit",
        "offset",
        "select",
        "union",
        "union_all",
        "insert_into",
        "values",
        "update",
        "set",
        "delete_from",
        "returning",
    }
)

ALLOWED_RAW_SQL_PREFIXES: tuple[str, ...] = ("packages/void-query/src/",)

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".flick",
        ".git",
        "dist",
        "node_modules",
        "vendor",
    }
)

# FROZEN LEGACY DEBT — DO NOT ADD ENTRIES OR INCREASE COUNTS (`VOID-07`).
# Tracked exclusively by Issue #32 (`[Query] Typed dynamic query builder...`).
# Entries may only shrink and must be deleted once #32 lands.
LEGACY_BASELINE: dict[tuple[str, str], int] = {
    ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-01"): 5,
    ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-03"): 2,
    ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-05"): 1,
    ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-06"): 5,
    ("examples/conduit/server/src/Conduit/Server/Comments.fl", "SQL-01"): 2,
    ("examples/conduit/server/src/Conduit/Server/Comments.fl", "SQL-06"): 2,
}

# Compiled SQL patterns (Layer B) matched on decoded string literals from `flick inspect`.
GENERATED_SQL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "dynamic-placeholder IS NULL / IS NOT NULL predicate",
        re.compile(r"^\s*IS\s+(?:NOT\s+)?NULL\)", re.IGNORECASE),
    ),
    (
        "placeholder IS NULL / IS NOT NULL predicate",
        re.compile(
            r"\$\d+\s*(?:AS\s+[A-Za-z0-9_ ]+\))?\s+IS\s+(?:NOT\s+)?NULL\b",
            re.IGNORECASE,
        ),
    ),
    (
        "WHERE equality/comparison against COALESCE over SQL placeholder",
        re.compile(
            r"(?:\bWHERE\b.*|(?:=|IS\s+NOT\s+DISTINCT\s+FROM)\s*\(?)\bCOALESCE\s*\(\s*(?:CAST\s*\()?\s*\$\d+",
            re.IGNORECASE,
        ),
    ),
    (
        # Intentional end-of-literal `$` anchor: Flick splits compiled Go/JS SQL strings
        # right before runtime `cast_open + "$N" + cast_close` concatenation, so
        # `where col == coalesce $x col` emits a literal ending literally in `= COALESCE(`.
        "equality comparison against COALESCE over dynamic placeholder",
        re.compile(
            r"(?:=|IS\s+NOT\s+DISTINCT\s+FROM)\s*\(?\s*COALESCE\s*\($",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class Token:
    kind: str  # "ident", "op", "punct", "string", "number", "subquery"
    text: str
    line: int
    col: int = 1
    subquery_idx: int | None = None


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str


@dataclass
class SqlBlock:
    line: int
    binder: str | None
    tokens: list[Token]
    children: list[SqlBlock]
    from_table: str | None = None


def _consume_block_comment(source: str, i: int, line: int) -> tuple[int, int]:
    """Advance past a possibly nested Flick `/* ... */` block comment."""
    n = len(source)
    depth = 1
    i += 2
    while i < n and depth > 0:
        if source[i : i + 2] == "/*":
            depth += 1
            i += 2
        elif source[i : i + 2] == "*/":
            depth -= 1
            i += 2
        else:
            if source[i] == "\n":
                line += 1
            i += 1
    return i, line


def _consume_raw_string(source: str, i: int, line: int) -> tuple[int, int, str] | None:
    """If `source[i:]` starts a Flick raw string `r#*"..."#*`, return `(end, line, text)`."""
    n = len(source)
    if source[i] != "r":
        return None
    j = i + 1
    hashes = 0
    while j < n and source[j] == "#":
        hashes += 1
        j += 1
    if j >= n or source[j] != '"':
        return None
    start = i
    j += 1
    closing = '"' + ("#" * hashes)
    while j < n:
        if source.startswith(closing, j):
            end = j + len(closing)
            return end, line, source[start:end]
        if source[j] == "\n":
            line += 1
        j += 1
    return n, line, source[start:n]


def _consume_string(source: str, i: int, line: int) -> tuple[int, int, str]:
    """Advance past a Flick double-quoted string literal, respecting escapes and `\\{...}`."""
    n = len(source)
    start = i
    i += 1
    while i < n:
        ch = source[i]
        if ch == "\\":
            if i + 1 < n and source[i + 1] == "{":
                i += 2
                interp_depth = 1
                while i < n and interp_depth > 0:
                    c2 = source[i]
                    if c2 == '"':
                        i, line, _ = _consume_string(source, i, line)
                    elif c2 == "{":
                        interp_depth += 1
                        i += 1
                    elif c2 == "}":
                        interp_depth -= 1
                        i += 1
                    else:
                        if c2 == "\n":
                            line += 1
                        i += 1
                continue
            if i + 1 < n and source[i + 1] == "\n":
                line += 1
            i += 2
            continue
        if ch == '"':
            i += 1
            return i, line, source[start:i]
        if ch == "\n":
            line += 1
        i += 1
    return n, line, source[start:n]


def tokenize_flick(source: str) -> list[Token]:
    """Lex Flick source into tokens, stripping comments and preserving 1-based line/col."""
    tokens: list[Token] = []
    n = len(source)
    i = 0
    line = 1
    line_start = 0
    two_char_ops = {"||", "&&", "==", "!=", "<=", ">=", "++", "->", "|>", ".."}

    while i < n:
        ch = source[i]

        if ch in " \t\r":
            i += 1
            continue
        if ch == "\n":
            line += 1
            i += 1
            line_start = i
            continue

        # Line comment (`//` or `///`).
        if source[i : i + 2] == "//":
            nl = source.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
            line += 1
            line_start = i
            continue

        # Nested block comment (`/* ... */`).
        if source[i : i + 2] == "/*":
            i, line = _consume_block_comment(source, i, line)
            last_nl = source.rfind("\n", 0, i)
            line_start = 0 if last_nl == -1 else last_nl + 1
            continue

        col = i - line_start + 1

        # Raw string literal (`r"..."`, `r#"..."#`).
        if ch == "r" and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] == "_")):
            raw = _consume_raw_string(source, i, line)
            if raw is not None:
                tok_line = line
                i, line, text = raw
                last_nl = source.rfind("\n", 0, i)
                line_start = 0 if last_nl == -1 else last_nl + 1
                tokens.append(Token("string", text, tok_line, col))
                continue

        # Double-quoted string literal.
        if ch == '"':
            tok_line = line
            i, line, text = _consume_string(source, i, line)
            last_nl = source.rfind("\n", 0, i)
            line_start = 0 if last_nl == -1 else last_nl + 1
            tokens.append(Token("string", text, tok_line, col))
            continue

        # Identifier or keyword.
        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            tokens.append(Token("ident", source[start:i], line, col))
            continue

        # Number literal.
        if ch.isdigit():
            start = i
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            tokens.append(Token("number", source[start:i], line, col))
            continue

        # Two-character operators.
        if source[i : i + 2] in two_char_ops:
            tokens.append(Token("op", source[i : i + 2], line, col))
            i += 2
            continue

        # Single-character punctuation / operator.
        kind = "punct" if ch in "(){}[],;.:$" else "op"
        tokens.append(Token(kind, ch, line, col))
        i += 1

    return tokens


def _find_matching(tokens: list[Token], open_idx: int, open_ch: str, close_ch: str) -> int | None:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        t = tokens[idx]
        if t.text == open_ch:
            depth += 1
        elif t.text == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return None


def _is_sql_query_start(tokens: list[Token], idx: int) -> tuple[str | None, int] | None:
    """If `tokens[idx]` starts `sql [binder] { ... }`, return `(binder, open_brace_idx)`."""
    if tokens[idx].kind != "ident" or tokens[idx].text != "sql":
        return None
    if idx > 0 and tokens[idx - 1].text == ".":
        return None
    if idx + 1 >= len(tokens):
        return None
    nxt = tokens[idx + 1]
    if nxt.text == "{":
        return None, idx + 1
    if (
        nxt.kind == "ident"
        and nxt.text not in {"table", "migration"}
        and nxt.text[0].islower()
        and idx + 2 < len(tokens)
        and tokens[idx + 2].text == "{"
    ):
        return nxt.text, idx + 2
    return None


def _extract_from_table(tokens: list[Token]) -> str | None:
    """Return `<Table>` from `from <alias> in <Table>` at bracket depth 0."""
    depth = 0
    for i, tok in enumerate(tokens):
        if tok.text in {"(", "{"}:
            depth += 1
        elif tok.text in {")", "}"}:
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "ident" and tok.text == "from":
            if i > 0 and tokens[i - 1].text in {".", "$"}:
                continue
            # `from <alias> in <Table>` (Table may be module-qualified `Schema.Articles`).
            if (
                i + 3 < len(tokens)
                and tokens[i + 1].kind == "ident"
                and tokens[i + 2].kind == "ident"
                and tokens[i + 2].text == "in"
                and tokens[i + 3].kind == "ident"
            ):
                table_parts = [tokens[i + 3].text]
                k = i + 4
                while (
                    k + 1 < len(tokens)
                    and tokens[k].text == "."
                    and tokens[k + 1].kind == "ident"
                ):
                    table_parts.append(tokens[k + 1].text)
                    k += 2
                return table_parts[-1]
    return None


def _parse_sql_block(
    tokens: list[Token],
    sql_idx: int,
    binder: str | None,
    open_brace_idx: int,
    inherited_binder: str | None = None,
) -> tuple[SqlBlock, int]:
    """Parse `sql [binder] { ... }` recursively, replacing nested subqueries with placeholders."""
    close_idx = _find_matching(tokens, open_brace_idx, "{", "}")
    if close_idx is None:
        close_idx = len(tokens) - 1

    effective_binder = binder if binder is not None else inherited_binder
    own_tokens: list[Token] = []
    children: list[SqlBlock] = []

    i = open_brace_idx + 1
    while i < close_idx:
        nested = _is_sql_query_start(tokens, i)
        if nested is not None:
            child_binder, child_open = nested
            child_block, child_close = _parse_sql_block(
                tokens, i, child_binder, child_open, inherited_binder=effective_binder
            )
            child_idx = len(children)
            children.append(child_block)
            own_tokens.append(
                Token("subquery", "<sql>", tokens[i].line, subquery_idx=child_idx)
            )
            i = child_close + 1
            continue
        own_tokens.append(tokens[i])
        i += 1

    block = SqlBlock(
        line=tokens[sql_idx].line,
        binder=effective_binder,
        tokens=own_tokens,
        children=children,
        from_table=_extract_from_table(own_tokens),
    )
    return block, close_idx


def _extract_module_sql_blocks(
    tokens: list[Token],
) -> tuple[list[SqlBlock], dict[str, str]]:
    """Extract all top-level `sql` blocks and map `let <fn> ... = sql { from _ in T }`."""
    blocks: list[SqlBlock] = []
    helper_tables: dict[str, str] = {}

    i = 0
    n = len(tokens)
    current_let_name: str | None = None
    saw_equals_after_let = False
    paren_depth = 0
    brace_depth = 0

    while i < n:
        tok = tokens[i]
        if (
            tok.col == 1
            and paren_depth == 0
            and brace_depth == 0
            and tok.kind == "ident"
            and tok.text == "let"
            and i + 1 < n
            and tokens[i + 1].kind == "ident"
        ):
            current_let_name = tokens[i + 1].text
            saw_equals_after_let = False
        elif paren_depth == 0 and brace_depth == 0 and tok.text == "=":
            saw_equals_after_let = True

        started = _is_sql_query_start(tokens, i)
        if started is not None:
            binder, open_brace = started
            block, close_idx = _parse_sql_block(tokens, i, binder, open_brace)
            blocks.append(block)
            if (
                current_let_name is not None
                and saw_equals_after_let
                and block.from_table is not None
                and current_let_name not in helper_tables
            ):
                helper_tables[current_let_name] = block.from_table
            i = close_idx + 1
            continue

        if tok.text == "(":
            paren_depth += 1
        elif tok.text == ")":
            paren_depth = max(0, paren_depth - 1)
        elif tok.text == "{":
            brace_depth += 1
        elif tok.text == "}":
            brace_depth = max(0, brace_depth - 1)
        i += 1

    return blocks, helper_tables


def _consume_atom(tokens: list[Token], idx: int) -> tuple[list[Token], int] | None:
    """Read one SQL argument atom (`$x`, `$a.b`, `$(...)`, `(...)`, `a.b`, subquery, literal)."""
    n = len(tokens)
    if idx >= n:
        return None
    tok = tokens[idx]

    if tok.text == "$":
        if idx + 1 >= n:
            return [tok], idx + 1
        if tokens[idx + 1].text == "(":
            end = _find_matching(tokens, idx + 1, "(", ")")
            if end is None:
                return tokens[idx:], n
            return tokens[idx : end + 1], end + 1
        if tokens[idx + 1].kind == "ident":
            end = idx + 2
            while (
                end + 1 < n
                and tokens[end].text == "."
                and tokens[end + 1].kind == "ident"
            ):
                end += 2
            return tokens[idx:end], end
        return [tok], idx + 1

    if tok.text == "(":
        end = _find_matching(tokens, idx, "(", ")")
        if end is None:
            return tokens[idx:], n
        return tokens[idx : end + 1], end + 1

    if tok.kind == "subquery":
        return [tok], idx + 1

    if tok.kind == "ident":
        end = idx + 1
        while (
            end + 1 < n
            and tokens[end].text == "."
            and tokens[end + 1].kind == "ident"
        ):
            end += 2
        return tokens[idx:end], end

    if tok.kind in {"number", "string"}:
        return [tok], idx + 1

    return None


def _unwrap_parens(expr: list[Token]) -> list[Token]:
    while len(expr) >= 2 and expr[0].text == "(" and expr[-1].text == ")":
        match_end = _find_matching(expr, 0, "(", ")")
        if match_end == len(expr) - 1:
            expr = expr[1:-1]
        else:
            break
    return expr


def _is_dynamic_sql_value(expr: list[Token], binder: str | None) -> bool:
    """Return True if `expr` is a `$capture` or `<binder>.<param>` (not a table column)."""
    inner = _unwrap_parens(expr)
    if not inner:
        return False
    if inner[0].text == "$":
        return True
    if (
        binder is not None
        and len(inner) >= 3
        and inner[0].kind == "ident"
        and inner[0].text == binder
        and inner[1].text == "."
        and inner[2].kind == "ident"
    ):
        return True
    return False


def _split_clauses(tokens: list[Token]) -> list[tuple[str, list[Token]]]:
    """Split a `SqlBlock`'s own tokens into `(clause_name, body_tokens)` at bracket depth 0."""
    clauses: list[tuple[str, list[Token]]] = []
    depth = 0
    current_name: str | None = None
    current_body: list[Token] = []

    for i, tok in enumerate(tokens):
        if tok.text in {"(", "{"}:
            depth += 1
        elif tok.text in {")", "}"}:
            depth = max(0, depth - 1)
        elif (
            depth == 0
            and tok.kind == "ident"
            and tok.text in SQL_CLAUSES
            and not (i > 0 and tokens[i - 1].text in {".", "$"})
        ):
            if current_name is not None:
                clauses.append((current_name, current_body))
            current_name = tok.text
            current_body = []
            continue
        elif depth == 0 and tok.text == ";":
            if current_name is not None:
                clauses.append((current_name, current_body))
                current_name = None
                current_body = []
            continue

        if current_name is not None:
            current_body.append(tok)

    if current_name is not None:
        clauses.append((current_name, current_body))
    return clauses


def _extract_spliced_helper_name(expr: list[Token]) -> str | None:
    """Extract `<helper>` from `$helper` or `$(helper arg1 ...)` (not `$record.field`)."""
    inner = _unwrap_parens(expr)
    if len(inner) < 2 or inner[0].text != "$":
        return None
    if len(inner) == 2 and inner[1].kind == "ident":
        return inner[1].text
    if inner[1].text == "(":
        body = _unwrap_parens(inner[1:])
        if body and body[0].kind == "ident":
            return body[0].text
    return None


def _check_sql_block(
    rel_path: str,
    block: SqlBlock,
    helper_tables: dict[str, str],
    violations: list[Violation],
) -> None:
    tokens = block.tokens
    clauses = _split_clauses(tokens)

    # SQL-01: `is_null` / `is_not_null` applied to a `$capture` or `<binder>.<param>`.
    for i, tok in enumerate(tokens):
        if (
            tok.kind == "ident"
            and tok.text in {"is_null", "is_not_null"}
            and not (i > 0 and tokens[i - 1].text == ".")
        ):
            atom = _consume_atom(tokens, i + 1)
            if atom is not None:
                arg_tokens, _ = atom
                if _is_dynamic_sql_value(arg_tokens, block.binder):
                    arg_preview = " ".join(t.text for t in arg_tokens)
                    violations.append(
                        Violation(
                            path=rel_path,
                            line=tok.line,
                            rule="SQL-01",
                            message=(
                                f"catch-all null check `{tok.text} {arg_preview}` on capture/param "
                                "(branch on Option in Flick or compose active predicates via Void.Query)"
                            ),
                        )
                    )

    # SQL-02: `coalesce` applied to a `$capture` or `<binder>.<param>` in `where`.
    for clause_name, body in clauses:
        if clause_name != "where":
            continue
        for i, tok in enumerate(body):
            if (
                tok.kind == "ident"
                and tok.text == "coalesce"
                and not (i > 0 and body[i - 1].text == ".")
            ):
                first = _consume_atom(body, i + 1)
                if first is None:
                    continue
                first_tokens, next_idx = first
                second = _consume_atom(body, next_idx)
                second_tokens = second[0] if second is not None else []
                if _is_dynamic_sql_value(first_tokens, block.binder) or _is_dynamic_sql_value(
                    second_tokens, block.binder
                ):
                    violations.append(
                        Violation(
                            path=rel_path,
                            line=tok.line,
                            rule="SQL-02",
                            message=(
                                "`coalesce` over capture/param inside `where` "
                                "(do not bypass optional filter checks with `col == coalesce $x col`)"
                            ),
                        )
                    )

    # SQL-03: self-table `is_in` subquery (`from a in T ... where is_in ... (sql { from _ in T })`
    # or `is_in ... $(helper ...)` where `helper` queries `T`).
    if block.from_table is not None:
        for i, tok in enumerate(tokens):
            if (
                tok.kind == "ident"
                and tok.text == "is_in"
                and not (i > 0 and tokens[i - 1].text == ".")
            ):
                lhs = _consume_atom(tokens, i + 1)
                if lhs is None:
                    continue
                _, rhs_start = lhs
                rhs = _consume_atom(tokens, rhs_start)
                if rhs is None:
                    continue
                rhs_tokens, _ = rhs
                unwrapped = _unwrap_parens(rhs_tokens)
                if (
                    len(unwrapped) == 1
                    and unwrapped[0].kind == "subquery"
                    and unwrapped[0].subquery_idx is not None
                ):
                    child = block.children[unwrapped[0].subquery_idx]
                    if child.from_table == block.from_table:
                        violations.append(
                            Violation(
                                path=rel_path,
                                line=tok.line,
                                rule="SQL-03",
                                message=(
                                    f"self-table `is_in` subquery over `{block.from_table}` "
                                    "(avoid wrapping a table in `WHERE id IN (SELECT ... FROM same_table)`)"
                                ),
                            )
                        )
                else:
                    helper = _extract_spliced_helper_name(rhs_tokens)
                    if helper is not None and helper_tables.get(helper) == block.from_table:
                        violations.append(
                            Violation(
                                path=rel_path,
                                line=tok.line,
                                rule="SQL-03",
                                message=(
                                    f"self-table `is_in` spliced template `{helper}` over `{block.from_table}` "
                                    "(avoid wrapping a table in `WHERE id IN $(matching ...)`)"
                                ),
                            )
                        )

    # SQL-05: 2+ `left_join` clauses combined with `group_by` and `count`/`count_all` aggregates.
    left_join_count = sum(1 for name, _ in clauses if name == "left_join")
    has_group_by = any(name == "group_by" for name, _ in clauses)
    if left_join_count >= 2 and has_group_by and _has_count_aggregate(clauses):
        violations.append(
            Violation(
                path=rel_path,
                line=block.line,
                rule="SQL-05",
                message=(
                    f"{left_join_count} `left_join` clauses combined with `group_by` and `count` "
                    "(Cartesian row multiplication corrupts aggregate counts; split aggregates or use EXISTS)"
                ),
            )
        )

    for child in block.children:
        _check_sql_block(rel_path, child, helper_tables, violations)


def _has_count_aggregate(clauses: list[tuple[str, list[Token]]]) -> bool:
    """Return True if `select`, `having`, or `order_by` invokes `count`/`count_all`."""
    for clause_name, body in clauses:
        if clause_name not in {"select", "having", "order_by"}:
            continue
        n = len(body)
        for idx, tok in enumerate(body):
            if tok.kind != "ident" or tok.text not in {"count", "count_all"}:
                continue
            if idx > 0 and body[idx - 1].text == ".":
                continue
            if idx + 1 < n and body[idx + 1].text in {"=", ":"}:
                continue
            if tok.text == "count_all":
                return True
            if _consume_atom(body, idx + 1) is not None:
                return True
    return False


def _check_raw_sql_usage(
    rel_path: str, tokens: list[Token], violations: list[Violation]
) -> None:
    """SQL-04: forbid `Sql.unsafe_query` / `Sql.unsafe_text` outside `packages/void-query/src/`."""
    if rel_path.startswith(ALLOWED_RAW_SQL_PREFIXES):
        return

    sql_aliases: set[str] = {"Sql"}
    unqualified_raw: set[str] = set()
    wildcard_exposed = False

    i = 0
    n = len(tokens)
    while i < n:
        if (
            tokens[i].kind == "ident"
            and tokens[i].text == "import"
            and i + 1 < n
            and tokens[i + 1].kind == "ident"
            and tokens[i + 1].text == "Sql"
        ):
            j = i + 2
            if j + 1 < n and tokens[j].text == "as" and tokens[j + 1].kind == "ident":
                sql_aliases.add(tokens[j + 1].text)
                j += 2
            if j + 1 < n and tokens[j].text == "exposing" and tokens[j + 1].text == "(":
                end = _find_matching(tokens, j + 1, "(", ")")
                if end is not None:
                    exposed = tokens[j + 2 : end]
                    if any(t.text == ".." for t in exposed):
                        unqualified_raw.update({"unsafe_query", "unsafe_text"})
                        wildcard_exposed = True
                    else:
                        for t in exposed:
                            if t.text in {"unsafe_query", "unsafe_text"}:
                                unqualified_raw.add(t.text)
                    i = end + 1
                    continue
        i += 1

    # Top-level `let unsafe_query`/`let unsafe_text` shadows `import Sql exposing (..)`.
    shadowed_raw: set[str] = set()
    if wildcard_exposed:
        for idx, tok in enumerate(tokens):
            if (
                tok.col == 1
                and tok.kind == "ident"
                and tok.text == "let"
                and idx + 1 < n
                and tokens[idx + 1].kind == "ident"
                and tokens[idx + 1].text in {"unsafe_query", "unsafe_text"}
            ):
                shadowed_raw.add(tokens[idx + 1].text)
        unqualified_raw -= shadowed_raw

    for idx, tok in enumerate(tokens):
        if (
            tok.kind == "ident"
            and tok.text in sql_aliases
            and idx + 2 < n
            and tokens[idx + 1].text == "."
            and tokens[idx + 2].kind == "ident"
            and tokens[idx + 2].text in {"unsafe_query", "unsafe_text"}
        ):
            violations.append(
                Violation(
                    path=rel_path,
                    line=tok.line,
                    rule="SQL-04",
                    message=(
                        f"raw SQL escape hatch `{tok.text}.{tokens[idx + 2].text}` is forbidden "
                        "outside `packages/void-query/src/`"
                    ),
                )
            )
        elif (
            tok.kind == "ident"
            and tok.text in unqualified_raw
            and not (idx > 0 and tokens[idx - 1].text == ".")
            and not (idx > 0 and tokens[idx - 1].kind == "ident" and tokens[idx - 1].text == "let")
            and not (idx + 1 < n and tokens[idx + 1].text in {"=", ":"})
            # Ignore `import ... exposing (...)` and `module ... exposing (...)` headers.
            and not _is_inside_import_exposing(tokens, idx)
        ):
            violations.append(
                Violation(
                    path=rel_path,
                    line=tok.line,
                    rule="SQL-04",
                    message=(
                        f"unqualified raw SQL escape hatch `{tok.text}` (imported from `Sql`) "
                        "is forbidden outside `packages/void-query/src/`"
                    ),
                )
            )


def _is_inside_import_exposing(tokens: list[Token], target_idx: int) -> bool:
    """Return True if `tokens[target_idx]` lies inside `import ... exposing (...)`."""
    # Walk backwards to the opening `(` of an enclosing paren group.
    depth = 0
    for j in range(target_idx - 1, -1, -1):
        t = tokens[j].text
        if t == ")":
            depth += 1
        elif t == "(":
            if depth == 0:
                return j > 0 and tokens[j - 1].kind == "ident" and tokens[j - 1].text == "exposing"
            depth -= 1
    return False


def analyze_flick_source(rel_path: str, source: str) -> list[Violation]:
    """Run all source-level SQL hygiene checks (`SQL-01`..`SQL-05`) on one Flick source."""
    tokens = tokenize_flick(source)
    violations: list[Violation] = []

    blocks, helper_tables = _extract_module_sql_blocks(tokens)
    for block in blocks:
        _check_sql_block(rel_path, block, helper_tables, violations)

    _check_raw_sql_usage(rel_path, tokens, violations)
    return violations


def _extract_module_name(source: str) -> str | None:
    match = re.search(r"(?m)^\s*module\s+([A-Z][A-Za-z0-9_.]*)\b", source)
    return match.group(1) if match else None


def _file_contains_sql(source: str) -> bool:
    """Return True if a Flick module defines any `sql { ... }` block or imports `Sql`."""
    tokens = tokenize_flick(source)
    for i, tok in enumerate(tokens):
        if _is_sql_query_start(tokens, i) is not None:
            return True
        if (
            tok.kind == "ident"
            and tok.text == "import"
            and i + 1 < len(tokens)
            and tokens[i + 1].text == "Sql"
        ):
            return True
    return False


def _decode_quoted_literals(generated_code: str) -> list[str]:
    """Decode double-quoted Go/JS string literals without corrupting non-ASCII UTF-8."""
    decoded: list[str] = []
    for match in re.finditer(r'"((?:\\.|[^"\\])*)"', generated_code):
        raw = match.group(1)
        try:
            text = json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            text = raw.replace(r'\"', '"').replace(r"\\", "\\")
        decoded.append(text)
    return decoded


def analyze_generated_output(rel_path: str, generated_code: str) -> list[Violation]:
    """Run Layer B (`SQL-06`) checks over compiled Go/JS backend output."""
    violations: list[Violation] = []
    for literal in _decode_quoted_literals(generated_code):
        for reason, pattern in GENERATED_SQL_PATTERNS:
            if pattern.search(literal):
                snippet = literal if len(literal) <= 96 else literal[:93] + "..."
                violations.append(
                    Violation(
                        path=rel_path,
                        line=0,
                        rule="SQL-06",
                        message=f"compiled SQL contains {reason}: {snippet!r}",
                    )
                )
                break
    return violations


def discover_flick_files(repo_root: Path) -> list[Path]:
    """Find all `.fl` files under `packages/` and `examples/`, skipping build/vendor dirs."""
    files: list[Path] = []
    for top in ("packages", "examples"):
        root = repo_root / top
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.fl")):
            rel_parts = path.relative_to(repo_root).parts
            if any(part in EXCLUDED_DIRS for part in rel_parts):
                continue
            files.append(path)
    return files


def discover_sql_modules(repo_root: Path) -> list[tuple[str, str, str, str]]:
    """Return `(member_dir, target, module_name, rel_path)` for SQL-bearing workspace modules."""
    manifest_path = repo_root / "flick.toml"
    if not manifest_path.is_file():
        return []
    root_cfg = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    members = root_cfg.get("workspace", {}).get("members", [])
    modules: list[tuple[str, str, str, str]] = []

    for member in members:
        member_dir = repo_root / member
        member_toml = member_dir / "flick.toml"
        if not member_toml.is_file():
            continue
        cfg = tomllib.loads(member_toml.read_text(encoding="utf-8"))
        source_dir = cfg.get("project", {}).get("source-dir", "src")
        target = cfg.get("build", {}).get("target", "go")
        src_root = member_dir / source_dir
        if not src_root.is_dir():
            continue
        for fl_file in sorted(src_root.rglob("*.fl")):
            rel_parts = fl_file.relative_to(repo_root).parts
            if any(part in EXCLUDED_DIRS for part in rel_parts):
                continue
            source = fl_file.read_text(encoding="utf-8")
            if not _file_contains_sql(source):
                continue
            mod_name = _extract_module_name(source)
            if mod_name is None:
                continue
            rel_path = fl_file.relative_to(repo_root).as_posix()
            modules.append((member, target, mod_name, rel_path))

    return modules


def inspect_compiled_sql(
    repo_root: Path, modules: list[tuple[str, str, str, str]]
) -> tuple[list[Violation], list[str]]:
    """Run `flick inspect --emit output` on each SQL-bearing module and check Layer B."""
    violations: list[Violation] = []
    errors: list[str] = []

    for member, target, mod_name, rel_path in modules:
        proc = subprocess.run(
            [
                "flick",
                "inspect",
                "--project",
                member,
                "--emit",
                "output",
                "--target",
                target,
                mod_name,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()[:3]
            errors.append(
                f"SQL-06 failed to inspect {mod_name} ({member}, target={target}): "
                f"exit={proc.returncode} {detail}"
            )
            continue
        violations.extend(analyze_generated_output(rel_path, proc.stdout))

    return violations, errors


def evaluate_baseline(
    violations: list[Violation],
    baseline: dict[tuple[str, str], int],
    *,
    strict: bool,
    include_generated: bool,
) -> tuple[list[str], list[str]]:
    """Compare actual violations against the frozen legacy ratchet baseline.

    Returns `(failures, info_lines)`.
    """
    filtered = [
        v for v in violations if include_generated or v.rule != "SQL-06"
    ]
    counts: Counter[tuple[str, str]] = Counter((v.path, v.rule) for v in filtered)
    failures: list[str] = []
    info: list[str] = []

    if strict:
        for v in filtered:
            loc = f"{v.path}:{v.line}" if v.line > 0 else v.path
            failures.append(f"{v.rule} {loc}: {v.message}")
        return failures, info

    active_baseline = {
        key: expected
        for key, expected in baseline.items()
        if include_generated or key[1] != "SQL-06"
    }

    # 1. Any violation in an unbaselined (file, rule) or exceeding the frozen count fails.
    for key, actual in sorted(counts.items()):
        path, rule = key
        allowed = active_baseline.get(key, 0)
        if actual > allowed:
            matching = [v for v in filtered if (v.path, v.rule) == key]
            if allowed == 0:
                failures.append(
                    f"NEW {rule} violation(s) in {path} (found {actual}, allowed 0):"
                )
            else:
                failures.append(
                    f"REGRESSION in {path} for {rule} (found {actual}, frozen baseline {allowed}):"
                )
            for v in matching:
                loc = f"{v.path}:{v.line}" if v.line > 0 else v.path
                failures.append(f"  - {loc}: {v.message}")
        else:
            info.append(
                f"LEGACY (Issue #32) {path} [{rule}]: {actual}/{allowed} frozen baseline"
            )

    # 2. Ratchet check: if a legacy violation was fixed, require shrinking/removing the baseline.
    for key, expected in sorted(active_baseline.items()):
        actual = counts.get(key, 0)
        if actual < expected:
            path, rule = key
            failures.append(
                f"STALE LEGACY BASELINE for {path} [{rule}]: found {actual}, baseline expects {expected} "
                "(shrink or remove this entry from LEGACY_BASELINE in scripts/check-sql-hygiene.py)"
            )

    return failures, info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enforce Void SQL hygiene invariants (VOID-07)."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Ignore frozen legacy baseline (#32) and fail on every violation.",
    )
    parser.add_argument(
        "--no-generated",
        action="store_true",
        help="Skip Layer B compiled SQL inspection (`flick inspect --emit output`).",
    )
    args = parser.parse_args(argv)
    repo_root: Path = args.repo.resolve()

    fl_files = discover_flick_files(repo_root)
    violations: list[Violation] = []
    for fl_file in fl_files:
        rel_path = fl_file.relative_to(repo_root).as_posix()
        violations.extend(
            analyze_flick_source(rel_path, fl_file.read_text(encoding="utf-8"))
        )

    inspect_errors: list[str] = []
    checked_modules: list[tuple[str, str, str, str]] = []
    if not args.no_generated:
        checked_modules = discover_sql_modules(repo_root)
        gen_violations, inspect_errors = inspect_compiled_sql(repo_root, checked_modules)
        violations.extend(gen_violations)

    failures, info = evaluate_baseline(
        violations,
        LEGACY_BASELINE,
        strict=args.strict,
        include_generated=not args.no_generated,
    )

    for line in info:
        print(line)

    if inspect_errors or failures:
        print("FAIL SQL hygiene check (VOID-07):")
        for err in inspect_errors:
            print(f"  - {err}")
        for fail in failures:
            print(f"  {fail}")
        return 1

    mode = "strict" if args.strict else "ratchet"
    print(
        f"PASS SQL hygiene check ({mode}): scanned {len(fl_files)} .fl file(s), "
        f"{len(checked_modules)} compiled SQL module(s), 0 new violations."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

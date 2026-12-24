"""The Windows hidden process inventory names the Connector's current launch sites.

Stdlib only: the table is read as text and the Connector modules as syntax trees.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
DOC = 'docs/windows-hidden-processes.md'
PACKAGE = 'src/bat_agent_connector'
HEADER = '| File and symbol |'
LINE = re.compile(r'^\| (?P<cite>.+?) \| (?P<what>.*) \| (?P<policy>[^|]*) \|$')
CITE = re.compile(r'^`(?P<path>[^`]+)` — `(?P<symbol>[^`]+)`$')
INVOKED = re.compile(r'^`(?P<path>[^`]+)` \(invoked by `(?P<symbol>[^`]+)` in `(?P<symbol_path>[^`]+)`\)$')
# Rust rows label their quote ("Standard child: ..."); these rows quote source text literally.
LITERAL = {'.py', '.mjs', '.js', '.cjs', '.ts', '.tsx', '.ps1'}
HIDDEN = ('hidden_process', {'create_subprocess_exec', 'create_subprocess_shell', 'run', 'popen'})
BOUNDED = ('_bounded', {'process_scope', 'exchange'})


class Row(NamedTuple):
    line: int
    path: str
    symbol: str
    symbol_path: str
    quote: str | None

    def name(self):
        return f'line {self.line}: `{self.path}` — `{self.symbol}`'


def parse(text):
    """Return the table's rows and the rows that cannot be read."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(HEADER)), None)
    if start is None:
        return [], [f'{DOC}: no table starting with {HEADER!r}']
    rows, problems = [], []
    for number, line in enumerate(lines[start + 2:], start + 3):
        if not line.startswith('|'):
            break
        match = LINE.match(line)
        cite = match and (CITE.match(match['cite']) or INVOKED.match(match['cite']))
        if not cite:
            problems.append(f'line {number}: cannot read the row: {line[:120]}')
            continue
        what = match['what']
        quote = what[1:-1] if len(what) > 1 and what[0] == what[-1] == '`' else None
        fields = cite.groupdict()
        rows.append(Row(number, fields['path'], fields['symbol'], fields.get('symbol_path') or fields['path'], quote))
    return rows, problems


def _source(root, path):
    file = root / path
    return file.read_text(encoding='utf-8') if file.is_file() else None


def citation_problems(rows, root=ROOT):
    """(a) Every row's path exists and contains its symbol."""
    problems = []
    for row in rows:
        if _source(root, row.path) is None:
            problems.append(f'{row.name()}: file does not exist')
            continue
        source = _source(root, row.symbol_path)
        if source is None or row.symbol not in source:
            problems.append(f'{row.name()}: `{row.symbol}` does not occur in `{row.symbol_path}`')
    return problems


def _definitions(source, symbol):
    tree = ast.parse(source)
    return [ast.get_source_segment(source, node) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol]


def quote_problems(rows, root=ROOT):
    """(b) A literal quote occurs in its file; a Python quote occurs in the definition its row names."""
    problems = []
    for row in rows:
        suffix = Path(row.path).suffix.lower()
        source = _source(root, row.path)
        if row.quote is None or suffix not in LITERAL or source is None:
            continue
        if suffix != '.py':
            if row.quote not in source:
                problems.append(f'{row.name()}: quoted construction is not in the file: {row.quote}')
            continue
        definitions = _definitions(source, row.symbol)
        if not definitions:
            problems.append(f'{row.name()}: no function or class named `{row.symbol}`')
        elif not any(row.quote in segment for segment in definitions):
            problems.append(f'{row.name()}: quoted construction is not in `{row.symbol}`: {row.quote}')
    return problems


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return '.'.join([node.id, *reversed(parts)])
    return None


def launch_sites(source):
    """Yield (line, enclosing function names, call) for hidden_process and _bounded launch references."""
    tree = ast.parse(source)
    modules, names = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            parent = node.module or ''
            relative = node.level == 1
            for alias in node.names:
                local = alias.asname or alias.name
                for module, calls in (HIDDEN, BOUNDED):
                    if ((relative and not parent) or parent == 'bat_agent_connector') and alias.name == module:
                        modules[local] = (module, calls)
                    if ((relative and parent == module) or parent == f'bat_agent_connector.{module}') and alias.name in calls:
                        names[local] = f'{module}.{alias.name}'
        elif isinstance(node, ast.Import):
            for alias in node.names:
                for module, calls in (HIDDEN, BOUNDED):
                    if alias.name == f'bat_agent_connector.{module}':
                        modules[alias.asname or alias.name] = (module, calls)

    def visit(node, functions):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Attribute) and _dotted(child.value) in modules:
                module, calls = modules[_dotted(child.value)]
                if child.attr in calls:
                    yield child.lineno, functions, f'{module}.{child.attr}'
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load) and child.id in names:
                yield child.lineno, functions, names[child.id]
            inner = functions
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = (*functions, child.name)
            yield from visit(child, inner)

    yield from visit(tree, ())


def launch_site_problems(rows, root=ROOT):
    """(c) Each hidden_process call and _bounded call site lies in a function named by a row of its file."""
    problems = []
    for file in sorted((root / PACKAGE).glob('*.py')):
        path = file.relative_to(root).as_posix()
        if file.name == 'hidden_process.py':
            continue  # the policy's own definitions
        symbols = {row.symbol for row in rows if row.path == path}
        for line, functions, call in launch_sites(file.read_text(encoding='utf-8')):
            if not symbols.intersection(functions):
                where = f'`{functions[-1]}`' if functions else 'module level'
                problems.append(f'{path}:{line}: {call} in {where} has no inventory row naming '
                                f'{" or ".join(f"`{name}`" for name in functions) or "a function"}')
    return problems


def _inventory():
    rows, problems = parse((ROOT / DOC).read_text(encoding='utf-8'))
    assert not problems, '\n'.join(problems)
    assert len(rows) > 100, 'the inventory table looks truncated'
    return rows


def test_every_row_names_an_existing_file_and_symbol():
    problems = citation_problems(_inventory())
    assert not problems, 'stale inventory rows:\n' + '\n'.join(problems)


def test_literal_quotes_match_the_current_source():
    problems = quote_problems(_inventory())
    assert not problems, 'stale inventory quotes:\n' + '\n'.join(problems)


def test_every_connector_launch_site_has_a_row():
    problems = launch_site_problems(_inventory())
    assert not problems, 'launch sites missing from the inventory:\n' + '\n'.join(problems)


def test_a_broken_copy_of_a_row_fails():
    head = ('| File and symbol | What it launches / launch expression | How it was fixed |\n'
            '| --- | --- | --- |\n')
    good = (f'| `{PACKAGE}/_bounded.py` — `process_scope` | `launch = asyncio.create_task(hidden_process.create_subprocess_exec(` '
            '| Shared helper. |')
    rows, problems = parse(head + good)
    assert len(rows) == 1 and not problems
    assert not citation_problems(rows) and not quote_problems(rows)
    assert not [p for p in launch_site_problems(rows) if p.startswith(f'{PACKAGE}/_bounded.py:')]

    (row,), _ = parse(head + good.replace('create_subprocess_exec(', 'create_subprocess_shell(', 1))
    assert quote_problems([row]) == [f'{row.name()}: quoted construction is not in `process_scope`: {row.quote}']

    (row,), _ = parse(head + good.replace('`process_scope`', '`process_scope_gone`', 1))
    assert citation_problems([row]) == [f'{row.name()}: `process_scope_gone` does not occur in `{row.path}`']
    assert any(p.startswith(f'{PACKAGE}/_bounded.py:') and '`process_scope`' in p
               for p in launch_site_problems([row]))

    unreadable = good.replace(' — ', ' - ', 1)
    assert parse(head + unreadable) == ([], [f'line 3: cannot read the row: {unreadable[:120]}'])

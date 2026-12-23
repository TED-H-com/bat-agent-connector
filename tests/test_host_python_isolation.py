"""Every Python helper the Connector starts on a host runs isolated from the account.

The Git runner starts a helper as `python3 ... -c <source>` through a login shell, in the
account's working directory (normally its home). A plain `python3 -c` puts that directory and
`PYTHONPATH` first on `sys.path`, so a `json.py` there replaces the standard module the helper
imports. `-I -S -B` ignores both, the user site directory and `site`, and writes no bytecode.
The source scan reads the Connector modules as syntax trees; the helpers run in local shells
against temporary Git repositories, never on a host.
"""
from __future__ import annotations

import ast
import asyncio
import os
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bat_agent_connector import cleanup, repository_sync

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'src/bat_agent_connector'
EXECUTABLE = r'(?:[\w./-]*/)?python(?:3(?:\.\d+)?)?'
INLINE = re.compile(r'(?<![\w./-])' + EXECUTABLE + r'(?![\w.-])')
NAMED = re.compile(EXECUTABLE)
OPTION = re.compile(r'-[A-Za-z]+')
PLANTED = 'raise RuntimeError("planted json.py replaced the standard module")\n'


def _c_start(options, *, open_ended=False):
    """None unless the options start `-c` (or may still get it appended); else whether `-I` precedes it."""
    flags, skip = '', False
    for option in options:
        if skip:
            skip = False
            continue
        if not isinstance(option, str) or not OPTION.fullmatch(option):
            return None
        for index, letter in enumerate(option[1:], 1):
            if letter == 'c':
                return 'I' in flags
            if letter == 'm':
                return None
            if letter in 'XW':  # the rest of the word, or else the next word, is its value
                skip = index == len(option) - 1
                break
            flags += letter
    return 'I' in flags if open_ended and flags else None


def _docstrings(tree):
    nodes = [tree, *(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))]
    return {id(n.body[0].value) for n in nodes
            if n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}


def _text(node):
    """String text of a constant or `+` chain; other operands become one opaque word."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is not None or right is not None:
            return (' \0 ' if left is None else left) + (' \0 ' if right is None else right)
    return None


def unisolated_starts(source):
    """Line numbers where the source builds a `python3 -c` start without `-I`."""
    tree = ast.parse(source)
    skip, found = _docstrings(tree), set()
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        text = _text(node)
        if text is not None:
            for match in INLINE.finditer(text):
                if _c_start(text[match.end():].split()) is False:
                    found.add(node.lineno)
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            for index, value in enumerate(values):
                if isinstance(value, str) and NAMED.fullmatch(value):
                    if _c_start(values[index + 1:], open_ended=True) is False:
                        found.add(node.lineno)
    return sorted(found)


def test_every_python_start_in_the_connector_is_isolated():
    offenders = []
    for path in sorted((ROOT / PACKAGE).rglob('*.py')):
        for line in unisolated_starts(path.read_text(encoding='utf-8')):
            offenders.append(f'{path.relative_to(ROOT)}:{line}')
    assert offenders == [], 'start these helpers with python3 -I -S -B -c: ' + ', '.join(offenders)


@pytest.mark.parametrize('source', [
    'run(host, "python3 -c " + shlex.quote(code) + " " + shlex.quote(arg))',
    'script = f"python3 -c {code} {arg}"',
    'cmd = "exec /usr/bin/python3 -S -B -c " + program',
    "cmd = 'python3 ' + '-c ' + program",
    "cmd = 'python3 -B -X utf8 -c ' + program",
    "argv = ['python3', '-c', program]",
    "argv = ('/usr/bin/python3.12', '-S', '-B') + ('-c', program)",
    "argv = ['python3', '-Sc', program]",
])
def test_the_scan_finds_a_plain_start(source):
    assert unisolated_starts(source) == [1]


@pytest.mark.parametrize('source', [
    'run(host, "python3 -I -S -B -c " + shlex.quote(code))',
    "cmd = 'exec /usr/bin/python3 -I -S -B -c ' + program",
    "argv = ['/usr/bin/python3', '-I', '-S', '-B'] + ['-c', program]",
    "argv = ('/runtime/bin/python3', '-I', '-c', 'pass')",
    "argv = ['python3', '-ISBc', program]",
    'words = (["python", "-m"], ["python3", "-m"])',
    'names = {"python": [".python-version", ".tool-versions"]}',
    'def f():\n    """Formerly ran python3 -c directly."""',
])
def test_the_scan_accepts_isolated_and_unrelated_text(source):
    assert unisolated_starts(source) == []


def _git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(path):
    (path / 'base.txt').write_text('base\n')
    _git(path, 'add', 'base.txt')
    _git(path, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'base')
    return _git(path, 'rev-parse', 'HEAD')


def _shell(script, cwd, env):
    return subprocess.run(['sh', '-c', script], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)


class ShellRunner:
    """Runs the exact command string the Connector sends, in a chosen directory and environment."""

    def __init__(self, cwd, env):
        self.cwd, self.env, self.commands = cwd, env, []

    def available(self, host):
        return host == 'h1'

    async def run(self, host, script, timeout_s=None):
        self.commands.append(script)
        result = await asyncio.to_thread(_shell, script, self.cwd, self.env)
        if result.returncode:
            raise RuntimeError(f'helper exited {result.returncode}: {result.stderr[-400:]}')
        return result.stdout


def cleanup_case(root):
    repo, worktree = root / 'clone', root / 'worktree'
    _git(root, 'init', '-q', '--template=', '-b', 'main', str(repo))
    _git(repo, 'config', 'batc.managed-clone', 'true')
    head = _commit(repo)
    _git(repo, 'worktree', 'add', '-q', '-b', 'batc/cp-fixture', str(worktree))
    ops = SimpleNamespace(context={'fleet': SimpleNamespace(config=SimpleNamespace(hosts={'h1': SimpleNamespace()}))})

    async def call(runner):
        ops.context['git_runner'] = runner
        return await cleanup._host_call(ops, 'h1', {'repository': str(repo), 'roots': [str(root)]})

    def check(result):
        assert result['exists'] is True and result['markers'] == {'batc.managed-clone': 'true'}
        assert result['worktrees'][str(worktree)]['head'] == head
        assert result['worktrees'][str(worktree)]['branch'] == 'batc/cp-fixture'
    return call, check


def repository_sync_case(root):
    operation = 'op_' + 'a' * 32
    clone = root / ('batc-published-' + operation[3:])
    worktree = clone / '.bat-worktrees' / ('batc-published-' + operation[3:15])
    branch = 'batc/published-' + operation[3:15]
    clone.mkdir()
    _git(clone, 'init', '-q', '--template=')
    _git(clone, 'config', '--local', 'batc.repository', 'o/r')
    head = _commit(clone)
    _git(clone, 'update-ref', 'refs/batc/published/' + operation[3:], head)
    _git(clone, 'worktree', 'add', '-q', '-b', branch, str(worktree), head)
    plan = {'operation_id': operation, 'clone_path': str(clone), 'worktree_path': str(worktree), 'branch': branch,
            'source_sha': head, 'markers': {'repository': 'o/r'},
            'config': {'managed_root': str(root), 'remote_url': 'https://example.invalid/o/r.git',
                       'sync': {'fetch_timeout_s': 60}}}
    ctx = SimpleNamespace(service=SimpleNamespace(context={}), target={'host': 'h1'})

    async def call(runner):
        ctx.service.context['git_runner'] = runner
        return await repository_sync.host_call(ctx, plan, 'read.carrier')

    def check(result):
        assert result == {'exists': True, 'pinned': True, 'carrier': {
            'clone_path': str(clone), 'worktree_path': str(worktree), 'branch': branch, 'head': head}}
    return call, check


@pytest.mark.parametrize('case', [cleanup_case, repository_sync_case])
async def test_helper_ignores_a_planted_module_in_the_directory_and_pythonpath(tmp_path, case):
    root = (tmp_path / 'managed').resolve()
    root.mkdir()
    call, check = case(root)
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
    clean, planted = tmp_path / 'clean-home', tmp_path / 'planted-home'
    clean.mkdir()
    planted.mkdir()
    (planted / 'json.py').write_text(PLANTED)
    expected = await call(ShellRunner(clean, env))
    check(expected)

    runner = ShellRunner(planted, {**env, 'PYTHONPATH': str(planted)})
    assert await call(runner) == expected
    assert runner.commands[-1].startswith('python3 -I -S -B -c ')

    # The same helper and request started plainly import the planted module from either place.
    argv = shlex.split(runner.commands[-1])
    plain = 'python3 -c ' + shlex.quote(argv[-2]) + ' ' + shlex.quote(argv[-1])
    for cwd, variables in ((planted, env), (clean, {**env, 'PYTHONPATH': str(planted)})):
        result = _shell(plain, cwd, variables)
        assert result.returncode != 0 and 'planted json.py replaced' in result.stderr

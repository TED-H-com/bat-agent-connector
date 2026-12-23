#!/usr/bin/env python3
"""Print "<family> <CODE>" for the session and resource refusals the Connector can raise.

Families:
  confinement      every code confinement.py raises, and every ConfinementRefused code elsewhere
  permissions      every code session_permissions.py raises, and every PermissionsRefused code elsewhere
  resource_policy  every code resource_policy.py raises or returns as a (code, reason) refusal
  not_sent         every *_NOT_SENT code raised anywhere
"""
import ast
import re
import sys
from pathlib import Path

CODE_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
RAISERS = {"ConfinementRefused", "PermissionsRefused", "ResourceReadOnly", "TaskControlRefused",
           "OperationError", "StepFailed", "NeedsAttention", "refuse"}
WHOLE_MODULE = {"confinement.py": "confinement", "session_permissions.py": "permissions",
                "resource_policy.py": "resource_policy"}
BY_CLASS = {"ConfinementRefused": "confinement", "PermissionsRefused": "permissions"}


def codes(node):
    """String codes a code expression can evaluate to: `"X"`, `a or "X"`, `"X" if c else "Y"`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value] if CODE_RE.match(node.value) else []
    if isinstance(node, ast.BoolOp):
        return [code for value in node.values for code in codes(value)]
    if isinstance(node, ast.IfExp):
        return codes(node.body) + codes(node.orelse)
    return []


def called(node):
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def refusal_tuple(node):
    """A literal (code, reason) pair, as returned by resource policy decisions."""
    if not isinstance(node, ast.Tuple) or len(node.elts) != 2:
        return []
    reason = node.elts[1]
    if not isinstance(reason, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Attribute, ast.BoolOp)):
        return []
    if isinstance(reason, ast.Constant) and not isinstance(reason.value, str):
        return []
    return codes(node.elts[0])


def scan(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    whole = WHOLE_MODULE.get(path.name)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and called(node) in RAISERS:
            argument = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "code"), None)
            for code in codes(argument) if argument is not None else []:
                if whole:
                    found.add((whole, code))
                if called(node) in BY_CLASS:
                    found.add((BY_CLASS[called(node)], code))
                if code.endswith("_NOT_SENT"):
                    found.add(("not_sent", code))
        elif whole == "resource_policy" and isinstance(node, ast.Tuple):
            found.update((whole, code) for code in refusal_tuple(node))
        elif whole == "resource_policy" and isinstance(node, ast.Assign):
            # cls.code = "X"  /  cls.code, cls.reason = "X", "..."
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "code":
                    found.update((whole, code) for code in codes(node.value))
        elif whole == "confinement" and isinstance(node, ast.Assign) and isinstance(node.value, ast.Set):
            # Recorded start identity codes are raised again from the registry entry.
            if any(isinstance(t, ast.Name) and t.id.endswith("_CODES") for t in node.targets):
                found.update((whole, code) for item in node.value.elts for code in codes(item))
    return found


def main():
    root = Path(sys.argv[1])
    found = set()
    for path in sorted(root.rglob("*.py")):
        found |= scan(path)
    for family, code in sorted(found):
        print(family, code)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""build_checks.py - Checks on a built tree that a clean merge does not catch.

Shared by stage 0 (removed API calls), stage 1 (import-time bim access) and
replay.py, so a curator can run the same checks locally before a build.

Generated with the assistance of an AI coding tool.
"""

import os
import re
import subprocess


def find_removed_api_calls(repo, branch, base_commit, merged):
    """Calls in `branch` to ifcopenshell.util/geom functions `base_commit` removed.

    A PR written against an older base still merges cleanly, and still
    compiles, if it calls a function upstream has since deleted - it fails only
    when that code runs. Build v0.9.0-alpha2610112059 shipped six such calls
    (util.placement.get_axis2placement / get_local_placement, replaced by
    get_placement). Compares the top-level functions at the oldest base any
    merged PR was written on with those at `base_commit`, then searches the
    whole built tree for calls to the ones that are gone.

    `merged` is [(pr_number, sha)] in merge order. Returns
    [{"file", "line", "call", "pr"}]; "pr" is the first merged PR carrying the
    line's commit, or None.
    """

    def git(*args):
        return subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )

    bases = {git("merge-base", base_commit, sha).stdout.strip() for _, sha in merged}
    bases.discard("")
    if not bases:
        return []
    oldest = min(bases, key=lambda c: int(git("log", "-1", "--format=%ct", c).stdout.strip() or 0))

    def functions(rev):
        found = set()
        listing = git("ls-tree", "-r", "--name-only", rev, "--",
                      "src/ifcopenshell-python/ifcopenshell/util/",
                      "src/ifcopenshell-python/ifcopenshell/geom/").stdout.split()
        for path in listing:
            if path.endswith(".py"):
                module = os.path.splitext(os.path.basename(path))[0]
                if module == "__init__":
                    module = os.path.basename(os.path.dirname(path))
                for name in re.findall(r"^def ([A-Za-z]\w*)\(", git("show", f"{rev}:{path}").stdout, re.M):
                    found.add((module, name))
        return found

    removed = sorted(functions(oldest) - functions(base_commit))
    calls = []
    for module, name in removed:
        pattern = rf"\b{re.escape(module)}\.{re.escape(name)}\("
        # Lines the base itself carries are upstream's own code, not something a
        # PR brought in: v0.9.0's ifc2ca called a function its own util had
        # removed, and the check blamed whichever PR first carried the commit.
        in_base = set()
        for line in git("grep", "-n", "-P", pattern, base_commit, "--", "src/*.py").stdout.splitlines():
            _, path, _, text = line.split(":", 3)
            in_base.add((path, text.strip()))
        hits = git("grep", "-n", "-P", pattern, branch, "--", "src/*.py")
        for line in hits.stdout.splitlines():
            _, path, lineno, text = line.split(":", 3)
            if (path, text.strip()) in in_base:
                continue
            blame = git("blame", "-L", f"{lineno},{lineno}", "--porcelain", branch, "--", path)
            commit = blame.stdout[:40]
            owner = next(
                (n for n, sha in merged
                 if commit and git("merge-base", "--is-ancestor", commit, sha).returncode == 0),
                None,
            )
            calls.append({"file": path, "line": int(lineno), "call": f"{module}.{name}", "pr": owner})
    return calls


def find_import_time_bim_access(bim_dir):
    """[(file, line, expression)] for `<pkg>.bim.*` lookups that run while a bim module loads.

    bonsai/bim/__init__.py imports every module under bim/ before
    `bonsai.bim` exists as an attribute of `bonsai`, so any of those modules
    reaching `bonsai.bim.something` at import time - a base class, a
    decorator, a default argument, a class or module-level statement - fails
    Bonsai's registration ("cannot access submodule 'bim' of module
    'bonsaiPR' (most likely due to a circular import)"). Release
    v0.9.0-alpha2611091347 shipped exactly that in group/operator.py; it
    compiled and merged cleanly. Function bodies run later and are fine, and
    `if TYPE_CHECKING:` blocks never run.
    """
    import ast

    def import_time(body):
        for st in body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from st.decorator_list
                yield from [d for d in st.args.defaults + st.args.kw_defaults if d]
            elif isinstance(st, ast.ClassDef):
                yield from st.bases
                yield from st.decorator_list
                yield from (k.value for k in st.keywords)
                yield from import_time(st.body)
            elif isinstance(st, ast.If) and "TYPE_CHECKING" in ast.unparse(st.test):
                yield from import_time(st.orelse)
            elif isinstance(st, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for field in ("test", "iter"):
                    if isinstance(getattr(st, field, None), ast.AST):
                        yield getattr(st, field)
                for field in ("body", "orelse", "finalbody"):
                    yield from import_time(getattr(st, field, []) or [])
                for handler in getattr(st, "handlers", []):
                    yield from import_time(handler.body)
            elif not isinstance(st, (ast.Import, ast.ImportFrom)):
                yield st

    found = []
    for root, _, files in os.walk(bim_dir):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in import_time(tree.body):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Attribute):
                        expr = ast.unparse(sub)
                        if re.match(r"^bonsai(PR)?\.bim\.\w+$", expr):
                            rel = os.path.relpath(path, bim_dir).replace(os.sep, "/")
                            found.append((rel, sub.lineno, expr))
    return sorted(set(found))

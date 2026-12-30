#!/usr/bin/env python3
"""branch_resolutions.py - Recover a curator's conflict resolutions from their build branch.

A curator who builds by hand resolves every collision between PRs once, on
their build branch. distill.py can harvest those resolutions only from merge
commits, and on a branch built by cherry-picking it finds none. This reads them
by context instead: for each conflict hunk, it finds the lines just outside the
hunk in the build branch's version of the file and takes what the branch has
between them.

Measured on 2026-12-10 (Frankenstein_build-0.9.0-alpha2612030024): 11 of 12
conflict hunks resolved uniquely; 4 of 5 dropped PRs would have landed. The
miss conflicted with upstream's newer code, which an older build branch cannot
hold.

Some resolutions are not conflicts at all: a merge can apply cleanly and still
be wrong, as #10478's library loading was when combined with #8352. So there is
also a divergence check: the functions a PR changes, compared with the build
branch's versions of them.

Generated with the assistance of an AI coding tool.
"""

import ast
import os
import py_compile
import re
import subprocess
import tempfile

MARKERS = ("<<<<<<<", "=======", ">>>>>>>", "|||||||")


def _context(lines, start, step, count):
    """Up to `count` non-blank, non-marker lines from `start`, walking by `step`."""
    out, i = [], start
    while 0 <= i < len(lines) and len(out) < count:
        if lines[i].strip() and not lines[i].startswith(MARKERS):
            out.append(lines[i])
        i += step
    return out if step > 0 else out[::-1]


def _find_block(lines, block, start=0):
    """(first, after_last) index pairs where `block`'s lines occur in order, ignoring blank lines."""
    hits = []
    for i in range(start, len(lines)):
        j, k = i, 0
        while j < len(lines) and k < len(block):
            if not lines[j].strip():
                j += 1
                continue
            if lines[j] != block[k]:
                break
            j += 1
            k += 1
        if k == len(block) and block:
            hits.append((i, j))
    return hits


def _sides(hunk):
    """The two sides of a conflict hunk's body (between its markers), dropping any base section."""
    ours, theirs, part = [], [], "ours"
    for line in hunk:
        if line.startswith("|||||||"):
            part = "base"
        elif line.startswith("======="):
            part = "theirs"
        elif part == "ours":
            ours.append(line)
        elif part == "theirs":
            theirs.append(line)
    return ours, theirs


def resolve_text(text, branch_text, min_context=3, max_context=12):
    """Resolve every conflict hunk in `text` from `branch_text`.

    Returns (resolved text or None, [result per hunk]); a result is "found",
    "ambiguous" or "not found". The context widens until it is unique.
    """
    lines, blines = text.split("\n"), branch_text.split("\n")
    out, results, i = [], [], 0
    while i < len(lines):
        if not lines[i].startswith("<<<<<<< "):
            out.append(lines[i])
            i += 1
            continue
        end = next((j for j in range(i, len(lines)) if lines[j].startswith(">>>>>>> ")), None)
        if end is None:
            return None, results + ["not found"]
        cands = []
        for count in range(min_context, max_context + 1):
            before = _context(lines, i - 1, -1, count)
            after = _context(lines, end + 1, 1, count)
            cands = []
            for _, b_end in _find_block(blines, before):
                for a_start, _ in _find_block(blines, after, b_end):
                    cands.append(blines[b_end:a_start])
                    break
            if len(cands) <= 1:
                break
        if len(cands) != 1:
            # No unique context: if exactly one side appears verbatim in the branch,
            # the curator took that side. #10681 against #8242 needed this - the hunk
            # moved, but the branch carries #8242's block unchanged.
            sides = []
            for side in _sides(lines[i + 1:end]):
                body = [l for l in side if l.strip()]
                if body and _find_block(blines, body):
                    sides.append(side)
            if len(sides) == 1:
                cands = [sides[0]]
        if len(cands) == 1:
            results.append("found")
            out.extend(cands[0])
        else:
            results.append("ambiguous" if cands else "not found")
            out.extend(lines[i:end + 1])
        i = end + 1
    resolved = "\n".join(out)
    return (None if "<<<<<<< " in resolved else resolved), results


def compiles(path, text):
    if not path.endswith(".py"):
        return True
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(text)
    try:
        py_compile.compile(f.name, doraise=True)
        return True
    except py_compile.PyCompileError:
        return False
    finally:
        os.unlink(f.name)


class Resolver:
    """Merges with conflicts resolved from a build branch, written as commits without touching the work tree."""

    def __init__(self, repo, branch):
        self.repo = repo  # replay.Repo
        self.branch = repo.resolve(branch)
        if not self.branch:
            raise SystemExit(f"--resolve-from {branch!r} does not resolve in {repo.path}")
        self.branch_name = branch

    def blob(self, rev, path):
        r = subprocess.run(["git", "-C", self.repo.path, "show", f"{rev}:{path}"], capture_output=True)
        return r.stdout.decode("utf-8", "replace").replace("\r\n", "\n") if r.returncode == 0 else None

    def merge(self, head, sha, message="replay"):
        """(commit, report) merging sha onto head, resolving conflicts from the branch; (None, report) if it cannot."""
        r = self.repo.git("merge-tree", "--write-tree", "--name-only", "--no-messages", head, sha)
        tree = r.stdout.split()[0] if r.stdout.split() else ""
        if r.returncode == 0:
            return self.repo.git("commit-tree", tree, "-p", head, "-p", sha, "-m", message).stdout.strip(), {}
        files = [f for f in r.stdout.splitlines()[1:] if f.strip()]
        report, resolved = {}, {}
        for path in files:
            text, btext = self.blob(tree, path), self.blob(self.branch, path)
            if text is None or btext is None:
                report[path] = ["missing on the branch" if btext is None else "unreadable"]
                continue
            new, results = resolve_text(text, btext)
            report[path] = results
            if new is None or not compiles(path, new):
                if new is not None:
                    report[path] = results + ["does not compile"]
                continue
            resolved[path] = new
        if len(resolved) != len(files):
            return None, report
        return self._commit(tree, resolved, head, sha, message), report

    def _commit(self, tree, files, *parents_and_message):
        *parents, message = parents_and_message
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
            def git(*args, data=None):
                return subprocess.run(["git", "-C", self.repo.path, *args], env=env, input=data, capture_output=True)
            git("read-tree", tree)
            for path, text in files.items():
                sha = git("hash-object", "-w", "--stdin", data=text.encode("utf-8")).stdout.decode().strip()
                mode = git("ls-files", "-s", "--", path).stdout.decode().split(" ")[0] or "100644"
                git("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
            new_tree = git("write-tree").stdout.decode().strip()
        args = ["commit-tree", new_tree]
        for p in parents:
            args += ["-p", p]
        return self.repo.git(*args, "-m", message).stdout.strip()


def _functions(text):
    """{qualified name: (first line, last line, source)} for every function in `text`."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    lines, out = text.split("\n"), {}

    def walk(nodes, prefix=""):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + node.name
                if not isinstance(node, ast.ClassDef):
                    src = "\n".join(l.rstrip() for l in lines[node.lineno - 1:node.end_lineno])
                    out[name] = (node.lineno, node.end_lineno, src)
                walk(node.body, name + ".")

    walk(tree.body)
    return out


def divergence(resolver, base, tip, prs):
    """{pr: [file::function]} where the replayed tip differs from the branch, in functions each PR changes.

    `prs` is [(number, sha)]. Reports differences, not errors: a curator's later
    fix, a deliberate change on the PR, or glue between PRs all show up here.
    """
    repo, out = resolver.repo, {}
    for n, sha in prs:
        mb = repo.git("merge-base", base, sha).stdout.strip()
        paths = [p for p in repo.git("diff", "--name-only", mb, sha).stdout.split() if p.endswith(".py")]
        found = []
        for path in paths:
            mine, theirs = resolver.blob(tip, path), resolver.blob(resolver.branch, path)
            pr_text = resolver.blob(sha, path)
            if not (mine and theirs and pr_text):
                continue
            diff = repo.git("diff", "-U0", mb, sha, "--", path).stdout
            changed = set()
            for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.M):
                start, count = int(m.group(1)), int(m.group(2) or 1)
                changed.update(range(start, start + max(count, 1)))
            touched = {name for name, (a, b, _) in _functions(pr_text).items() if changed & set(range(a, b + 1))}
            f_mine, f_theirs = _functions(mine), _functions(theirs)
            for name in sorted(touched):
                if name in f_mine and name in f_theirs and f_mine[name][2] != f_theirs[name][2]:
                    found.append(f"{path}::{name}")
        if found:
            out[n] = found
    return out

#!/usr/bin/env python3
"""residue_explain.py - Say what each residue commit on a build branch actually is.

distill.py calls a first-parent commit "residue" when it belongs to no PR. On
the 2026-12-10 branch all three residue commits belonged somewhere, and finding
out where took a trip through another project's session logs:

- a squash of an open PR the curator applied as one commit (#8879);
- a fix joining two PRs, belonging to neither (mirror sync: #7003 and #10348);
- a fix joining two of the curator's own PRs (library row file: #10478, #10479).

This checks each residue commit three ways, cheapest first:

1. Squash: does its change match the combined diff of an open PR? Candidates
   are PRs its message names, then open PRs touching the same files.
2. Glue: blame the lines it changes, at its parent on the branch, and map the
   blamed commits to PRs. Two or more PRs make it glue between them, with a
   glue entry ready to fill in; one makes it a fix for that PR.
3. Fork: is it on a branch of the curator's fork, not yet a PR?

Generated with the assistance of an AI coding tool.
"""

import re
import subprocess
from collections import Counter

RE_PR_MENTION = re.compile(r"(?:#|/pull/)(\d{3,6})\b")
SQUASH_OVERLAP = 0.8  # share of the commit's added lines a PR must also add


def _git(repo, *args, input=None):
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8",
        errors="replace", input=input,
    )


def _patch_id_of_diff(repo, diff_text):
    out = _git(repo, "patch-id", "--stable", input=diff_text).stdout.split()
    return out[0] if out else None


def _added_lines(diff_text):
    return {
        line[1:].strip() for line in diff_text.splitlines()
        if line.startswith("+") and not line.startswith("+++") and line[1:].strip()
    }


class Explainer:
    def __init__(self, repo, base, branch, pr_heads, branch_prs, cherry_map, open_prs=None, fork_refs=None,
                 merged_heads=None):
        """
        pr_heads    {pr (str): head sha} for every mirrored PR ref
        branch_prs  PR numbers (int) the branch carries, in its order
        cherry_map  {branch commit sha: pr (int)} for commits cherry-picked from PRs
        open_prs    PR numbers (str) known to be open, for the squash scan; None skips it
        fork_refs   {branch name: head sha} on the curator's fork, or None
        merged_heads {pr (int): sha} the commit the branch merged for each PR; a PR's
                    head may have moved since, so blame is mapped against both
        """
        self.repo, self.base, self.branch = repo, base, branch
        self.pr_heads = pr_heads
        self.branch_prs = list(branch_prs)
        self.cherry_map = cherry_map
        self.open_prs = open_prs
        self.fork_refs = fork_refs
        self.merged_heads = merged_heads or {}
        self._contains = {}
        self._pr_diff = {}
        self._pr_files = None
        self._fork_patch_ids = None

    # -- squash ------------------------------------------------------------- #

    def pr_diff(self, pr):
        if pr not in self._pr_diff:
            head = self.pr_heads.get(pr)
            self._pr_diff[pr] = _git(self.repo, "diff", f"{self.base}...{head}").stdout if head else ""
        return self._pr_diff[pr]

    def pr_files(self):
        """{path: {pr}} over open PRs, built once."""
        if self._pr_files is None:
            self._pr_files = {}
            for pr in self.open_prs or ():
                head = self.pr_heads.get(pr)
                if not head:
                    continue
                for path in _git(self.repo, "diff", "--name-only", f"{self.base}...{head}").stdout.split():
                    self._pr_files.setdefault(path, set()).add(pr)
        return self._pr_files

    def squash_of(self, sha, message, files):
        diff = _git(self.repo, "show", "--format=", sha).stdout
        mine_pid, mine_added = _patch_id_of_diff(self.repo, diff), _added_lines(diff)
        mentioned = [p for p in dict.fromkeys(RE_PR_MENTION.findall(message)) if p in self.pr_heads]
        candidates = list(mentioned)
        if self.open_prs is not None:
            by_file = self.pr_files()
            touching = Counter(pr for f in files for pr in by_file.get(f, ()))
            candidates += [pr for pr, _ in touching.most_common(20) if pr not in candidates]
        best = None
        for pr in candidates:
            theirs = self.pr_diff(pr)
            if not theirs:
                continue
            if mine_pid and mine_pid == _patch_id_of_diff(self.repo, theirs):
                return {"pr": int(pr), "match": "exact"}
            if mine_added:
                share = len(mine_added & _added_lines(theirs)) / len(mine_added)
                if share >= SQUASH_OVERLAP and (best is None or share > best["share"]):
                    best = {"pr": int(pr), "match": f"{share:.0%} of its added lines", "share": share}
        if best:
            best.pop("share")
        return best

    # -- glue --------------------------------------------------------------- #

    def prs_containing(self, sha):
        """PRs (int) the branch carries whose history holds `sha`, or 'upstream'."""
        if sha in self._contains:
            return self._contains[sha]
        if sha in self.cherry_map:
            out = {self.cherry_map[sha]}
        elif _git(self.repo, "merge-base", "--is-ancestor", sha, self.base).returncode == 0:
            out = "upstream"
        else:
            out = set()
            for pr in self.branch_prs:  # build order: the first PR holding it wrote it
                heads = {self.merged_heads.get(pr), self.pr_heads.get(str(pr))} - {None}
                if any(_git(self.repo, "merge-base", "--is-ancestor", sha, h).returncode == 0 for h in heads):
                    out = {pr}
                    break
        self._contains[sha] = out
        return out

    def blamed_prs(self, sha):
        """Counter of PRs owning the lines `sha` changes (and the lines its additions sit next to)."""
        owners = Counter()
        diff = _git(self.repo, "diff", "-U0", f"{sha}^", sha).stdout
        path = None
        for line in diff.splitlines():
            if line.startswith("--- a/"):
                path = line[6:]
            elif line.startswith("--- /dev/null"):
                path = None
            m = re.match(r"^@@ -(\d+)(?:,(\d+))? ", line)
            if not (m and path):
                continue
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            # Removed or changed lines are blamed themselves; a pure insertion is
            # blamed by the line it follows, which places it.
            first, last = (start, start + count - 1) if count else (max(start, 1), max(start, 1))
            blame = _git(self.repo, "blame", "-s", "-l", f"-L{first},{last}", f"{sha}^", "--", path)
            for b in blame.stdout.splitlines():
                owner = self.prs_containing(b.split()[0].lstrip("^"))
                if owner == "upstream":
                    owners["upstream"] += 1
                else:
                    for pr in owner:
                        owners[pr] += 1
        return owners

    def names_from_prs(self, sha, files, exclude):
        """{pr: [names]} for names the commit's added lines use that the base lacks and a branch PR adds.

        Blame sees only the lines a commit changes. A fix that edits #10479's
        lines to use #10478's new `library_path` depends on #10478 all the same.
        """
        added = _added_lines(_git(self.repo, "show", "--format=", sha).stdout)
        removed = {
            l[1:].strip() for l in _git(self.repo, "show", "--format=", sha).stdout.splitlines()
            if l.startswith("-") and not l.startswith("---")
        }
        tokens = set()
        for line in added - removed:
            tokens.update(t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", line) if not t.isupper())
        new = [t for t in sorted(tokens) if _git(self.repo, "grep", "-q", "-w", t, self.base, "--", "src/").returncode != 0]
        if not new:
            return {}
        out = {}
        for pr in self.branch_prs:
            diff = self.pr_diff(str(pr))
            if not diff:
                continue
            pr_added = "\n".join(_added_lines(diff))
            used = [t for t in new if re.search(rf"\b{re.escape(t)}\b", pr_added)]
            if used:
                out[pr] = used
        # A name counts for the first PR in build order that adds it.
        seen = set()
        for pr in list(out):
            out[pr] = [t for t in out[pr] if t not in seen]
            seen.update(out[pr])
            if not out[pr] or pr in exclude:  # names from a PR it already changes add nothing
                del out[pr]
        return out

    # -- fork --------------------------------------------------------------- #

    def on_fork(self, sha):
        if self.fork_refs is None:
            return None
        if self._fork_patch_ids is None:
            self._fork_patch_ids = {}
            for name, head in self.fork_refs.items():
                log = subprocess.run(
                    ["git", "-C", self.repo, "log", "--no-merges", "-p", "--format=commit %H", head, "--not", self.base],
                    capture_output=True,
                ).stdout
                if not log.strip():
                    continue
                out = subprocess.run(["git", "-C", self.repo, "patch-id", "--stable"], input=log, capture_output=True).stdout.decode()
                for line in out.splitlines():
                    pid = line.split()[0] if line.split() else None
                    if pid:
                        self._fork_patch_ids.setdefault(pid, name)
        diff = _git(self.repo, "show", "--format=", sha).stdout
        return self._fork_patch_ids.get(_patch_id_of_diff(self.repo, diff))

    # -- all together ------------------------------------------------------- #

    def explain(self, commit):
        sha, subject = commit["sha"], commit["subject"]
        message = _git(self.repo, "log", "-1", "--format=%B", sha).stdout
        files = _git(self.repo, "show", "--format=", "--name-only", sha).stdout.split()
        out = {"sha": sha, "subject": subject}
        squash = self.squash_of(sha, message, files)
        if squash:
            out.update(kind="squash", prs=[squash["pr"]], detail=f"matches #{squash['pr']} ({squash['match']})")
            return out
        owners = self.blamed_prs(sha)
        changed = sorted((p for p in owners if p != "upstream"), key=self.branch_prs.index)
        uses = self.names_from_prs(sha, files, exclude=set(changed))
        prs = sorted(set(changed) | set(uses), key=self.branch_prs.index)
        fork = self.on_fork(sha)
        parts = []
        if changed:
            parts.append("changes lines from " + ", ".join(f"#{p}" for p in changed))
        if uses:
            parts.append("uses " + "; ".join(f"#{p}'s {', '.join(names[:3])}" for p, names in uses.items()))
        detail = ", and ".join(parts)
        if len(prs) >= 2:
            out.update(kind="glue", prs=prs, detail=detail)
        elif len(prs) == 1:
            out.update(kind="fix", prs=prs, detail=detail.replace("changes lines from", "changes only") + "'s lines" if not uses else detail)
        else:
            out.update(kind="own", prs=[], detail="changes only upstream code")
        if fork:
            out["fork_branch"] = fork
        return out


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "glue"


def render(explained):
    """Lines for distill's report."""
    lines = []
    for e in explained:
        lines.append(f"  {e['sha'][:12]}  {e['subject'][:64]}")
        lines.append(f"       {e['kind']}: {e['detail']}" + (f"; on fork branch {e['fork_branch']}" if e.get("fork_branch") else ""))
        if e["kind"] == "squash":
            lines.append(f"       -> select #{e['prs'][0]} instead; the squash then adds nothing")
        elif e["kind"] == "fix":
            lines.append(f"       -> put it on #{e['prs'][0]}'s branch")
        elif e["kind"] == "glue":
            after = ", ".join(map(str, e["prs"]))
            lines.append("       -> a glue entry (rebuild the commit on a parent holding those PRs, push it, fill in sha):")
            lines.append(f'          {{"name": "{slug(e["subject"])}", "after": [{after}], "sha": "…", '
                         f'"from": "<you>/IfcOpenShell:glue/{slug(e["subject"])}"}}')
        else:
            lines.append("       -> your own work: a PR of its own, or private")
    return lines

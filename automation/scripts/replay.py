#!/usr/bin/env python3
"""replay.py - Replay a profile the way stage 0 builds it, locally and without a build.

    python replay.py replay   --repo PATH [--profile NAME] [--override N=SHA ...] [--checks]
    python replay.py culprit  --repo PATH [--profile NAME] [--override N=SHA ...] PR [PR ...]
    python replay.py check-pr --repo PATH [--profile NAME] PR --head REF

replay    merges every PR in the profile's order onto the base, each at its head
          and falling back to its pin, as stage 0 does, and lists what drops.
          --checks also runs the build checks on the result: calls to functions
          the base removed, and bim modules reaching bonsai.bim.* while loading.
culprit   for PRs that drop: whether each merges onto the base alone, and if so,
          the landed PR after which it first stops merging.
check-pr  before pushing a change to a PR, replays the profile with that PR at
          REF instead of its current head, and reports what changes: whether it
          still lands, and any other PR that lands or drops because of it.

--resolve-from BRANCH (replay) resolves a dropped PR's conflicts from a
          curator's build branch, by the lines around each hunk, and lists the
          functions the resolved PRs change that still differ from the branch
          (--divergence: for every PR). --write-pins PREFIX saves each resolved
          PR as branch PREFIX<n>: its head with only the PRs it collides with
          merged in, ready to push and use as a pin with "from".

Nothing in the repository changes, except the branches --write-pins asks for:
merges are done with `git merge-tree` and `git commit-tree`, which only add
loose objects, resolved files go through a temporary index, and the checks read
files with `git archive` into a temporary folder. PR heads are looked up as refs/pull/<n>,
refs/pull/<n>/head, refs/distill/pull/<n>[/head] (left by distill.py) or
refs/remotes/pr/<n>. --fetch first fetches the base branch and every PR head
from GitHub into refs/pull/*; that adds thousands of refs, so prefer a scratch
clone (`git clone --bare --shared <your clone> scratch.git`) to your own.

Generated with the assistance of an AI coding tool.
"""

import argparse
import io
import os
import sys
import tarfile
import tempfile
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bonsaipr_profile
from branch_resolutions import Resolver, divergence
from build_checks import find_import_time_bim_access, find_removed_api_calls

PR_REFS = ("refs/pull/{n}", "refs/pull/{n}/head", "refs/distill/pull/{n}", "refs/distill/pull/{n}/head", "refs/remotes/pr/{n}")


class Repo:
    def __init__(self, path):
        self.path = path

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", self.path, *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
        )

    def resolve(self, ref):
        if not ref:
            return ""
        return self.git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}").stdout.strip()

    def pr_head(self, n):
        for template in PR_REFS:
            if sha := self.resolve(template.format(n=n)):
                return sha
        return ""

    def merge(self, head, sha):
        """(new head, []) if sha merges onto head, else (None, [conflicting files])."""
        r = self.git("merge-tree", "--write-tree", "--name-only", "--no-messages", head, sha)
        if r.returncode:
            return None, [f for f in r.stdout.splitlines()[1:] if f]
        tree = r.stdout.split()[0]
        return self.git("commit-tree", tree, "-p", head, "-p", sha, "-m", "replay").stdout.strip(), []


class Plan:
    """The profile's PRs in build order, with their heads and pins."""

    def __init__(self, repo, profile, base, overrides, no_pin=(), resolver=None):
        self.repo = repo
        self.profile = profile
        data = profile.data
        order = list(data.get("order_seq") or [])
        self.order = order + sorted(n for n in profile.select_prs if n not in order)
        self.base = repo.resolve(base)
        if not self.base:
            raise SystemExit(f"base {base!r} does not resolve in {repo.path}")
        self.overrides = overrides
        # PRs not allowed to fall back to their pin: check-pr tests a proposed head as it is.
        self.no_pin = set(no_pin)
        # Resolves conflicts from the curator's build branch when a PR drops (--resolve-from).
        self.resolver = resolver
        self.glue_results = {}

    def candidates(self, n):
        """[(sha, how)]: the PR's head (or an override), then its pin."""
        head = self.repo.resolve(self.overrides[n]) if n in self.overrides else self.repo.pr_head(n)
        out = [(head, "override" if n in self.overrides else "head")] if head else []
        pin = None if n in self.no_pin else self.profile.pins.get(n)
        if pin and not self.repo.resolve(pin) and (source := self.profile.pin_sources.get(n)):
            parsed = bonsaipr_profile.parse_pin_source(source)
            if parsed:
                self.repo.git("fetch", "-q", parsed[0], parsed[1])
        if pin and self.repo.resolve(pin) and pin != head:
            out.append((self.repo.resolve(pin), "pin"))
        return out

    def apply_glue(self, head, entry, landed):
        """(new head, (status, detail)) for one glue entry, cherry-picked as stage 0 does."""
        blocked = [n for n in entry["after"] if n in self.order and n not in landed]
        if blocked:
            return head, ("skipped", f"#{', #'.join(map(str, blocked))} did not land")
        sha = self.repo.resolve(entry["sha"])
        if not sha and (parsed := bonsaipr_profile.parse_pin_source(entry["from"])):
            self.repo.git("fetch", "-q", parsed[0], parsed[1])
            sha = self.repo.resolve(entry["sha"])
        if not sha:
            return head, ("skipped", f"{entry['sha'][:7]} is not on {entry['from']}")
        # A cherry-pick is a three-way merge whose base is the commit's parent.
        r = self.repo.git("merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={sha}^", head, sha)
        if r.returncode:
            return head, ("conflict", ", ".join(os.path.basename(p) for p in r.stdout.splitlines()[1:] if p))
        tree = r.stdout.split()[0]
        if tree == self.repo.git("rev-parse", f"{head}^{{tree}}").stdout.strip():
            return head, ("already present", "its change is already in the build")
        new = self.repo.git("commit-tree", tree, "-p", head, "-m", f"glue {entry['name']}").stdout.strip()
        return new, ("applied", "")

    def run(self):
        """Replay every PR. Returns (tip, results, steps): results is {pr: (status, detail)},
        steps the (pr, head after it) of every landed PR, for culprit searches."""
        head = self.base
        results, steps = {}, []
        index = {n: i for i, n in enumerate(self.order)}
        glue_due = sorted(
            ((max((index[n] for n in g["after"] if n in index), default=-1), g) for g in self.profile.glue),
            key=lambda item: item[0],
        )
        self.glue_results = {}

        def apply_due(before_index, head):
            while glue_due and glue_due[0][0] < before_index:
                _, entry = glue_due.pop(0)
                landed = {m for m, (st, _) in results.items() if st in ("landed", "resolved")}
                head, self.glue_results[entry["name"]] = self.apply_glue(head, entry, landed)
            return head

        for i, n in enumerate(self.order):
            head = apply_due(i, head)
            cands = self.candidates(n)
            if not cands:
                results[n] = ("missing", "no head or pin in this repo")
                continue
            files = []
            for sha, how in cands:
                new, files = self.merge_step(head, sha)
                if new:
                    head = new
                    results[n] = ("landed", how)
                    steps.append((n, head, sha))
                    break
            else:
                new = None
                if self.resolver:
                    new, report = self.resolver.merge(head, cands[0][0], f"replay #{n}, resolved from {self.resolver.branch_name}")
                if new:
                    head = new
                    results[n] = ("resolved", "; ".join(f"{os.path.basename(p)} {r}" for p, r in report.items()))
                    steps.append((n, head, cands[0][0]))
                else:
                    results[n] = ("dropped", ", ".join(os.path.basename(f) for f in files))
        head = apply_due(len(self.order), head)
        return head, results, steps

    def merge_step(self, head, sha):
        return self.repo.merge(head, sha)


def summarize(results):
    landed = [n for n, (s, _) in results.items() if s in ("landed", "resolved")]
    via_pin = [n for n in landed if results[n][1] == "pin"]
    resolved = [n for n in landed if results[n][0] == "resolved"]
    extra = f"; {len(resolved)} resolved from the branch: {resolved}" if resolved else ""
    print(f"landed {len(landed)} of {len(results)} ({len(via_pin)} via pin: {via_pin}{extra})")
    for n, (status, detail) in results.items():
        if status != "landed":
            print(f"  {status} #{n}: {detail}")


def write_pins(repo, plan, steps, results, prefix, max_rounds=6):
    """For each PR resolved from the branch, a pin: its head with the PRs it collides with merged in.

    Only the PRs it actually collides with, one at a time and resolved from the
    branch, so the pin carries that PR plus the least of the stack it needs. Saved
    as local branch <prefix><n>. Returns {pr: (branch, sha)}.
    """
    out = {}
    order = [n for n, _, _ in steps]
    heads = {n: h for n, h, _ in steps}
    for n, (status, _) in results.items():
        if status != "resolved":
            continue
        pin = plan.candidates(n)[0][0]
        merged_in = []
        for _ in range(max_rounds):
            culprit = None
            for m in order[: order.index(n)]:
                if not repo.merge(heads[m], pin)[0]:
                    culprit = m
                    break
            if culprit is None:
                break
            # A culprit that was itself resolved brings its pin, which already holds
            # its resolutions; its raw head would bring them back as conflicts.
            culprit_sha = out[culprit][1] if culprit in out else next(sha for m, _, sha in steps if m == culprit)
            new, report = plan.resolver.merge(
                pin, culprit_sha,
                f"Merge #{culprit} into #{n} for the curated build\n\nConflicts resolved as on {plan.resolver.branch_name}.",
            )
            if not new or repo.git("rev-parse", f"{new}^{{tree}}").stdout == repo.git("rev-parse", f"{pin}^{{tree}}").stdout:
                print(f"  #{n}: could not resolve against #{culprit}: {report or 'no progress'}")
                pin = None
                break
            pin = new
            merged_in.append(culprit)
        if pin:
            name = f"{prefix}{n}"
            repo.git("branch", "-f", name, pin)
            out[n] = (name, pin)
            print(f"  #{n}: {name} = {pin[:10]} (its head with #{', #'.join(map(str, merged_in))} merged in)")
    return out


def run_checks(repo, plan, tip, steps):
    merged = [(n, sha) for n, _, sha in steps]
    calls = find_removed_api_calls(repo.path, tip, plan.base, merged)
    print(f"calls to removed functions: {len(calls)}")
    for c in calls:
        print(f"  {c['file']}:{c['line']} {c['call']} (#{c['pr']})" if c["pr"] else f"  {c['file']}:{c['line']} {c['call']}")
    archive = subprocess.run(
        ["git", "-C", repo.path, "archive", "--format=tar", tip, "src/bonsai/bonsai/bim"], capture_output=True
    )
    with tempfile.TemporaryDirectory() as tmp:
        tar = tarfile.open(fileobj=io.BytesIO(archive.stdout))
        try:
            tar.extractall(tmp, filter="data")
        except TypeError:  # Python before 3.12 has no extraction filters
            tar.extractall(tmp)
        found = find_import_time_bim_access(os.path.join(tmp, "src", "bonsai", "bonsai", "bim"))
    print(f"import-time bonsai.bim access: {len(found)}")
    for path, line, expr in found:
        print(f"  bim/{path}:{line} {expr}")
    return not calls and not found


def culprits(repo, plan, steps, targets):
    for t in targets:
        sha = plan.candidates(t)[0][0] if plan.candidates(t) else ""
        if not sha:
            print(f"#{t}: no head in this repo")
            continue
        alone, files = repo.merge(plan.base, sha)
        if not alone:
            print(f"#{t}: conflicts with the base itself [{', '.join(os.path.basename(f) for f in files)}]")
            continue
        for n, head, _ in steps:
            if n == t:
                print(f"#{t}: merges at every step before its own")
                break
            ok, files = repo.merge(head, sha)
            if not ok:
                print(f"#{t}: first fails after #{n} [{', '.join(os.path.basename(f) for f in files)}]")
                break
        else:
            print(f"#{t}: merges onto every landed step")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["replay", "culprit", "check-pr"])
    ap.add_argument("prs", nargs="*", type=int, help="culprit: the PRs to look at; check-pr: the one PR")
    ap.add_argument("--repo", required=True, help="an IfcOpenShell clone holding the PR heads")
    ap.add_argument("--profile", default=None, help="profile name (default: BONSAIPR_PROFILE)")
    ap.add_argument("--profiles", default=None, help="profiles directory (default: ../../profiles)")
    ap.add_argument("--base", default=None, help="base ref (default: the profile's base.commit, else origin/<branch>)")
    ap.add_argument("--override", action="append", default=[], metavar="N=REF", help="build PR N at REF instead of its head")
    ap.add_argument("--head", default=None, help="check-pr: the PR's proposed new head")
    ap.add_argument("--checks", action="store_true", help="replay: also run the build checks on the result")
    ap.add_argument("--fetch", action="store_true", help="fetch the base branch and all PR heads from GitHub first")
    ap.add_argument("--resolve-from", default=None, metavar="REF",
                    help="replay: resolve a dropped PR's conflicts from this build branch, by context")
    ap.add_argument("--divergence", action="store_true",
                    help="with --resolve-from: compare every PR's functions with the branch, not only resolved PRs'")
    ap.add_argument("--write-pins", default=None, metavar="PREFIX",
                    help="with --resolve-from: save a pin branch PREFIX<n> for each resolved PR")
    ap.add_argument("--no-pin", default="", metavar="N,N", help="never fall back to these PRs' pins")
    args = ap.parse_args(argv)

    repo = Repo(os.path.abspath(args.repo))
    profile = bonsaipr_profile.load_profile(args.profile, profiles_dir=args.profiles, verbose=False)
    if args.fetch:
        url = f"https://github.com/{profile.base_repo}.git"
        repo.git("fetch", "-q", url, f"+{profile.base_branch}:refs/remotes/origin/{profile.base_branch}", "+refs/pull/*/head:refs/pull/*")
    base = args.base or profile.base_commit or next(
        (r for r in (f"origin/{profile.base_branch}", profile.base_branch) if repo.resolve(r)), f"origin/{profile.base_branch}"
    )
    overrides = {}
    for item in args.override:
        n, _, ref = item.partition("=")
        overrides[int(n.lstrip("#"))] = ref

    if args.command == "check-pr":
        if len(args.prs) != 1 or not args.head:
            ap.error("check-pr needs one PR and --head")
        n = args.prs[0]
        if n not in Plan(repo, profile, base, {}).order:
            ap.error(f"#{n} is not in the profile")
        _, before, _ = Plan(repo, profile, base, overrides).run()
        _, after, _ = Plan(repo, profile, base, {**overrides, n: args.head}, no_pin={n}).run()
        print(f"#{n} at {args.head}: {after[n][0]} ({after[n][1]}); before: {before[n][0]} ({before[n][1]})")
        changed = [m for m in after if m != n and after[m][0] != before[m][0]]
        for m in changed:
            print(f"  #{m}: {before[m][0]} -> {after[m][0]} ({after[m][1]})")
        if not changed:
            print("  no other PR changes")
        return 0 if after[n][0] == "landed" and not any(after[m][0] != "landed" for m in changed) else 1

    resolver = Resolver(repo, args.resolve_from) if args.resolve_from else None
    no_pin = {int(x) for x in args.no_pin.split(",") if x.strip()}
    plan = Plan(repo, profile, base, overrides, no_pin=no_pin, resolver=resolver)
    tip, results, steps = plan.run()
    if args.command == "replay":
        summarize(results)
        for name, (status, detail) in plan.glue_results.items():
            print(f"  glue {name}: {status}" + (f" ({detail})" if detail else ""))
        print(f"tip {tip}")
        if resolver:
            prs = [(n, sha) for n, _, sha in steps if args.divergence or results[n][0] == "resolved"]
            found = divergence(resolver, plan.base, tip, prs)
            print(f"differs from {args.resolve_from}, in functions the PRs change: {sum(map(len, found.values()))}")
            for n, names in found.items():
                print(f"  #{n}: {', '.join(names)}")
            if args.write_pins:
                write_pins(repo, plan, steps, results, args.write_pins)
        ok = run_checks(repo, plan, tip, steps) if args.checks else True
        return 0 if ok else 1
    culprits(repo, plan, steps, args.prs or [n for n, (s, _) in results.items() if s == "dropped"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
bonsaipr_profile.py - Curation as a committed, shareable file.

Why this exists
---------------
RFC-001 s3.3: BonsaiPR already has a curation mechanism - USERNAMES, EXCLUDED
and SKIP_CPP_PRS in an untracked `.env`. What it does not have is a curation
that can be *named, versioned, shared, forked, diffed or cited*. Three
comma-separated strings on one machine cannot be any of those things.

A profile is that same curation as a file. Nothing about the merge logic
changes; this module only decides *which PRs go in* and hands the answer back
in exactly the shape `00_clone_merge_and_create_branch.py` already uses.

Backwards compatibility is absolute: with no profile configured, `load_profile()`
reads the same env vars as before and behaves identically. Nobody is forced to
migrate, and the canonical instance keeps running untouched.

Selection model (RFC-001 s4)
----------------------------
    select.mode = "everything"   all non-draft PRs, minus `exclude`  (today)
                | "allowlist"    only select.prs / select.authors

    exclude.prs      {"7098": {"why": ..., "reason": ..., "since": ...}}
    exclude.authors  [logins]
    exclude.drafts   bool
    exclude.cpp      bool        (maps to the existing SKIP_CPP_PRS behaviour)

    prefer  [[winner, loser], ...]   pairwise choice, NOT a rejection
    pin     {"7123": "8f09b96"}      freeze at a tested head

Exclusions carry reasons, and that is the point (RFC-001 s8.3): what a curator
*refuses* is more architecturally informative than what they accept. The format
therefore accepts three shapes, in increasing order of usefulness, and never
requires the richest one - a mandatory reason field would just fill up with
"n/a":

    [7098]                                    excluded, no reason
    {"7098": "bypasses the tool/ layer"}       excluded, free-text reason
    {"7098": {"why": "architecture", ...}}     excluded, categorized + dated

CLI
---
    python bonsaipr_profile.py show [NAME]     resolve and print a profile
    python bonsaipr_profile.py check [NAME]    validate, exit 1 on problems
"""

import os
import re
import sys
import json
import hashlib
import argparse

SCHEMA_VERSION = 1

PROFILES_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "profiles"
)

MODE_EVERYTHING = "everything"
MODE_ALLOWLIST = "allowlist"
MODES = (MODE_EVERYTHING, MODE_ALLOWLIST)

# RFC-001 s4.2. Only `architecture` feeds the design signal; the rest are useful
# but are different kinds of statement, and blending them would be the easy
# mistake. Unknown values are kept (never silently dropped) but warned about, so
# the vocabulary can grow without this file becoming a gatekeeper.
WHY_CATEGORIES = ("architecture", "regression", "scope", "duplicate",
                  "performance", "unstable")
WHY_ARCHITECTURAL = "architecture"

ENV_PROFILE = "BONSAIPR_PROFILE"


class ProfileError(Exception):
    """Profile is malformed badly enough that guessing would be worse."""


# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #

def _as_int_set(values):
    out = set()
    for v in values or []:
        try:
            out.add(int(str(v).strip().lstrip("#")))
        except (TypeError, ValueError):
            continue
    return out


def normalize_exclusions(raw):
    """Accept all three exclusion shapes; return {int: {why, reason, since}}.

    Missing fields stay missing rather than being filled with placeholders - a
    consumer must be able to tell "no reason given" from "reason: none", which
    is the same zero-vs-unknown distinction federate.py's `unavailable` block
    protects.
    """
    out = {}
    if not raw:
        return out

    if isinstance(raw, (list, tuple, set)):
        for n in _as_int_set(raw):
            out[n] = {}
        return out

    if not isinstance(raw, dict):
        raise ProfileError(f"exclude.prs must be a list or object, got {type(raw).__name__}")

    for key, val in raw.items():
        try:
            num = int(str(key).strip().lstrip("#"))
        except (TypeError, ValueError):
            continue
        if val is None or val == "":
            out[num] = {}
        elif isinstance(val, str):
            out[num] = {"reason": val.strip()}
        elif isinstance(val, dict):
            rec = {}
            for f in ("why", "reason", "since"):
                if val.get(f):
                    rec[f] = str(val[f]).strip()
            out[num] = rec
        else:
            raise ProfileError(
                f"exclude.prs[{key}] must be a string or object, got {type(val).__name__}"
            )
    return out


def _normalize_prefer(raw):
    """[[winner, loser], ...] - a choice between two PRs, not a rejection."""
    pairs = []
    for item in raw or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ProfileError(f"prefer entries must be [winner, loser] pairs, got {item!r}")
        try:
            pairs.append([int(item[0]), int(item[1])])
        except (TypeError, ValueError):
            raise ProfileError(f"prefer entries must be PR numbers, got {item!r}")
    return pairs


def _normalize_pins(raw):
    """PR -> pinned sha. An entry is a sha, or {"sha": ..., "from": ...}."""
    pins = {}
    for key, value in (raw or {}).items():
        sha = value.get("sha") if isinstance(value, dict) else value
        if not sha:
            continue
        try:
            pins[int(str(key).lstrip("#"))] = str(sha).strip()
        except (TypeError, ValueError):
            continue
    return pins


# "owner/repo#N" (a pull request there) or "owner/repo:ref" (a branch or tag).
_PIN_SOURCE = re.compile(r"^([\w.-]+/[\w.-]+)(?:#(\d+)|:(\S+))$")


def _normalize_pin_sources(raw):
    """PR -> where its pinned commit lives, for pins that are not in the PR's own repo.

    A pin is normally a commit of the PR itself, fetched from the PR's fork. A
    curator who cannot push to that fork - an organisation fork never accepts
    maintainer edits - can still carry a fix: push it elsewhere, often as a PR
    on the PR, and name it with "from". GitHub will not serve a commit by sha
    through another repo of the fork network, so the source has to be fetched
    by name.
    """
    sources = {}
    for key, value in (raw or {}).items():
        if not isinstance(value, dict) or not value.get("from"):
            continue
        try:
            sources[int(str(key).lstrip("#"))] = str(value["from"]).strip()
        except (TypeError, ValueError):
            continue
    return sources


def _normalize_glue(raw):
    """The profile's glue: curator's commits applied after the PRs they join.

    A glue entry is a commit that belongs to no single PR - a fix that only
    makes sense with two PRs together, such as mirror sync between #7003's
    mirroring and #10348's extrusion handle. It is applied as a cherry-pick (its
    own change, not its history) right after the last of its `after` PRs in build
    order, fetched from `from` like a pin from elsewhere.
    """
    out = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        after = []
        for n in entry.get("after") or []:
            try:
                after.append(int(str(n).lstrip("#")))
            except (TypeError, ValueError):
                continue
        out.append({
            "name": str(entry.get("name") or "").strip(),
            "after": after,
            "sha": str(entry.get("sha") or "").strip(),
            "from": str(entry.get("from") or "").strip(),
            "note": str(entry.get("note") or "").strip(),
        })
    return out


def parse_pin_source(source):
    """(clone url, ref to fetch, web url) for a pin's "from", or None if malformed."""
    m = _PIN_SOURCE.match(source or "")
    if not m:
        return None
    repo, pr_number, ref = m.groups()
    if pr_number:
        return (
            f"https://github.com/{repo}.git",
            f"refs/pull/{pr_number}/head",
            f"https://github.com/{repo}/pull/{pr_number}",
        )
    return (f"https://github.com/{repo}.git", ref, f"https://github.com/{repo}/tree/{ref}")


# --------------------------------------------------------------------------- #
# Profile
# --------------------------------------------------------------------------- #

class Profile:
    """A resolved curation, plus the compat surface the merge script expects."""

    def __init__(self, data, source="(env)", warnings=None, path=None):
        self.data = data or {}
        self.source = source
        self.path = path
        self.warnings = list(warnings or [])

        select = self.data.get("select") or {}
        exclude = self.data.get("exclude") or {}

        self.name = self.data.get("name") or "(implicit)"
        self.description = self.data.get("description") or ""
        self.maintainer = self.data.get("maintainer") or ""
        self.inherits = self.data.get("inherits")

        # base.commit PINS the build to a commit instead of following the branch
        # tip. Upstream drift is the dominant cause of merge failures - a PR that
        # merged cleanly when it was written conflicts months later because the
        # base moved under it, not because anything is wrong with the PR. Pinning
        # keeps a curation buildable without asking every contributor to rebase,
        # at the cost of not receiving upstream fixes until the pin is advanced.
        base = self.data.get("base") or {}
        self.base_repo = base.get("repo") or "IfcOpenShell/IfcOpenShell"
        self.base_branch = base.get("branch") or "v0.8.0"
        # Whether the profile itself names its branch, as opposed to falling
        # back to the default. Only a stated branch can disagree with
        # SOURCE_BASE_BRANCH; see resolve_base_branch().
        self.base_branch_stated = bool(base.get("branch"))
        self.base_commit = (base.get("commit") or "").strip() or None

        self.mode = (select.get("mode") or MODE_EVERYTHING).strip().lower()
        self.select_prs = _as_int_set(select.get("prs"))
        self.select_authors = [a for a in (select.get("authors") or []) if a]

        self.exclusions = normalize_exclusions(exclude.get("prs"))
        self.exclude_authors = [a for a in (exclude.get("authors") or []) if a]
        # A draft is skipped by default only where the profile takes PRs wholesale.
        # An allowlist names each PR, and a distilled one names the PRs found on a
        # curator's branch, drafts included: listing it is choosing it.
        self.exclude_drafts = bool(exclude.get("drafts", self.mode != MODE_ALLOWLIST))
        self.exclude_cpp = bool(exclude.get("cpp", False))

        self.prefer = _normalize_prefer(self.data.get("prefer"))
        self.pins = _normalize_pins(self.data.get("pin"))
        self.pin_sources = _normalize_pin_sources(self.data.get("pin"))
        self.glue = _normalize_glue(self.data.get("glue"))
        self.orders = self.data.get("orders") or []

    # -- compat surface: exactly what 00_clone_merge already consumes -------- #

    @property
    def users(self):
        """Author allowlist in the merge script's historical shape.

        That script uses `[""]` to mean "all authors", so preserve the idiom
        rather than making 950 lines downstream learn a new one.
        """
        return list(self.select_authors) if self.select_authors else [""]

    @property
    def excluded_prs(self):
        """Just the numbers - the merge script does not care about reasons."""
        return set(self.exclusions)

    @property
    def skip_cpp(self):
        return self.exclude_cpp

    # -- selection ---------------------------------------------------------- #

    def selects(self, pr_number, author=None):
        """Would this profile include the PR? (before conflict/draft handling)"""
        pr_number = int(pr_number)
        if pr_number in self.exclusions:
            return False
        if author and author in self.exclude_authors:
            return False
        if self.mode == MODE_ALLOWLIST:
            if pr_number in self.select_prs:
                return True
            return bool(author and author in self.select_authors)
        # everything: in unless explicitly out
        if self.select_authors and author and author not in self.select_authors:
            return False
        return True

    def digest(self):
        """sha256 of the profile file, or None for the implicit env profile.

        Lets a consumer check that a manifest claiming profile X was built from
        the X that is published, rather than taking the name on trust.
        """
        if not self.path or not os.path.exists(self.path):
            return None
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return "sha256:" + h.hexdigest()

    def manifest_block(self, repo_url=None):
        """The `profile` block for a published manifest (RFC-001 s6)."""
        return {
            "name": self.name,
            "mode": self.mode,
            "selected": len(self.select_prs) if self.mode == MODE_ALLOWLIST else None,
            "digest": self.digest(),
            "base_branch": self.base_branch,
            "base_commit": self.base_commit,
            "pinned_prs": len(self.pins),
            "url": (
                f"{repo_url.rstrip('/')}/blob/main/profiles/{self.name}.json"
                if repo_url and self.path
                else None
            ),
        }

    def architectural_objections(self):
        """Exclusions that state a design principle (RFC-001 s8.3)."""
        return {
            n: rec
            for n, rec in self.exclusions.items()
            if rec.get("why") == WHY_ARCHITECTURAL
        }

    def summary(self):
        bits = [f"profile={self.name}", f"mode={self.mode}"]
        if self.inherits:
            bits.append(f"inherits={self.inherits}")
        if self.mode == MODE_ALLOWLIST:
            bits.append(f"select={len(self.select_prs)}")
        if self.select_authors:
            bits.append(f"authors={len(self.select_authors)}")
        if self.exclusions:
            reasoned = sum(1 for r in self.exclusions.values() if r.get("reason"))
            bits.append(f"exclude={len(self.exclusions)} ({reasoned} with reasons)")
        if self.pins:
            bits.append(f"pinned={len(self.pins)}")
        if self.pin_sources:
            bits.append(f"pinned-elsewhere={len(self.pin_sources)}")
        if self.glue:
            bits.append(f"glue={len(self.glue)}")
        if self.prefer:
            bits.append(f"prefer={len(self.prefer)}")
        if self.exclude_cpp:
            bits.append("skip-cpp")
        bits.append(
            f"base={self.base_branch}@{self.base_commit[:10]}"
            if self.base_commit
            else f"base={self.base_branch}@tip"
        )
        return "  ".join(bits)


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def _profile_path(name, profiles_dir=None):
    base = profiles_dir or PROFILES_DIR
    if name.endswith(".json"):
        return os.path.join(base, name)
    return os.path.join(base, f"{name}.json")


def _read(name, profiles_dir=None):
    path = _profile_path(name, profiles_dir)
    if not os.path.exists(path):
        raise ProfileError(f"No such profile: {path}")
    with open(path, "r", encoding="utf-8") as f:
        try:
            return json.load(f), path
        except ValueError as e:
            raise ProfileError(f"{path}: invalid JSON - {e}")


def _merge_parent(parent, child):
    """Shallow merge, child wins (RFC-001 s4).

    The parent's `select` is the starting set; the child's `select` and
    `exclude` are applied on top. This is what makes "whatever the canonical
    build ships, minus these three" expressible without restating 485 numbers
    that churn on every upstream change.
    """
    out = json.loads(json.dumps(parent))  # deep copy, parent is cached
    for key, val in (child or {}).items():
        if key in ("select", "exclude") and isinstance(val, dict):
            merged = dict(out.get(key) or {})
            for k, v in val.items():
                if k == "prs" and key == "exclude":
                    # Union exclusions rather than replacing: a child saying "also
                    # not this one" must not silently drop the parent's refusals.
                    base = normalize_exclusions(merged.get("prs"))
                    base.update(normalize_exclusions(v))
                    merged["prs"] = {str(n): r for n, r in sorted(base.items())}
                else:
                    merged[k] = v
            out[key] = merged
        else:
            out[key] = val
    out.pop("inherits", None)
    return out


def resolve(name, profiles_dir=None, _seen=None):
    """Load a profile and fold in its `inherits` chain. Returns (data, warnings)."""
    _seen = _seen or []
    if name in _seen:
        raise ProfileError(f"Circular inherits: {' -> '.join(_seen + [name])}")

    data, path = _read(name, profiles_dir)
    warnings = []

    schema = data.get("schema")
    if schema is not None and schema != SCHEMA_VERSION:
        warnings.append(
            f"{path}: schema {schema} (this loader speaks {SCHEMA_VERSION}); "
            f"unknown fields are ignored"
        )

    parent_ref = stated_parent = data.get("inherits")
    if parent_ref:
        # "owner/profile" is a federated reference (RFC-001 phase 2). Until peers
        # are fetchable, only the local part can be resolved - say so rather than
        # silently producing a different curation than the file asks for.
        if "/" in parent_ref:
            owner, _, local = parent_ref.partition("/")
            warnings.append(
                f"{path}: inherits '{parent_ref}' is a remote reference; phase 1 "
                f"resolves the local profile '{local}' only (peer fetch is phase 2)"
            )
            parent_ref = local
        parent_data, parent_warnings = resolve(
            parent_ref, profiles_dir, _seen + [name]
        )
        warnings = parent_warnings + warnings
        data = _merge_parent(parent_data, data)
        # Keep the lineage on the resolved profile: validate() reads it (an
        # exclude block means something only on top of a parent), and so does
        # Profile.summary(). _merge_parent drops it so a parent's own parent
        # does not leak through.
        data["inherits"] = stated_parent

    return data, warnings


def validate(data, source="(profile)"):
    """Non-fatal problems worth telling a curator about."""
    warnings = []
    select = data.get("select") or {}
    exclude = data.get("exclude") or {}
    mode = (select.get("mode") or MODE_EVERYTHING).strip().lower()

    if mode not in MODES:
        raise ProfileError(f"{source}: select.mode must be one of {MODES}, got {mode!r}")

    exclusions = normalize_exclusions(exclude.get("prs"))

    # RFC-001 s4.2: an exclusion only means anything relative to a baseline that
    # would have included it. On a bare allowlist the un-listed PRs are absent,
    # not rejected, so an exclude block there is nearly always a mistake - and,
    # worse, would publish rejections nobody made.
    if exclusions and mode == MODE_ALLOWLIST and not data.get("inherits"):
        warnings.append(
            f"{source}: exclude.prs is set on an allowlist profile with no "
            f"'inherits'. Un-selected PRs are already absent, so these "
            f"{len(exclusions)} exclusions assert rejections that were never "
            f"actually made. See RFC-001 s4.2."
        )

    for num, rec in sorted(exclusions.items()):
        why = rec.get("why")
        if why and why not in WHY_CATEGORIES:
            warnings.append(
                f"{source}: exclude.prs[{num}].why = {why!r} is not a known "
                f"category {WHY_CATEGORIES}; it will be carried but will not "
                f"feed the architectural signal"
            )
        if rec.get("since") and not re.fullmatch(r"[0-9a-fA-F]{7,40}", rec["since"]):
            warnings.append(
                f"{source}: exclude.prs[{num}].since = {rec['since']!r} does not "
                f"look like a commit sha; staleness cannot be checked"
            )
        if why and not rec.get("since"):
            warnings.append(
                f"{source}: exclude.prs[{num}] has a reason but no 'since' sha, so "
                f"the objection can never go stale. See RFC-001 s4.2."
            )

    for key, value in sorted((data.get("pin") or {}).items()):
        if not isinstance(value, dict):
            continue
        if not value.get("sha"):
            warnings.append(f"{source}: pin[{key}] has no 'sha', so it is ignored")
        if value.get("from") and not parse_pin_source(value["from"]):
            warnings.append(
                f"{source}: pin[{key}].from = {value['from']!r} is neither "
                f"'owner/repo#N' nor 'owner/repo:ref'; the pin cannot be fetched"
            )

    selected = _as_int_set(select.get("prs"))
    names = set()
    for i, entry in enumerate(_normalize_glue(data.get("glue"))):
        label = entry["name"] or f"glue[{i}]"
        if not entry["name"]:
            warnings.append(f"{source}: glue[{i}] has no name")
        elif entry["name"] in names:
            warnings.append(f"{source}: glue name {entry['name']!r} is used twice")
        names.add(entry["name"])
        if not re.fullmatch(r"[0-9a-fA-F]{40}", entry["sha"]):
            warnings.append(f"{source}: glue {label!r} needs a full 40-character 'sha'")
        if not parse_pin_source(entry["from"]):
            warnings.append(f"{source}: glue {label!r} 'from' must be 'owner/repo:ref' or 'owner/repo#N'")
        if not entry["after"]:
            warnings.append(f"{source}: glue {label!r} names no 'after' PRs, so it applies before every PR")
        missing = [n for n in entry["after"] if mode == MODE_ALLOWLIST and n not in selected]
        if missing:
            warnings.append(
                f"{source}: glue {label!r} comes after PRs the profile does not select "
                f"({', '.join(f'#{n}' for n in missing)}); they count as part of the base"
            )

    if mode == MODE_ALLOWLIST and not (select.get("prs") or select.get("authors")):
        warnings.append(f"{source}: allowlist profile selects nothing")

    return warnings


def from_env(env=None):
    """The legacy curation, expressed as a profile.

    RFC-001 s4.1's compat table. Unset env vars produce exactly today's
    behaviour: everything, minus drafts.
    """
    env = env if env is not None else os.environ

    authors = [u.strip() for u in (env.get("USERNAMES") or "").split(",") if u.strip()]
    excluded = [x.strip() for x in (env.get("EXCLUDED") or "").split(",") if x.strip().isdigit()]
    skip_cpp = (env.get("SKIP_CPP_PRS") or "").strip().lower() in ("1", "true", "yes")

    return {
        "schema": SCHEMA_VERSION,
        "name": "(env)",
        "description": "Implicit profile synthesized from .env (RFC-001 s4.1)",
        "select": {"mode": MODE_EVERYTHING, "prs": [], "authors": authors},
        "exclude": {
            "prs": excluded,
            "authors": [],
            "drafts": True,
            "cpp": skip_cpp,
        },
    }


def load_profile(name=None, profiles_dir=None, env=None, verbose=True):
    """Resolve the active curation: named profile, or the legacy env vars.

    Never raises for a *missing* profile configuration - only for one that is
    present and malformed, where guessing would be worse than stopping.
    """
    env = env if env is not None else os.environ
    name = name or (env.get(ENV_PROFILE) or "").strip()

    if not name:
        data = from_env(env)
        profile = Profile(data, source="(env)")
    else:
        data, warnings = resolve(name, profiles_dir)
        warnings = warnings + validate(data, source=f"profiles/{name}.json")
        profile = Profile(
            data, source=f"profiles/{name}.json", warnings=warnings,
            path=_profile_path(name, profiles_dir),
        )

    if verbose:
        print(f"📋 Curation: {profile.summary()}  [{profile.source}]")
        for w in profile.warnings:
            print(f"⚠️  {w}")

    return profile


def resolve_base_branch(profile, env=None):
    """The upstream branch a build stands on. Every stage must agree on it.

    A profile that names `base.branch` decides. SOURCE_BASE_BRANCH is honoured
    when the profile does not name one (the legacy env setup), and must match
    when it does: the stages used to read only the env var, so a v0.9.0
    profile run with SOURCE_BASE_BRANCH=v0.8.0 merged onto v0.8.0's tip,
    labelled the build 0.8, and finished green. Disagreement is an error, not
    a preference.
    """
    env = env if env is not None else os.environ
    stated = (env.get("SOURCE_BASE_BRANCH") or "").strip() or None
    if profile.base_branch_stated:
        if stated and stated != profile.base_branch:
            raise ProfileError(
                f"SOURCE_BASE_BRANCH={stated}, but profile '{profile.name}' builds on "
                f"{profile.base_branch}. Unset SOURCE_BASE_BRANCH (the profile decides) "
                f"or make the two agree."
            )
        return profile.base_branch
    return stated or profile.base_branch


# --------------------------------------------------------------------------- #
# Selected PRs that are no longer open
# --------------------------------------------------------------------------- #

def _github_get(url, token=None):
    import urllib.request
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def closed_pr_details(repo, numbers, token=None):
    """{n: {"state": "merged"|"closed"|"unknown", "closed_at", "title", "author"}}.

    For PRs a curation selects but GitHub no longer lists as open. The two
    cases mean opposite things for a build: merged upstream, the change is in
    the base and nothing is lost; closed unmerged, the feature has left the
    build. A lookup that fails is "unknown", never assumed either way.
    """
    out = {}
    for n in sorted(numbers):
        try:
            d = _github_get(f"https://api.github.com/repos/{repo}/pulls/{n}", token)
            out[n] = {
                "state": "merged" if d.get("merged_at") else (d.get("state") or "unknown"),
                "closed_at": (d.get("closed_at") or "")[:10],
                "title": d.get("title") or "",
                "author": (d.get("user") or {}).get("login") or "",
            }
        except Exception:
            out[n] = {"state": "unknown", "closed_at": "", "title": "", "author": ""}
    return out


def open_pr_numbers(repo, token=None):
    """Every open PR number in `repo`, a page of 100 at a time."""
    numbers, page = set(), 1
    while True:
        batch = _github_get(
            f"https://api.github.com/repos/{repo}/pulls?state=open&per_page=100&page={page}", token
        )
        numbers.update(pr["number"] for pr in batch)
        if len(batch) < 100:
            return numbers
        page += 1


def prune(name, profiles_dir=None, token=None, dry_run=False):
    """Remove selected PRs that are no longer open from a profile's own file.

    Edits `select.prs`, `order_seq` and `pin` of the named profile only: a
    parent it extends is left alone, and so is its description, which is the
    curator's prose. Returns {pr: details} of what was (or would be) removed.
    """
    data, path = _read(name, profiles_dir)
    repo = (data.get("base") or {}).get("repo") or "IfcOpenShell/IfcOpenShell"
    selected = set(_as_int_set((data.get("select") or {}).get("prs")))
    gone = selected - open_pr_numbers(repo, token)
    if not gone:
        return {}
    details = closed_pr_details(repo, gone, token)
    if dry_run:
        return details

    def kept(v):
        return _as_int_set([v]).isdisjoint(gone)

    data["select"]["prs"] = [p for p in data["select"]["prs"] if kept(p)]
    if "order_seq" in data:
        data["order_seq"] = [p for p in data["order_seq"] if kept(p)]
    if "pin" in data:
        data["pin"] = {k: v for k, v in data["pin"].items() if kept(k)}

    with open(path, "r", encoding="utf-8", newline="") as f:
        crlf = "\r\n" in f.read()
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text.replace("\n", "\r\n") if crlf else text)
    return details


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="Inspect and validate BonsaiPR profiles")
    ap.add_argument("command", choices=["show", "check", "base", "prune"])
    ap.add_argument("name", nargs="?", default=None)
    ap.add_argument("--profiles", default=None)
    ap.add_argument("--dry-run", action="store_true", help="prune: list, change nothing")
    args = ap.parse_args(argv)

    if args.command == "prune":
        if not args.name:
            print("❌ prune needs a profile name", file=sys.stderr)
            return 1
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        try:
            gone = prune(args.name, profiles_dir=args.profiles, token=token, dry_run=args.dry_run)
        except ProfileError as e:
            print(f"❌ {e}", file=sys.stderr)
            return 1
        except Exception as e:
            print(f"❌ could not ask GitHub which PRs are open: {e}", file=sys.stderr)
            return 1
        if not gone:
            print(f"✅ every PR selected by '{args.name}' is open")
            return 0
        verb = "would remove" if args.dry_run else "removed"
        print(f"{verb} {len(gone)} PR(s) no longer open from '{args.name}':")
        for n, d in sorted(gone.items()):
            when = f" {d['closed_at']}" if d["closed_at"] else ""
            print(f"  #{n:<6} {d['state']:<7}{when}  {d['author']}: {d['title'][:60]}")
        if not args.dry_run:
            print("   The description is yours to update; commit the profile as usual.")
        return 0

    try:
        profile = load_profile(args.name, profiles_dir=args.profiles, verbose=False)
        base_branch = resolve_base_branch(profile)
    except ProfileError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1

    if args.command == "base":
        # Bare output, for `SOURCE_BASE_BRANCH=$(... base NAME)` in the workflow.
        print(base_branch)
        return 0

    print(f"{profile.summary()}   [{profile.source}]")
    if profile.description:
        print(f"   {profile.description}")

    if args.command == "show":
        print()
        print(f"  mode            {profile.mode}")
        print(f"  users           {profile.users}")
        print(f"  excluded_prs    {sorted(profile.excluded_prs) or '—'}")
        print(f"  skip_cpp        {profile.skip_cpp}")
        if profile.pins:
            print(f"  pins            {profile.pins}")
        if profile.pin_sources:
            print(f"  pinned from     {profile.pin_sources}")
        for entry in profile.glue:
            print(f"  glue            {entry['name']}: {entry['sha'][:10]} from {entry['from']}, after #{', #'.join(map(str, entry['after']))}")
        if profile.prefer:
            print(f"  prefer          {profile.prefer}")
        arch = profile.architectural_objections()
        if arch:
            print(f"\n  architectural objections ({len(arch)}):")
            for num, rec in sorted(arch.items()):
                stale = f" @{rec['since']}" if rec.get("since") else ""
                print(f"    #{num}{stale}: {rec.get('reason', '(no reason)')}")

    for w in profile.warnings:
        print(f"⚠️  {w}")
    return 1 if (args.command == "check" and profile.warnings) else 0


if __name__ == "__main__":
    sys.exit(main())

# Standing up a curated BonsaiPR instance

How to run your own BonsaiPR that builds *your* curation rather than every open
PR — which is what makes you a distinct publisher under
[RFC-001](../../proposals/RFC-001-federated-curated-builds.md) instead of a
second copy of the canonical answer.

**New here?** Start with [`docs/TUTORIAL.md`](../../docs/TUTORIAL.md) — a
step-by-step walkthrough from both sides, installing a curated build and
publishing one. This file is the reference you graduate to.

The canonical instance at `falken10vdl/bonsaiPR` builds all ~847 open PRs. A
curated instance builds only what its profile selects. Two builds of *everything*
agree trivially and tell you nothing; two builds of different curations that
agree about a PR is evidence.

---

## 1. What you need

| | |
|---|---|
| A fork of `bonsaiPR` | where the workflow runs, and where reports and releases are published |
| A fork of `IfcOpenShell` | receives the **force-pushed** build branch |
| A profile in `profiles/` | your curation |
| A PAT | pushes to a *second* repo, so the built-in `GITHUB_TOKEN` is not enough |

### The fork warning

The build branch is pushed with `--force`. `FORK_OWNER`/`FORK_REPO` must name a
fork you own and do not do other work in. `BASE_CLONE_DIR` is likewise checked
out, reset, and branch-deleted — on a runner that is a scratch directory, but if
you ever run this locally, **never point it at a repository you work in**.

---

## 2. Getting a profile

If you already maintain a build branch by hand, distil it rather than writing
one:

```bash
cd automation/scripts
python distill.py profile \
  --branch  Ryan_build-0.8.6-alpha2607071335 \
  --repo    /path/to/your/IfcOpenShell \
  --name    openingdesign \
  --maintainer OpeningDesign
```

That writes `profiles/<name>.json` and `profiles/<name>.provenance.json`. Read
the provenance file before trusting the profile — it records how every commit
was attributed and with what confidence.

Commits on your branch that belong to no PR are listed as **residue**, each with
what it most likely is:

- **squash**: its change matches an open PR's combined diff, so select that PR instead;
- **glue**: it changes or uses code from two or more PRs, so it belongs to none of
  them; you get a glue entry to fill in (§6.2);
- **fix**: it touches only one PR's code, so put it on that PR's branch;
- **own**: it touches only upstream code, so it's your own work.

Add `--fork <you>/IfcOpenShell` to also find residue that is already on a branch
of your fork but not yet a PR. Glue and fixes are found by blaming the lines a
commit changes and by the names it uses, so treat them as a strong hint, not proof.

Otherwise, copy `profiles/example-curated.json`, rename it, and replace the
contents. A PR listed in an allowlist is built even while it's a draft: listing
it is choosing it. Add `"exclude": {"drafts": true}` to skip drafts anyway.
Validate with:

```bash
python bonsaipr_profile.py check <name>
```

PRs close over time. Each build's report lists selected PRs that are no longer
open, split into *merged upstream* (already in the base) and *closed unmerged*
(the change has left the build). To take them out of the profile:

```bash
python bonsaipr_profile.py prune <name> --dry-run   # list them
python bonsaipr_profile.py prune <name>             # remove from select.prs, order_seq and pin
```

It edits only that profile's own file, not a parent it extends, and leaves the
description to you. Set `GITHUB_TOKEN` for large profiles: it asks GitHub for
every open PR, which is several calls unauthenticated.

To put your own text in every release, such as what the build is for, where to
report problems, or how to fork it, write it as Markdown in
`profiles/<name>.release-notes.md`. Stage 2 adds it to the end of each release's
notes, after the per-build sections, with a one-line pointer at the top. It's
optional; without the file the notes are unchanged.
`profiles/openingdesign.release-notes.md` is an example.

---

## 3. Repository configuration

**Secret** (Settings → Secrets and variables → Actions → Secrets):

| name | value |
|---|---|
| `BONSAIPR_TOKEN` | PAT with `repo` scope, able to push to **both** forks and create releases |

**Variables** (same page → Variables). All optional; the defaults are the
`OpeningDesign` ones:

| name | default |
|---|---|
| `BONSAIPR_DEFAULT_PROFILE` | `openingdesign` |
| `BONSAIPR_OWNER` | `OpeningDesign` |
| `BONSAIPR_REPO` | `bonsaiPR` |
| `BONSAIPR_FORK_OWNER` | `OpeningDesign` |
| `BONSAIPR_FORK_REPO` | `IfcOpenShell` |
| `BONSAIPR_ASSET_PREFIX` | *(empty)*: prefix on the published zips, the build branch and the release title, e.g. `Frankenstein_` gives `Frankenstein_bonsaiPR_py313-0.9.0-alpha…-linux-x64.zip` and `Frankenstein_build-0.9.0-alpha…`. The feed links to the prefixed names, and Blender lists and shows the add-on as `Frankenstein_BonsaiPR`; the extension id and Python module stay `bonsaiPR`. |
| `BONSAIPR_VERSION_TIME` | *(empty)*: `1` adds the hour and minute to the add-on's version (`0.9.0-alpha2612301628` instead of `0.9.0-alpha261230`), so Blender offers a second build on the same day as an update. |

A fine-grained PAT needs, on both forks: *Contents: read and write*. On the
release target it also needs *Contents: read and write* for the release upload.

---

## 4. Running a build

Actions → **Curated build** → *Run workflow*. Three inputs:

| input | options | meaning |
|---|---|---|
| **profile** | a name from `profiles/` | which curation to build |
| **stages** | `manifest-only` · `full` | how much of the pipeline to run |
| **push_branch** | `auto` · `yes` · `no` | whether to publish the build branch |

### Which mode, and when

| | `manifest-only` | `full` |
|---|---|---|
| runs | stage 0 | stages 0–2 |
| takes | a few minutes | considerably longer (packaging dominates) |
| produces | report, `state`/`events`/`rivals`/`pinned`, curated feed data | all of that, plus seven platform zips (4 × py311 for Blender 4.x, 3 × py313 for Blender 5.1 — no Intel macOS), a GitHub release, and the report archived to `automation/reports/archive/` |
| pushes a build branch | no | yes |
| use it when | you want the record refreshed — after PRs move, or before aggregating | a release is warranted: you have re-distilled, advanced the base, or otherwise reached a point where the curation is worth handing to someone |

**Start with `manifest-only`.** It answers "does my curation still build?" without
spending an hour on packaging, and it is everything the federation actually
consumes. Run `full` when the answer is yes *and* the result is worth publishing.

`push_branch: auto` follows the stage — pushed for `full`, not for
`manifest-only`. Override with `yes` when you want a branch others can check out
without making a release, which is most often just after re-distilling.

### Where the output goes

| artefact | where it lands | how long it lasts |
|---|---|---|
| manifest, events, rivals, pins | committed to `automation/reports/` | permanent |
| build report | workflow artifact | 14 days |
| build report (`full` only) | `automation/reports/archive/<tag>.md`, and attached to the release | permanent |
| installable zips (`full` only) | GitHub release | last 30 releases |
| build branch (when pushed) | your IfcOpenShell fork | last 30 branches |

**A partial build now fails the run.** Stage 1 used to return success if *any*
zip existed, so the three py313 targets could fail on every full build — the
runner had no `python3.13` — and still publish a release missing 3 of its 7
artefacts, with Blender 5.1 users silently unserved. If a target fails, the run
stops before publishing; `BONSAIPR_ALLOW_PARTIAL_BUILD=1` overrides it
deliberately. `build_targets.json` in the build directory records what built and
what did not.

Note the asymmetry: a `manifest-only` report is **not** archived, so it survives
only as an expiring artifact. If you want a permanently readable report, that is
a reason to run `full`.

### Why nothing is scheduled

Every run is started by hand, deliberately.

The obvious objection is that the run-to-run history federation aggregates
cannot be back-filled, so it should accrue on a timer. That is worth less than
it sounds: `streak.days` measures elapsed time, which passes whether or not you
build, and `streak.builds` is an artifact of how often you run rather than a
property of the change. Only short-lived flapping is genuinely better caught by
frequent sampling, and a flap that resolves before anyone looks is thin
evidence. Against that, every run commits report files here, so an hourly
cadence meant two dozen commits a day of churn.

There is also a better reason than cost: **sampling at your own cadence measures
what you actually experience.** "This changed between my builds" says more than
"it changed at 3am between two runs nobody looked at."

If you later want automation, daily is a far better trade than hourly. Add a
`schedule:` trigger and note that `inputs` is empty on it — `PROFILE`, `STAGES`
and `BONSAIPR_PUSH_BRANCH` must keep their fallbacks, or a cron run will build
every open PR unpinned and release it.

---

## 5. What to expect

- **Time is dominated by fetching**, not merging: each PR comes from a different
  contributor's fork, so a 160-PR profile does 160 fetches from 160 remotes.
- **A single-order profile builds once.** If `orders` names one order, `main.py`
  skips the descending / by-updated retries — a selective profile usually has
  few internal conflicts, so three near-identical builds would be wasted.
- **Selected PRs that closed are reported, not silently dropped.** Stage 0 prints
  which of your selected PRs are no longer open. That is your signal that the
  profile has drifted and wants regenerating.
- **Disk is the likeliest failure.** The workflow reclaims ~20 GB before
  starting; if a `full` run still fails on space, use `manifest-only`, which
  needs far less.

---

## 6. The base, and advancing it

A profile can **pin** the commit it builds on:

```json
"base": { "repo": "IfcOpenShell/IfcOpenShell", "branch": "v0.8.0",
          "commit": "644b92263d" }
```

Omit `commit` to follow the branch tip. `distill` sets it automatically to the
commit your branch was derived from, because that is where its PR set is known
to apply.

**Why pinning helps.** Upstream drift, not PR quality, is what breaks most
merges — a PR that applied cleanly when written conflicts months later because
the base moved under it. Measured on the `openingdesign` curation:

| base | date | in isolation | replayed in order |
|---|---|---:|---|
| pinned `644b92263d` | 2026-07-07 | **127/129** | 117 head, 11 pinned, 1 dropped |
| `89523999b3` | 2026-07-25 | 116/129 | 114 head, 3 pinned, 12 dropped |
| tip `f05dd4aea5` | 2026-08-09 | 116/129 | 114 head, 3 pinned, 12 dropped |

Advancing frees 8 pinned PRs and costs 12 — a net loss of 11 from the build, and
seven of the eight it frees are only 0–2 commits behind anyway. The `+0` the
isolation column reports for every candidate is not a finding; that mode cannot
see stack interactions at all. This asymmetry is specific to an allowlist
profile: every selected PR predates the pin, so a newer base can mostly only take
PRs away.

Note the denominator is **129, not 156**: closed PRs keep a fetchable
`refs/pull/<n>/head` but never enter a build, and scoring them inflates every
figure here. The advisor filters them out using the state snapshot the pipeline
publishes each run.

**What it costs.** The build stops receiving upstream fixes, and rebase debt
compounds. Pinning and never looking is how a distribution rots. Pinning *while
watching the number* is how one stays healthy — which is what the rest of this
section is for.

### 6.1 Advancing the pin

The base and the PR pins move **together** — see the warning at step 6 before
starting, because advancing one without the other makes the build worse than
leaving both alone.

**Step 1 — measure first.**

```bash
cd automation/scripts
python base_advisor.py --profile openingdesign --repo /path/to/IfcOpenShell
python base_advisor.py --profile openingdesign --repo /path/to/IfcOpenShell --in-stack
```

Read-only: it evaluates candidate bases with `git merge-tree`, never checks
anything out, and deletes its own scratch refs. **The "lost" column is your task
list** — those are the PRs that stop merging if you advance.

**Run both modes.** The default merges each PR onto the base alone; `--in-stack`
replays them in curation order, each onto the result of the last, which is what
the build does. The difference is not cosmetic: a PR can merge onto every
candidate base perfectly and still need a pin because it collides with a PR
merged before it. In default mode those PRs are invisible, so its "gained"
column reads `+0` whether or not advancing would free them. **Decide on the
`--in-stack` numbers**; use the default only for the cheap "lost" list.

**Step 2 — split the list by who owns it.** Your own PRs you can rebase today.
Other people's you cannot. On the first run of this exercise, 8 of 11 blockers
were the curator's own.

**Step 3 — rebase your own PR branches.** This happens in your IfcOpenShell
clone, *not* in the profile: a profile references PRs, it does not contain their
commits. For each one:

```bash
git checkout <pr-branch>
git rebase origin/v0.8.0        # resolve conflicts
git push --force-with-lease     # updates the PR head
```

`--force-with-lease`, not `--force`: these are open PRs and someone else may
have pushed to them. See [`prompts/rebase branch onto v0.8.0.md`](../../prompts/rebase%20branch%20onto%20v0.8.0.md).

**Step 4 — re-measure.** The lost column should have shrunk by exactly the
number you rebased. That is the check that the work actually landed.

**Step 5 — decide about PRs that are not yours.** In descending order of
usefulness:

1. **Ask the author to rebase.** Their conflict with the base is real and affects
   every build, not only yours.
2. **Exclude it**, with a reason so the objection carries information:
   `"exclude": {"prs": {"5452": {"why": "regression", "reason": "no longer merges against v0.8.0", "since": "<their head sha>"}}}`
3. **Stay pinned** a while longer, if the PR matters more than the upstream fixes
   you are forgoing.

**Step 6 — advance the base and clear the PR pins together.** Edit
`base.commit`, **and empty or regenerate `pin`**, then rebuild. Confirm the
landing count went *up*.

> ⚠️ **Do not advance the base while carrying the old PR pins.** They are not
> independent settings. `pin` holds the commits a curator validated *against the
> old base*; replaying that old code onto a newer base conflicts more, not less,
> while the PR authors have generally been rebasing their heads *toward* the new
> base. Measured across 129 PRs:
>
> | | validated pins | current heads |
> |---|---:|---:|
> | **pinned base** (2026-07-07) | **128/129** | 127/129 |
> | **`v0.8.0` tip** | **113/129** | **116/129** |
>
> Matched pairs win. Old base with old pins lands 128; new base with current
> heads lands 116; new base with *old* pins lands 113 — worse than never having
> pinned anything. Consistency between the base and the PR commits matters more
> than the recency of either.
>
> (These are isolated merges of each PR against the base, so they measure base
> compatibility, not a build total — a real build also loses PRs to PR-vs-PR
> races. The comparison between cells is what counts.)

So when you advance:

```bash
# regenerate the profile against the new base — this re-derives `pin`
python distill.py profile --branch <your-build-branch> --repo /path/to/IfcOpenShell \
  --name <profile> --maintainer <you>
```

or, if you are not re-distilling, set `"pin": {}` by hand and let every PR build
at its current head. Re-pinning then happens naturally the next time you
hand-validate a branch.

### 6.2 Carrying a fix to someone else's PR

Sometimes a PR you need stops merging, and you can't push a fix to its branch.
An author may be away, or the branch may be on an **organisation fork**, which
GitHub never opens to maintainer edits. You can still carry the fix:

1. **Rebase it as one commit on the new base**, on a branch on your own fork.
   Keep the original author (`git commit --author=...`), and say in the message
   what changed.
2. **Pin the PR to that commit, and say where it lives:**

   ```json
   "pin": { "8293": { "sha": "c7028ea973…", "from": "theoryshaw/IfcOpenShell:pr-8293-on-v0.9.0" } }
   ```

   `from` is `owner/repo:branch`, or `owner/repo#N` for a pull request there.
   It's needed because GitHub won't serve a commit by its SHA through another
   repository in the fork network; the build has to fetch the named source.
3. **Tell the author on their PR**, with a compare link such as
   `https://github.com/IfcOpenShell/IfcOpenShell/compare/v0.9.0...theoryshaw:pr-8293-on-v0.9.0`.
   It shows exactly their change, which they can review and force-push to their
   branch.

Rebase rather than merge the new base in. A merge commit works for the build,
but offered as a pull request against the author's branch it carries every
upstream commit their branch lacks; one such PR listed 647. Keep a *PR on the
PR* for a fix that is a few commits on top of the author's branch, where it reads
cleanly.

Stage 0 still tries the PR's own head first. Only when that fails does it fetch
the source and merge the pinned commit. The report marks the row 📌 and links
the source, and the manifest records `"via"`, so nobody mistakes your version
for the author's.

Switching back needs nothing: once the author updates their branch so it merges,
the build uses their head again, and the next time you refresh pins to newest
heads the pin becomes a plain commit. If their head contains your exact pinned
commit, stage 0 also prints that the `from` is no longer needed.

**Glue: a fix that joins two PRs.** Some fixes belong to no single PR. Mirror
sync on profile moves needs #7003's mirroring and #10348's extrusion handle
together, so it can't live on either, and a pin can't carry it: a pin is used
only when a PR's head fails to merge, and both of these merge fine. List such a
commit as glue:

```json
"glue": [
  {
    "name": "mirror-sync-profile-edits",
    "after": [7003, 10348],
    "sha": "aafc063a44…",
    "from": "theoryshaw/IfcOpenShell:glue/mirror-sync-profile-edits",
    "note": "Mirror sync also on profile moves and depth edits"
  }
]
```

Stage 0 cherry-picks it, applying only its own change, right after the last of
its `after` PRs in build order. It's skipped if one of those PRs didn't land, and
reported as *already present* when its change is already in the build, usually
because an author took it, which means the entry can go. The report lists glue
in a table of its own and the manifest records it under `glue`, apart from the
PRs, because it's your code, not an author's. Make its parent a commit that
already holds the PRs it joins (for example one PR's head with the other merged
in), so the cherry-pick applies just the fix.

**Branches: work that has no PR.** Upstream sometimes keeps a feature on a
branch without a PR; `rab_infrastructure` held 90 commits of alignment work.
To build one in, list it under `branches`:

```json
"branches": [
  {
    "name": "rab_infrastructure",
    "from": "IfcOpenShell/IfcOpenShell:rab_infrastructure",
    "after": "end",
    "pin": {"sha": "1d30184fc4…", "from": "theoryshaw/IfcOpenShell:branch-rab_infrastructure-on-v0.9.0"}
  }
]
```

Stage 0 merges the branch's current head, a real merge, so its authors keep
their commits. It goes right after its `after` PRs, or after every PR with
`"end"`, which glue accepts too. When the head doesn't merge, the `pin` is used
instead; typically that's the branch with the base merged in and the conflicts
resolved, which `replay.py --resolve-from` can do from your build branch. The
report lists branches in their own table with their authors, and the manifest
records them under `branches`. When the branch gets a PR, select the PR instead
and remove the entry.

### 6.3 Replaying locally, and keeping your own PRs clear of each other

`automation/scripts/replay.py` builds the profile the way stage 0 does, without
a run: every PR in order at its head, falling back to its pin. It adds only
loose git objects to the clone you point it at, so a scratch clone
(`git clone --bare --shared <your clone> scratch.git`) is the safest place.

```bash
cd automation/scripts
python replay.py replay   --repo ../scratch.git --profile openingdesign --checks
python replay.py culprit  --repo ../scratch.git --profile openingdesign        # why each dropped PR drops
python replay.py check-pr 10501 --head my-branch --repo ../scratch.git --profile openingdesign
```

`--checks` runs the build's own checks on the result: calls to functions the
base removed, and bim modules reaching `bonsai.bim.*` while loading.

**If you build by hand, your build branch already holds your resolutions.**
`--resolve-from <your build branch>` uses them: when a PR conflicts, each
conflict hunk is looked up by the lines around it in your branch's version of
the file, and your branch's text is used. `--write-pins pr-` then saves each
resolved PR as a branch `pr-<n>`: its head with only the PRs it collides with
merged in, ready to push to your fork and use as a pin with `"from"` (§6.2).

```bash
python replay.py replay --repo ../scratch.git --profile openingdesign     --resolve-from my-build-branch --write-pins pr-
```

A merge can apply cleanly and still be wrong, so the same run lists every
function a resolved PR changes that differs from your branch (`--divergence`
does it for every PR). Read that list: it shows resolutions that were not
conflicts, and work on your branch that is in no PR. A conflict with code your
branch is too old to have, newer upstream code for instance, cannot be resolved
this way and still drops. `check-pr`
is for before you push to a PR: it builds the profile with that PR at the new
head, never falling back to its pin, and lists any other PR that lands or drops
because of it. It exits non-zero when something breaks.

Most collisions between PRs are two additions at the same spot, not real
disagreements. A few habits in PRs you write avoid most of them:

- **Import names, not modules, for the standard library**: `from math import tau`
  sits apart from the `import x` lines other PRs add, where `import math` would
  collide with someone's `import json`.
- **Keep registration lists alphabetical.** An operator added next to a related
  one lands where another PR adds its own.
- **Don't append at the end** of a test file, a class or a panel. Put new tests
  beside the code they test, and new preference rows where they belong in the
  panel.
- **Don't extend a line another PR is likely to touch**, such as a step list in a
  long function. Where two PRs must add steps at the same point, one of them has
  to stack on the other.

---

## 7. Subscribing to a curated build in Blender

A full run publishes two feeds:

| feed | URL | advertises |
|---|---|---|
| root | `.../bonsaiPR/main/index.json` | "BonsaiPR" — whatever this instance builds |
| curated | `.../bonsaiPR/main/profiles/<name>/index.json` | "BonsaiPR · `<name>`" |

Both point at the same release. The difference is what the subscriber can tell:
once instances build *different* curations, "BonsaiPR" stops identifying
anything, and a per-profile feed makes subscribing a choice between curations
rather than a bet on how someone configured theirs.

To subscribe, add the curated URL as a remote repository — the steps are the
same as the root feed in the project README:

```
https://raw.githubusercontent.com/OpeningDesign/bonsaiPR/main/profiles/openingdesign/index.json
```

> ⚠️ **One at a time.** The extension id stays `bonsaiPR` in every feed, on
> purpose: curated builds are the same Python module, so they are *alternatives*,
> not companions. The existing "enable Bonsai **or** BonsaiPR, never both" rule
> applies between two curations as well. Distinct ids would wrongly imply they
> can coexist.

The root `index.json` keeps its URL and keeps working, so existing subscribers
are never moved.

---

## 8. Joining the federation

Once your instance publishes reports, others add you to their `peers.json` and
your curation starts contributing to the aggregate. Your reports are already at
a stable public URL by virtue of being committed:

```
https://raw.githubusercontent.com/<owner>/bonsaiPR/main/automation/reports/
```

Aggregate locally at any time with:

```bash
cd automation/scripts && python federate.py digest
```

Cross-publisher aggregation is RFC-001 phase 2 and is not built yet — this is
the half that has to exist first, since there is nothing to federate until a
second real curation is publishing.

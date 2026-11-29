<!-- Generated with the assistance of an AI coding tool. Added to the end of every Frankenstein release's notes by stage 2 (profile_release_notes). -->

## 🧟 About Frankenstein

Bonsai improves through pull requests to [IfcOpenShell](https://github.com/IfcOpenShell/IfcOpenShell), and many useful ones wait weeks or months for review. [OpeningDesign](https://github.com/OpeningDesign) uses Bonsai daily for architectural production work and didn't want to wait. So we stitch a hand-picked set of *open* pull requests onto the current IfcOpenShell `v0.9.0` and ship the result as one add-on: a build sewn together from many parts, hence the name.

It started as a personal build branch, assembled by hand one merge at a time. That branch was turned into a written-down list, called a **profile** ([`profiles/openingdesign.json`](https://github.com/OpeningDesign/bonsaiPR/blob/main/profiles/openingdesign.json)), and is now built by [BonsaiPR](https://github.com/falken10vdl/bonsaiPR), the automation [@falken10vdl](https://github.com/falken10vdl) wrote to package open pull requests as a Blender extension. BonsaiPR's own build takes almost every open PR. Frankenstein is a *curated* build: it carries only the PRs its curator chose. The idea behind curated builds, and how several of them could pool their judgement, is explained in [plain language here](https://github.com/OpeningDesign/bonsaiPR/blob/main/proposals/RFC-001-federated-curated-builds_plain-language.md).

How it is kept:

- **Each PR is built at its latest commit.** When a PR clashes with another one in the build, the clash is fixed on that PR's own branch, so the fix can reach upstream too.
- **A PR leaves the build when it closes, or when it merges upstream**, where everyone gets it anyway.
- **Every release lists exactly what went in:** the full report linked above names each PR and the commit it was built at.

⚠️ **This is a testing build.** It's used daily in real work, but it combines code that hasn't finished review. Keep backups of your IFC files.

## 🤝 How to contribute

- **Report a problem or ask for a PR** in the [Frankenstein thread on OSArch](https://community.osarch.org/discussion/3625/openingdesigns-frankenstein-build). Include the PR number if you know it, and **Copy Debug Information** from Bonsai's error panel for crashes.
- **A bug in one particular feature** belongs on that feature's pull request upstream, where its author will see it. The report linked above maps each feature to its PR.
- **Code goes upstream, not here.** Frankenstein only carries pull requests opened against [IfcOpenShell](https://github.com/IfcOpenShell/IfcOpenShell). Open yours there, then ask in the thread for it to be included.
- **Improvements to the build tooling** are welcome as issues or pull requests on [OpeningDesign/bonsaiPR](https://github.com/OpeningDesign/bonsaiPR) or [falken10vdl/bonsaiPR](https://github.com/falken10vdl/bonsaiPR).

## 🛠️ Make your own build

Anyone with a GitHub account can publish their own curated build. Nothing needs installing on your computer: GitHub Actions builds it, and Blender installs it from your own feed URL. In outline:

1. **Fork two repositories:** [OpeningDesign/bonsaiPR](https://github.com/OpeningDesign/bonsaiPR), where the build runs and releases are published, and [IfcOpenShell](https://github.com/IfcOpenShell/IfcOpenShell), which receives the build branch. Use an IfcOpenShell fork you don't work in, because the build force-pushes to it.
2. **Write a profile:** a JSON file in `profiles/` listing the PR numbers you want, on a base branch such as `v0.9.0`.
3. **Add a token and settings to your fork:** a `BONSAIPR_TOKEN` secret, and variables naming your profile and your two forks.
4. **Run the *Curated build* workflow** from the Actions tab: first `manifest-only` (a few minutes, shows what merges), then `full` (zips, a release, and your feed).
5. **Share your feed URL**, `https://raw.githubusercontent.com/<you>/bonsaiPR/main/profiles/<name>/index.json`. Anyone can add it in Blender the way this build was installed above.

The step-by-step version is the [**tutorial**](https://github.com/OpeningDesign/bonsaiPR/blob/main/docs/TUTORIAL.md). The [**operator guide**](https://github.com/OpeningDesign/bonsaiPR/blob/main/.github/workflows/README-curated-build.md) covers the details: base branches, pins and troubleshooting.

### Start from Frankenstein

You don't have to start from scratch. After forking `OpeningDesign/bonsaiPR` you already have Frankenstein's profile, so you can:

- **Take Frankenstein minus a few PRs.** Write a short profile that inherits it, and list what to leave out:

  ```json
  {
    "schema": 1,
    "name": "mybuild",
    "description": "Frankenstein without two PRs I don't need.",
    "maintainer": "yourname",
    "inherits": "openingdesign",
    "exclude": { "prs": [10045, 9517] }
  }
  ```

  `python automation/scripts/bonsaipr_profile.py check mybuild` confirms what it selects. Sync your fork to pick up Frankenstein's later changes.
- **Make it your own.** Copy `profiles/openingdesign.json` to `profiles/mybuild.json`, change `name` and `maintainer`, and edit the PR list. Your copy no longer follows Frankenstein, so you decide what goes in.

Already keep your own build branch? `distill.py` can turn it into a profile; see section 2.2 of the tutorial.

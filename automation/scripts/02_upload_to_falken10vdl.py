import os
import sys
import subprocess
import requests
import json
import glob
import re
import time
import zipfile
from datetime import datetime
from urllib.parse import quote
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Configuration
GITHUB_TOKEN = os.getenv(
    "GITHUB_TOKEN"
)  # Set your GitHub token in environment variables
GITHUB_OWNER = os.getenv("GITHUB_OWNER", "falken10vdl")
GITHUB_REPO = os.getenv("GITHUB_REPO", "bonsaiPR")
FORK_OWNER = os.getenv("FORK_OWNER", GITHUB_OWNER)
FORK_REPO = os.getenv("FORK_REPO", "IfcOpenShell")
SOURCE_REPO_OWNER = os.getenv("SOURCE_REPO_OWNER", "IfcOpenShell")
SOURCE_REPO_NAME = os.getenv("SOURCE_REPO_NAME", "IfcOpenShell")
# Must match stage 0: the profile's base.branch decides (it names the release).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bonsaipr_profile

SOURCE_BASE_BRANCH = bonsaipr_profile.resolve_base_branch(bonsaipr_profile.load_profile(verbose=False))

# Optional prefix on the published addon zips, so an instance's builds are told
# apart from the canonical ones at a glance (e.g. "Frankenstein_" gives
# Frankenstein_bonsaiPR_py313-0.9.0-alpha2610031945-linux-x64.zip). Applied to
# the asset name at upload; the files on disk, the README and the extension id
# are unchanged, and the feed links to the prefixed names. Empty by default.
ASSET_PREFIX = os.getenv("BONSAIPR_ASSET_PREFIX", "").strip()
if not re.fullmatch(r"[A-Za-z0-9._-]*", ASSET_PREFIX):
    raise SystemExit(
        f"BONSAIPR_ASSET_PREFIX={ASSET_PREFIX!r}: only letters, digits, '.', '_' and '-' "
        f"are allowed, since it becomes part of every download URL"
    )

# Use token in URLs for authenticated Git operations
bonsaiPR_repo_url = (
    f"https://{GITHUB_TOKEN}@github.com/{GITHUB_OWNER}/{GITHUB_REPO}.git"
)
bonsaiPR_repo_url_public = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}.git"

VERSIONED_TAG_PATTERN = re.compile(
    r"^v[\d.]+-alpha\d{10}(?:-(?:asc|desc|upd)|\[(?:asc|desc|upd)\])?$"
)

# --- Per-order PR state snapshots + run-to-run deltas ---------------------
# pr_state lives alongside this script; runs with cwd=scripts_dir so a plain
# import resolves.
import pr_state

# Committed snapshots/event logs live in automation/reports (this file is in
# automation/scripts).
REPORTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reports")
# Maps the parsed "Merge Order:" value to its tag suffix so each order gets its
# own diff lineage (never diff ascending vs by-updated). Sourced from pr_state
# rather than restated here: the two copies had to agree, and a new order
# (`recorded`, RFC-001 s5.3) is exactly the kind of change that would have been
# added to one and not the other.
_ORDER_SUFFIX = pr_state.ORDER_SUFFIX_BY_NAME


class _StageZeroOwnsManifest(Exception):
    """Raised to skip this function's legacy manifest write.

    Not an error: it means stage 0 already wrote state/events/delta for this run,
    so there is nothing here to recompute."""


def _reports_publish_branch(repo_dir):
    """Branch the report/state files are committed to (for building blob links).

    Kept consistent with commit_reports.py: BONSAIPR_REPORTS_BRANCH if set,
    else the repo's current branch, else 'main'.
    """
    branch = os.getenv("BONSAIPR_REPORTS_BRANCH")
    if branch:
        return branch
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip() or "main"
    except Exception:
        return "main"


def feed_url():
    """The Blender feed this release is listed in, as a subscriber would paste it.

    The curation's own feed when a profile is set (written beside the root
    index.json by write_profile_feed), else the root one; on the branch stage 2
    commits index.json to, which is the one checked out.
    """
    repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    try:
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir, capture_output=True, text=True,
        ).stdout.strip()
    except Exception:
        branch = ""
    if not branch or branch == "HEAD":
        branch = "main"
    profile = os.getenv("BONSAIPR_PROFILE", "").strip()
    path = f"profiles/{profile}/index.json" if profile else "index.json"
    return f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{branch}/{path}"


def profile_release_notes():
    """The curator's own text for every release: profiles/<profile>.release-notes.md.

    Backstory, how to contribute, how to fork - things that belong to one
    curation, not to the pipeline every instance shares. Optional: without the
    file, or without a profile, the release body is unchanged.
    """
    profile = os.getenv("BONSAIPR_PROFILE", "").strip()
    if not profile:
        return ""
    repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    path = os.path.join(repo_dir, "profiles", f"{profile}.release-notes.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""
    except OSError as e:
        print(f"⚠️ Could not read {path}: {e}")
        return ""


def install_section():
    """How to subscribe in Blender, so updates arrive without downloading zips."""
    return f"""## 🧩 Install in Blender

Add this build's feed as a remote extension repository (Blender 4.2 or later), and Blender offers each new build as an update:

```
{feed_url()}
```

1. **Edit → Preferences → Get Extensions**. Allow online access if asked.
2. Open the **Repositories** dropdown (top right), click **+**, then **Add Remote Repository**.
3. Paste the URL, tick **Check for Updates on Startup**, and click **Create**.
4. Search `bonsai` and **Install** BonsaiPR.
5. In **Add-ons**, enable Bonsai or BonsaiPR, never both, then restart Blender.

"""


def get_build_paths():
    """Get the paths for built addons"""
    # Updated to use the actual build directory created by 01_build script
    build_base_dir = os.getenv(
        "BUILD_BASE_DIR", "/home/falken10vdl/bonsaiPRDevel/bonsaiPR-build"
    )
    return os.path.join(build_base_dir, "src", "bonsaiPR", "dist")


def get_reports_path():
    """Get the reports directory"""
    return os.getenv("REPORT_PATH", "/home/falken10vdl/bonsaiPRDevel")


def get_branch_name():
    """The build branch stage 0 created, as its report names it.

    It used to be rebuilt from the clock, which only matches stage 0's name if
    both run in the same minute - they run ~15 minutes apart - and could not
    know stage 0's prefix. The clock is now only a fallback for a missing report.
    """
    report = find_report_file()
    if report and os.path.exists(report):
        with open(report, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Branch:"):
                    return line.split(":", 1)[1].strip()
    current_datetime = datetime.now().strftime("%y%m%d%H%M")
    version = SOURCE_BASE_BRANCH.removeprefix("v")
    return f"{ASSET_PREFIX}build-{version}-alpha{current_datetime}"


def get_version_info():
    """Get version information for naming - includes hour+minute for on-demand builds"""
    current_datetime = datetime.now().strftime("%y%m%d%H%M")
    version = SOURCE_BASE_BRANCH.removeprefix("v")
    pyversion = "py311"
    return version, pyversion, current_datetime


def setup_git_authentication():
    """Setup Git to use token for authentication"""
    try:
        # Set Git credentials for the bonsaiPR repository
        subprocess.run(
            ["git", "config", "user.name", "GitHub Actions"],
            capture_output=True,
            cwd=os.getcwd(),
        )
        subprocess.run(
            ["git", "config", "user.email", "actions@github.com"],
            capture_output=True,
            cwd=os.getcwd(),
        )

        # Check if we're in a git repository, if not initialize one
        result = subprocess.run(["git", "status"], capture_output=True, cwd=os.getcwd())
        if result.returncode != 0:
            print(
                "ℹ️ Not in a git repository, initializing temporary git repo for tag operations..."
            )
            subprocess.run(["git", "init"], capture_output=True, cwd=os.getcwd())
            subprocess.run(
                ["git", "remote", "add", "origin", bonsaiPR_repo_url],
                capture_output=True,
                cwd=os.getcwd(),
            )
        else:
            # Update remote URL to use token
            subprocess.run(
                ["git", "remote", "set-url", "origin", bonsaiPR_repo_url],
                capture_output=True,
                cwd=os.getcwd(),
            )

        print("✅ Git authentication configured")
        return True

    except Exception as e:
        print(f"⚠️ Warning: Could not setup Git authentication: {e}")
        return False


def cleanup_local_tag(tag_name):
    """Remove local tag if it exists to prevent conflicts"""
    try:
        # Setup Git authentication first
        setup_git_authentication()

        # Check if the tag exists locally
        result = subprocess.run(
            ["git", "tag", "-l", tag_name],
            capture_output=True,
            text=True,
            cwd=os.getcwd(),
        )

        if result.stdout.strip():
            print(f"🏷️ Removing existing local tag: {tag_name}")
            subprocess.run(
                ["git", "tag", "-d", tag_name], capture_output=True, cwd=os.getcwd()
            )
            print(f"✅ Local tag {tag_name} removed")

        # Try to remove the tag from origin to clean up remote (optional, may fail if tag doesn't exist)
        print(f"🏷️ Attempting to remove remote tag: {tag_name}")
        result = subprocess.run(
            ["git", "push", "origin", f":{tag_name}"],
            capture_output=True,
            text=True,
            cwd=os.getcwd(),
        )

        if result.returncode == 0:
            print(f"✅ Remote tag {tag_name} removed")
        else:
            print(f"ℹ️ Remote tag {tag_name} may not exist (this is normal)")

    except Exception as e:
        print(f"ℹ️ Note: Could not clean up tag {tag_name}: {e}")


def github_headers():
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def delete_remote_tag_ref(tag_name):
    """Delete a remote Git tag reference by name."""
    encoded_tag = quote(tag_name, safe="")
    tag_url = (
        f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/git/refs/tags/{encoded_tag}"
    )
    tag_response = requests.delete(tag_url, headers=github_headers())
    return tag_response.status_code == 204


def extract_tag_timestamp(tag_name):
    """Extract YYMMDDHHMM timestamp from versioned tag names."""
    match = re.search(r"alpha(\d{10})", tag_name)
    return match.group(1) if match else ""


def cleanup_old_tags():
    """Delete old version tags from GitHub, keeping only the newest 30."""
    print("\n🧹 Checking for old tags to clean up...")

    try:
        url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/tags"
        all_tags = []
        page = 1

        while True:
            params = {"per_page": 100, "page": page}
            response = requests.get(url, headers=github_headers(), params=params)

            if response.status_code != 200:
                print(f"⚠️ Could not fetch tags: {response.status_code}")
                return

            page_tags = response.json()
            if not page_tags:
                break

            all_tags.extend(page_tags)
            page += 1

            # Safety limit
            if len(all_tags) >= 500:
                break

        versioned_tags = [
            tag["name"]
            for tag in all_tags
            if VERSIONED_TAG_PATTERN.match(tag.get("name", ""))
        ]

        if len(versioned_tags) <= 30:
            print(f"✅ Found {len(versioned_tags)} tags (≤30), no cleanup needed")
            return

        versioned_tags.sort(key=extract_tag_timestamp, reverse=True)
        tags_to_delete = versioned_tags[30:]

        print(f"📊 Found {len(versioned_tags)} tags, keeping last 30")
        print(f"🗑️  Deleting {len(tags_to_delete)} old tags...")

        deleted_count = 0
        for tag_name in tags_to_delete:
            if delete_remote_tag_ref(tag_name):
                deleted_count += 1
                print(f"  ✓ Deleted tag: {tag_name}")
            else:
                print(f"  ✗ Failed to delete tag: {tag_name}")

        print(f"✅ Tag cleanup complete: {deleted_count}/{len(tags_to_delete)} tags deleted")

    except Exception as e:
        print(f"⚠️ Error during tag cleanup: {e}")


def get_release_tag(timestamp=None):
    """Generate release tag with timestamp for on-demand builds"""
    if timestamp is None:
        timestamp = datetime.now().strftime("%y%m%d%H%M")
    version = SOURCE_BASE_BRANCH.removeprefix("v")
    pyversion = "py311"
    return f"v{version}-alpha{timestamp}"


def parse_version_from_tag(tag_name):
    """Extract semantic version (X.Y.Z) from tags like vX.Y.Z-alphaYYMMDDHHMM."""
    if not tag_name:
        return None
    m = re.match(r"^v([\d.]+)-alpha\d+", tag_name)
    return m.group(1) if m else None


def feed_version(zip_path, asset_name):
    """The version the feed lists for a zip: the one its own manifest states.

    Blender refuses an archive whose manifest differs from the feed, so the feed
    copies it instead of working it out from the asset name. The name is the
    fallback for a zip without a readable manifest.
    """
    try:
        with zipfile.ZipFile(zip_path) as z:
            manifest = next(n for n in z.namelist() if n.endswith("blender_manifest.toml"))
            text = z.read(manifest).decode("utf-8")
        if m := re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE):
            return m.group(1)
    except (OSError, StopIteration, zipfile.BadZipFile) as e:
        print(f"⚠️ No manifest version in {asset_name} ({e!r}); using its name")
    m = re.search(r"bonsaiPR_py\d+-([\d.]+-alpha\d{6})", asset_name)
    return m.group(1) if m else "unknown"


def normalize_asset_name(original_filename, timestamp_10=None, target_version=None):
    """Normalize addon zip naming to [ASSET_PREFIX]bonsaiPR_pyXXX-<version>-alpha<timestamp>-<platform>.zip.

    Idempotent: a name that already carries the prefix (re-rendering an existing
    release's notes reads the published, prefixed names back) gets it once, not twice.
    """
    name = original_filename
    if ASSET_PREFIX and name.startswith(ASSET_PREFIX):
        name = name[len(ASSET_PREFIX):]
    pattern = r"^(bonsaiPR_py\d+-)([\d.]+)(?:-alpha)?(\d{6,10})(-[^.]+\.zip)$"
    m = re.match(pattern, name)
    if not m:
        return f"{ASSET_PREFIX}{name}"

    version = target_version or m.group(2)
    stamp = timestamp_10 or m.group(3)
    return f"{ASSET_PREFIX}{m.group(1)}{version}-alpha{stamp}{m.group(4)}"


def find_report_file():
    """Find the latest README report file - searches for most recent file within last hour"""
    version, pyversion, _ = get_version_info()
    reports_path = get_reports_path()
    # Search for all README files (not just exact minute match)
    pattern = f"{reports_path}/README-bonsaiPR_{pyversion}-{version}-alpha*.txt"
    report_files = glob.glob(pattern)

    if not report_files:
        return None

    # Find the most recent file by modification time
    latest_report = max(report_files, key=os.path.getmtime)

    # Verify it's from within the last hour (to avoid very old files)
    file_age = time.time() - os.path.getmtime(latest_report)
    if file_age > 3600:  # 1 hour in seconds
        print(f"⚠️ Latest README file is {int(file_age/60)} minutes old, might be stale")

    return latest_report


def update_release_body(release_id, release_name, release_body):
    """Patch the body (and name) of an existing GitHub release."""
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/{release_id}"
    response = requests.patch(
        url, headers=github_headers(), json={"name": release_name, "body": release_body}
    )
    if response.status_code == 200:
        print(f"✅ Release body updated: {response.json()['html_url']}")
        return response.json()
    else:
        print(
            f"❌ Failed to update release body: {response.status_code} {response.text}"
        )
        return None


def create_github_release(tag_name, release_name, release_body):
    """Create a new GitHub release, or update the body if it already exists."""
    # First check if release already exists
    existing_url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tags/{tag_name}"
    existing_response = requests.get(existing_url, headers=github_headers())

    if existing_response.status_code == 200:
        release_data = existing_response.json()
        print(
            f"ℹ️ GitHub release already exists: {release_data['html_url']} — updating body..."
        )
        updated = update_release_body(release_data["id"], release_name, release_body)
        return updated if updated else None

    # Create new release if it doesn't exist
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases"

    data = {
        "tag_name": tag_name,
        "target_commitish": "main",  # or "master" depending on your default branch
        "name": release_name,
        "body": release_body,
        "draft": False,
        "prerelease": True,  # Set to True since these are alpha releases
    }

    response = requests.post(url, headers=github_headers(), json=data)

    if response.status_code == 201:
        return response.json()
    else:
        print(f"Error creating release: {response.status_code}")
        print(f"Response: {response.text}")
        return None


def check_asset_exists(release_id, asset_name):
    """Check if an asset already exists in the release"""
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/{release_id}/assets"
    response = requests.get(url, headers=github_headers())

    if response.status_code == 200:
        assets = response.json()
        for asset in assets:
            if asset["name"] == asset_name:
                return True
    return False


def upload_asset_to_release(release_id, file_path, asset_name):
    """Upload an asset to a GitHub release (skip if already exists)"""
    # Check if asset already exists
    if check_asset_exists(release_id, asset_name):
        print(f"ℹ️ Asset {asset_name} already exists, skipping upload")
        return True

    url = f"https://uploads.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/{release_id}/assets"

    params = {"name": asset_name}

    try:
        with open(file_path, "rb") as f:
            headers = github_headers()
            headers["Content-Type"] = "application/octet-stream"

            response = requests.post(
                url, headers=headers, params=params, data=f, timeout=300
            )

        if response.status_code == 201:
            print(f"✅ Successfully uploaded {asset_name}")
            return True
        else:
            print(f"❌ Error uploading {asset_name}: {response.status_code}")
            print(f"Response: {response.text}")
            return False
    except Exception as e:
        print(f"❌ Network error uploading {asset_name}: {e}")
        # If it's a network error but the asset might have been uploaded, check again
        if check_asset_exists(release_id, asset_name):
            print(f"ℹ️ Asset {asset_name} appears to have been uploaded despite error")
            return True
        return False


def publish_names_in_report(report_file, addon_files, timestamp_10, target_version):
    """Rename the zips the report lists to the names they are published under.

    Stage 1 writes the report with the files as they sit on disk
    (`bonsaiPR_py311-0.9.0-alpha261005-linux-x64.zip`); the release carries them
    renamed (`Frankenstein_bonsaiPR_py311-0.9.0-alpha2610050308-linux-x64.zip`).
    Rewritten once, before the release body, the committed archive and the
    attached .txt are all made from it, so a reader can find each file it names.
    """
    if not report_file or not os.path.exists(report_file):
        return
    with open(report_file, "r", encoding="utf-8") as f:
        text = f.read()
    renamed = text
    for addon_file in addon_files:
        disk_name = os.path.basename(addon_file)
        asset_name = normalize_asset_name(
            disk_name, timestamp_10=timestamp_10, target_version=target_version
        )
        if asset_name == disk_name:
            continue
        # Not preceded by a name character: a name already published (with the
        # prefix in front) is left alone, so a second pass changes nothing.
        renamed = re.sub(
            r"(?<![\w.-])" + re.escape(disk_name), lambda _m: asset_name, renamed
        )
    if renamed != text:
        with open(report_file, "w", encoding="utf-8") as f:
            f.write(renamed)
        print(f"✅ Report now lists the zips by their published names")


def append_upload_info_to_readme(
    report_file, release_url, tag_name, addon_files, timestamp_10=None
):
    """Append upload information to the existing README report file"""
    if not report_file or not os.path.exists(report_file):
        print("⚠️ No existing README file found, skipping upload info append")
        return None

    # Append upload information to the existing report file
    with open(report_file, "a", encoding="utf-8") as f:
        f.write(f"\n\n{'=' * 80}\n")
        f.write(f"BonsaiPR Upload & Release Information\n")
        f.write(f"{'=' * 80}\n\n")
        f.write(f"## 🚀 Release Details\n\n")
        f.write(
            f"**Upload Date**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
        )
        f.write(f"**Release Tag**: {tag_name}\n")
        f.write(f"**GitHub Release**: {release_url}\n")
        f.write(f"**Release Type**: Pre-release (Alpha)\n\n")

        f.write(f"## 📦 Uploaded Assets\n\n")
        for addon_file in sorted(addon_files):
            filename = normalize_asset_name(
                os.path.basename(addon_file),
                timestamp_10=timestamp_10,
                target_version=parse_version_from_tag(tag_name),
            )
            size_mb = os.path.getsize(addon_file) / (1024 * 1024)
            f.write(f"- ✅ {filename} ({size_mb:.1f} MB)\n")

        f.write(f"\n## 🔗 Access Links\n\n")
        f.write(f"- 📥 [Download from GitHub Releases]({release_url})\n")
        f.write(
            f"- 🌐 [All Releases](https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases)\n\n"
        )

    print(f"✅ Appended upload information to: {os.path.basename(report_file)}")
    return report_file


def create_or_update_readme():
    """DEPRECATED: Use append_upload_info_to_readme() instead"""
    # Find the existing README file created by the build script (most recent one)
    readme_path = find_report_file()

    if not readme_path:
        print("⚠️ No existing README file found, creating new one")
        version, pyversion, current_date = get_version_info()
        readme_filename = (
            f"README-bonsaiPR_{pyversion}-{version}-alpha{current_date}.txt"
        )
        readme_path = os.path.join(get_reports_path(), readme_filename)
        file_exists = False
    else:
        file_exists = True

    # Check if the README file already exists
    file_exists = os.path.exists(readme_path) if readme_path else False

    with open(readme_path, "a" if file_exists else "w") as f:
        if file_exists:
            # Add separator and upload information to existing file
            f.write(f"\n\n{'=' * 80}\n")
            f.write(f"BonsaiPR Upload & Release Information\n")
            f.write(f"{'=' * 80}\n\n")
        else:
            # Create new file with header (this shouldn't happen if previous scripts run first)
            f.write(f"BonsaiPR Release Report\n")
            f.write(f"{'=' * 50}\n\n")

        # Get current release information
        tag_name = get_release_tag()
        built_addons_path = get_build_paths()
        addon_files = (
            glob.glob(os.path.join(built_addons_path, "*.zip"))
            if os.path.exists(built_addons_path)
            else []
        )

        f.write(f"## 🚀 Release Details\n\n")
        f.write(
            f"**Upload Date**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
        )
        f.write(f"**Release Tag**: {tag_name}\n")
        f.write(
            f"**GitHub Release**: https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tag/{tag_name}\n"
        )
        f.write(f"**Release Type**: Pre-release (Alpha)\n\n")

        f.write(f"## 📦 Released Assets\n\n")

        if addon_files:
            f.write(f"**Addon Files ({len(addon_files)} platforms)**:\n\n")
            for addon_file in sorted(addon_files):
                filename = os.path.basename(addon_file)
                filesize = os.path.getsize(addon_file)

                # Determine platform from filename
                if "windows" in filename.lower() or "win" in filename.lower():
                    platform_icon = "🪟"
                    platform_name = "Windows (x64)"
                elif "linux" in filename.lower():
                    platform_icon = "🐧"
                    platform_name = "Linux (x64)"
                elif "macosm1" in filename.lower() or "arm64" in filename.lower():
                    platform_icon = "🍎"
                    platform_name = "macOS (Apple Silicon)"
                elif "macos" in filename.lower():
                    platform_icon = "🍎"
                    platform_name = "macOS (Intel)"
                else:
                    platform_icon = "📦"
                    platform_name = "Unknown Platform"

                f.write(
                    f"- {platform_icon} **{platform_name}**: `{filename}` ({filesize:,} bytes)\n"
                )
        else:
            f.write("❌ No addon files found for release.\n")

        # Add report file information
        report_file = find_report_file()
        if report_file:
            report_filename = os.path.basename(report_file)
            report_filesize = os.path.getsize(report_file)
            f.write(f"\n**Documentation**:\n")
            f.write(
                f"- 📄 **Detailed Report**: `{report_filename}` ({report_filesize:,} bytes)\n"
            )

        f.write(f"\n## 🌐 Download Links\n\n")
        f.write(f"**Direct Downloads**:\n")
        f.write(
            f"- 🔗 [GitHub Releases Page](https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases)\n"
        )
        f.write(
            f"- 🔗 [Latest Release](https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tag/{tag_name})\n"
        )
        f.write(
            f"- 🔗 [Source Code Branch](https://github.com/{FORK_OWNER}/{FORK_REPO}/tree/{get_branch_name()})\n\n"
        )

        f.write(f"## 📊 Release Statistics\n\n")

        # Try to get some statistics from the report file
        if report_file and os.path.exists(report_file):
            try:
                with open(report_file, "r", encoding="utf-8") as rf:
                    report_content = rf.read()

                # Extract statistics from the report
                total_prs = 0
                successfully_merged = 0
                failed_to_merge = 0
                skipped_count = 0

                for line in report_content.split("\n"):
                    line = line.strip()
                    if line.startswith("- Total PRs processed:"):
                        total_prs = int(line.split(":")[1].strip())
                    elif line.startswith("- Successfully merged:"):
                        successfully_merged = int(line.split(":")[1].strip())
                    elif line.startswith("- Failed to merge:"):
                        failed_to_merge = int(line.split(":")[1].strip())
                    elif line.startswith("- Skipped (draft/repo issues):"):
                        skipped_count = int(line.split(":")[1].strip())

                if total_prs > 0:
                    success_rate = (
                        (successfully_merged / total_prs * 100) if total_prs > 0 else 0
                    )

                    # Calculate detailed breakdown to match the old format
                    base_conflicts = report_content.count("Conflict with base branch")
                    pr_conflicts = report_content.count(
                        "Conflict with other merged PRs"
                    )
                    merge_failures = (
                        report_content.count("Automatic merge failed")
                        + report_content.count("Unrelated histories")
                        + report_content.count("Git operation failed")
                    )
                    # Note: PR conflicts are now actually skipped, not failed, so they shouldn't count towards failed_to_merge
                    other_failures = failed_to_merge - base_conflicts - merge_failures

                    draft_count = report_content.count("DRAFT status")
                    deleted_count = report_content.count(
                        "Repository no longer accessible"
                    )
                    missing_info_count = report_content.count(
                        "Missing required PR information"
                    )
                    other_skipped = (
                        skipped_count
                        - pr_conflicts
                        - draft_count
                        - deleted_count
                        - missing_info_count
                    )

                    # Write statistics in the old detailed format
                    f.write(f"- **Total PRs Processed**: {total_prs}\n")
                    f.write(f"- **Successfully Merged**: {successfully_merged}\n")
                    f.write(
                        f"- **Failed to Merge (conflicts with base {SOURCE_BASE_BRANCH})**: {base_conflicts}\n"
                    )
                    f.write(
                        f"- **Skipped (conflicts with other PRs)**: {pr_conflicts}\n"
                    )

                    if merge_failures > 0:
                        f.write(
                            f"- **Failed to Merge (other issues)**: {merge_failures}\n"
                        )
                    if other_failures > 0:
                        f.write(f"- **Failed to Merge (unknown)**: {other_failures}\n")

                    f.write(
                        f"- **Skipped (draft/repo issues)**: {draft_count + deleted_count + missing_info_count + other_skipped}\n"
                    )
                    f.write(f"- **Success Rate**: {success_rate:.1f}%\n")
                else:
                    f.write("- Statistics not available from report file\n")

            except Exception as e:
                f.write(f"- Could not extract statistics: {e}\n")
        else:
            f.write("- No report file available for statistics\n")

        f.write(f"\n## 🔧 Developer Information\n\n")
        f.write(f"**For PR Authors and Contributors**:\n")
        f.write(f"- Test your PRs using the branch: `{get_branch_name()}`\n")
        f.write(f"- Download and test the appropriate addon for your platform\n")
        f.write(
            f"- Report issues at: https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/issues\n"
        )
        f.write(
            f"- Contribute to IfcOpenShell: https://github.com/{SOURCE_REPO_OWNER}/{SOURCE_REPO_NAME}\n\n"
        )

        f.write(f"## ⚠️ Important Notices\n\n")
        f.write(
            f"- **Alpha Release**: This is a development build with experimental features\n"
        )
        f.write(f"- **Community PRs**: Includes unreviewed community contributions\n")
        f.write(f"- **Use Carefully**: Not recommended for production environments\n")
        f.write(
            f"- **Backup First**: Always backup your Blender projects before testing\n"
        )
        f.write(
            f"- **Report Issues**: Help improve BonsaiPR by reporting bugs and issues\n\n"
        )

        f.write(f"## 📅 Next Release\n\n")
        f.write(
            f"- **Schedule**: Next automated build will be available next Sunday at 2 AM UTC\n"
        )
        f.write(f"- **Updates**: New PRs merged since this build will be included\n")
        f.write(
            f"- **Notifications**: Watch the repository for release notifications\n"
        )

    if file_exists:
        print(f"📄 Upload information appended to existing README: {readme_path}")
    else:
        print(f"📄 README with upload information created: {readme_path}")

    return readme_path


def format_pr_with_link(pr_line, pr_url, pr_branch=None, last_commit=None):
    """Convert a PR line to markdown with hyperlinked PR number"""
    # Extract PR number and title from line like "- **PR #123**: Title here"
    match = re.match(r"- \*\*PR #(\d+)\*\*:\s*(.+)", pr_line)
    if match and pr_url:
        pr_number = match.group(1)
        pr_title = match.group(2)
        branch_suffix = f" ({pr_branch})" if pr_branch else ""
        commit_suffix = f" [{last_commit['sha']}]({last_commit['url']})" if last_commit else ""
        return f"- [**PR #{pr_number}**{branch_suffix}]({pr_url}): {pr_title}{commit_suffix}"
    return pr_line  # Return original if can't parse or no URL


def generate_release_body(
    report_file_path, addon_files, timestamp_from_readme=None, tag_name=None
):
    """Generate release description from the report file and available addon files"""
    if not report_file_path or not os.path.exists(report_file_path):
        return "Weekly BonsaiPR build with latest PRs merged."

    try:
        with open(report_file_path, "r", encoding="utf-8") as f:
            content = f.read()

        lines = content.split("\n")
        # --- Parse new summary breakdown ---
        total_prs = successfully_merged = failed_to_merge = skipped_count = 0
        failed_conflict_with_base = failed_conflict_with_others = failed_unknown = 0
        applied_prs = []
        skipped_draft_prs = []
        skipped_conflict_prs = []
        failed_prs = []
        in_applied_section = False
        in_failed_section = False
        in_conflict_section = False
        in_skipped_section = False
        current_skip_reason = None
        merge_order = (
            "ascending"  # default; overridden if report contains "Merge Order:"
        )
        # The commit the PRs were merged onto. Mandatory in the manifest once a
        # profile can pin a base (RFC-001 §8.1): "#7798 merged" means different
        # things at bases a month apart, so an aggregate that cannot see this is
        # comparing things that are not comparable.
        base_commit = None

        for idx, line in enumerate(lines):
            line = line.strip()
            if line.startswith("Merge Order:"):
                # e.g. "Merge Order: ascending (lowest → highest PR#)"
                merge_order = line.split(":", 1)[1].strip().split("(")[0].strip()
            elif line.startswith("IfcOpenShell source commit:"):
                value = line.split(":", 1)[1].strip()
                base_commit = value if value and value != "unknown" else None
            elif line.startswith("- Total PRs processed:"):
                total_prs = int(line.split(":")[1].strip())
            elif line.startswith("- Successfully merged:"):
                successfully_merged = int(line.split(":")[1].strip())
            elif line.startswith("- Failed to merge:"):
                failed_to_merge = int(line.split(":")[1].strip())
            elif line.startswith("- Skipped (draft/repo issues):"):
                skipped_count = int(line.split(":")[1].strip())
            elif line.startswith(f"- Failed to Merge (conflicts with base {SOURCE_BASE_BRANCH}):"):
                failed_conflict_with_base = int(line.split(":")[1].strip())
            elif line.startswith("- Skipped (conflicts with other PRs):"):
                failed_conflict_with_others = int(line.split(":")[1].strip())
            elif line.startswith("- Failed to Merge (unknown):"):
                failed_unknown = int(line.split(":")[1].strip())
            elif line.startswith("## ✅ Successfully Merged PRs"):
                in_applied_section = True
                in_failed_section = False
                in_conflict_section = False
                in_skipped_section = False
            elif line.startswith("## ❌ Failed to Merge Against Base"):
                in_applied_section = False
                in_failed_section = True
                in_conflict_section = False
                in_skipped_section = False
            elif line.startswith("## 🔀 Conflict With Other PRs"):
                in_applied_section = False
                in_failed_section = False
                in_conflict_section = True
                in_skipped_section = False
            elif line.startswith("## ⚠️ Skipped PRs"):
                in_applied_section = False
                in_failed_section = False
                in_conflict_section = False
                in_skipped_section = True
            elif line.startswith("## "):
                in_applied_section = False
                in_failed_section = False
                in_conflict_section = False
                in_skipped_section = False

            # New report format uses markdown tables. Parse table rows as PR entries.
            # Example row:
            # | [#7802](url) | title | author | branch | [sha](url) | reason | ...
            if line.startswith("| [#"):
                # Skip header separator rows if any
                if set(line.replace("|", "").replace("-", "").replace(":", "").strip()) == set():
                    continue

                cells = [c.strip() for c in line.strip("|").split("|")]
                if len(cells) < 2:
                    continue

                pr_match = re.match(r"\[#(\d+)\]\(([^)]+)\)", cells[0])
                if not pr_match:
                    continue

                pr_number = pr_match.group(1)
                pr_url = pr_match.group(2)
                pr_title = cells[1]
                pr_author = cells[2].lstrip("@") if len(cells) > 2 and cells[2] else None
                pr_branch = cells[3] if len(cells) > 3 else None
                parsed_line = f"- **PR #{pr_number}**: {pr_title}"

                # Commit column differs by section
                commit_cell = None
                if in_applied_section and len(cells) > 5:
                    commit_cell = cells[5]
                elif (
                    in_failed_section or in_conflict_section or in_skipped_section
                ) and len(cells) > 4:
                    commit_cell = cells[4]

                last_commit = None
                if commit_cell:
                    commit_match = re.match(r"\[([0-9a-fA-F]+)\]\(([^)]+)\)", commit_cell)
                    if commit_match:
                        last_commit = {
                            "sha": commit_match.group(1),
                            "url": commit_match.group(2),
                        }

                if in_applied_section:
                    applied_prs.append(
                        {
                            "line": parsed_line,
                            "url": pr_url,
                            "author": pr_author,
                            "branch": pr_branch,
                            "last_commit": last_commit,
                        }
                    )
                    continue

                if in_failed_section:
                    # Table columns (Reason column removed; conflict-with-other-PRs
                    # now live in their own '## 🔀 Conflict With Other PRs' section):
                    # 0=PR 1=Title 2=Author 3=Branch 4=Last commit
                    # 5=First detected 6=Base commit 7=Broken by 8=Conflicting files
                    base_commit = None
                    if len(cells) > 6:
                        _bc_m = re.match(r"\[([0-9a-fA-F]+)\]", cells[6])
                        base_commit = _bc_m.group(1) if _bc_m else None
                    failed_prs.append(
                        {
                            "line": parsed_line,
                            "url": pr_url,
                            "author": pr_author,
                            "branch": pr_branch,
                            "reason": "Fails to merge against base (problem with PR itself)",
                            "first_detected": cells[5] if len(cells) > 5 else None,
                            "base_commit": base_commit,
                            "conflicting_files": [],
                            "breaking_commits": [],
                            # "Broken by" column is pre-rendered markdown in the report
                            "broken_by": cells[7] if len(cells) > 7 else None,
                            "last_commit": last_commit,
                        }
                    )
                    continue

                if in_conflict_section:
                    # Every row here is a PR that merges cleanly against base but
                    # conflicts with another PR already merged in this release.
                    skipped_conflict_prs.append(
                        {
                            "line": parsed_line,
                            "url": pr_url,
                            "author": pr_author,
                            "branch": pr_branch,
                            "last_commit": last_commit,
                        }
                    )
                    continue

                if in_skipped_section:
                    reason = cells[5] if len(cells) > 5 else None
                    entry = {
                        "line": parsed_line,
                        "url": pr_url,
                        "author": pr_author,
                        "branch": pr_branch,
                        "last_commit": last_commit,
                    }
                    if reason and "DRAFT status" in reason:
                        skipped_draft_prs.append(entry)
                    elif reason == "Merges cleanly against base (conflict with other PRs)":
                        skipped_conflict_prs.append(entry)
                    else:
                        failed_prs.append(
                            {
                                "line": parsed_line,
                                "url": pr_url,
                                "author": pr_author,
                                "branch": pr_branch,
                                "reason": reason,
                                "first_detected": None,
                                "base_commit": None,
                                "conflicting_files": [],
                                "breaking_commits": [],
                                "last_commit": last_commit,
                            }
                        )
                    continue

            # Collect PRs with URL extraction
            if line.startswith("- **PR #"):
                pr_url = None
                # Scan ahead to end of this PR's block (until next PR entry or section header)
                block_lines = []
                for j in range(idx + 1, len(lines)):
                    nl = lines[j].strip()
                    if nl.startswith("- **PR #") or nl.startswith("## "):
                        break
                    block_lines.append(nl)

                # Extract fields from block
                pr_author = None
                pr_branch = None
                last_commit_sha = None
                last_commit_url_parsed = None
                for bl in block_lines:
                    if bl.startswith("- URL:") or bl.startswith("  - URL:"):
                        pr_url = bl.split("URL:", 1)[1].strip()
                    elif bl.startswith("- Author:") or bl.startswith("  - Author:"):
                        pr_author = bl.split("Author:", 1)[1].strip().lstrip("@")
                    elif bl.startswith("- Branch:") or bl.startswith("  - Branch:"):
                        pr_branch = bl.split("Branch:", 1)[1].strip()
                    elif bl.startswith("- Last commit:") or bl.startswith("  - Last commit:"):
                        raw = bl.split("Last commit:", 1)[1].strip()
                        _m = re.match(r"\[([0-9a-f]+)\]\((.+?)\)", raw)
                        if _m:
                            last_commit_sha = _m.group(1)
                            last_commit_url_parsed = _m.group(2)

                if in_applied_section:
                    last_commit = (
                        {"sha": last_commit_sha, "url": last_commit_url_parsed}
                        if last_commit_sha and last_commit_url_parsed
                        else None
                    )
                    applied_prs.append({"line": line, "url": pr_url, "author": pr_author, "branch": pr_branch, "last_commit": last_commit})
                elif in_failed_section:
                    current_pr = {
                        "line": line,
                        "url": pr_url,
                        "author": pr_author,
                        "branch": pr_branch,
                        "reason": None,
                        "first_detected": None,
                        "base_commit": None,
                        "conflicting_files": [],
                        "breaking_commits": [],
                        "last_commit": {"sha": last_commit_sha, "url": last_commit_url_parsed} if last_commit_sha and last_commit_url_parsed else None,
                    }
                    in_conflicts = False
                    in_breaking = False
                    for bl in block_lines:
                        if bl.startswith("- Reason:") or bl.startswith("  - Reason:"):
                            current_pr["reason"] = bl.split("Reason:", 1)[1].strip()
                            in_conflicts = False
                            in_breaking = False
                        elif bl.startswith(
                            "- First detected failing:"
                        ) or bl.startswith("  - First detected failing:"):
                            current_pr["first_detected"] = bl.split(":", 1)[1].strip()
                            in_conflicts = False
                            in_breaking = False
                        elif bl.startswith(
                            "- Base commit at first detection:"
                        ) or bl.startswith("  - Base commit at first detection:"):
                            raw = bl.split("Base commit at first detection:", 1)[
                                1
                            ].strip()
                            # Strip markdown link syntax [text](url) → extract bare hash
                            import re as _re

                            _m = _re.match(r"\[([0-9a-f]+)\]", raw)
                            current_pr["base_commit"] = _m.group(1) if _m else raw
                            in_conflicts = False
                            in_breaking = False
                        elif bl.startswith("- Conflicting files:") or bl.startswith(
                            "  - Conflicting files:"
                        ):
                            in_conflicts = True
                            in_breaking = False
                        elif bl.startswith(
                            "- Recent upstream commits"
                        ) or bl.startswith("  - Recent upstream commits") or bl.startswith(
                            "- Possible breaking commits"
                        ) or bl.startswith("  - Possible breaking commits") or bl.startswith(
                            "- Broken by"
                        ) or bl.startswith("  - Broken by"):
                            in_conflicts = False
                            in_breaking = True
                        elif in_conflicts and bl.startswith("- "):
                            current_pr["conflicting_files"].append(bl[2:].strip())
                        elif in_breaking and bl.startswith("- "):
                            current_pr["breaking_commits"].append(bl[2:].strip())
                    # If reason matches conflict with other PRs, categorize as skipped_conflict_prs
                    if (
                        current_pr["reason"]
                        == "Merges cleanly against base (conflict with other PRs)"
                    ):
                        skipped_conflict_prs.append({"line": line, "url": pr_url, "author": pr_author, "branch": pr_branch, "last_commit": current_pr["last_commit"]})
                    else:
                        failed_prs.append(current_pr)
                elif in_skipped_section:
                    _lc = {"sha": last_commit_sha, "url": last_commit_url_parsed} if last_commit_sha and last_commit_url_parsed else None
                    current_pr = {"line": line, "url": pr_url, "author": pr_author, "branch": pr_branch, "reason": None, "last_commit": _lc}
                    for bl in block_lines:
                        if bl.startswith("- Reason:") or bl.startswith("  - Reason:"):
                            current_pr["reason"] = bl.split("Reason:", 1)[1].strip()
                            break
                    # Group skipped PRs
                    if current_pr["reason"] and "DRAFT status" in current_pr["reason"]:
                        skipped_draft_prs.append({"line": line, "url": pr_url, "author": pr_author, "branch": pr_branch, "last_commit": _lc})
                    elif (
                        current_pr["reason"]
                        == "Merges cleanly against base (conflict with other PRs)"
                    ):
                        skipped_conflict_prs.append({"line": line, "url": pr_url, "author": pr_author, "branch": pr_branch, "last_commit": _lc})
                    else:
                        failed_prs.append(current_pr)

        # Generate available downloads based on normalized asset names.
        target_version = parse_version_from_tag(tag_name)
        downloads_section = "## 📦 Available Downloads\n\n"
        for addon_file in addon_files:
            original_filename = os.path.basename(addon_file)
            renamed_filename = normalize_asset_name(
                original_filename,
                timestamp_10=timestamp_from_readme,
                target_version=target_version,
            )

            if "windows" in renamed_filename.lower():
                platform = "Windows (x64)"
            elif "linux" in renamed_filename.lower():
                platform = "Linux (x64)"
            elif (
                "macosm1" in renamed_filename.lower()
                or "arm64" in renamed_filename.lower()
            ):
                platform = "macOS (Apple Silicon)"
            elif "macos" in renamed_filename.lower():
                platform = "macOS (Intel)"
            else:
                platform = "Unknown Platform"

            # Create download link URL (will be filled after release is created)
            download_url = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/{tag_name}/{renamed_filename}"
            downloads_section += (
                f"- **{platform}**: [{renamed_filename}]({download_url})\n"
            )

        success_rate = (successfully_merged / total_prs * 100) if total_prs > 0 else 0

        # Build the merge-order banner (metadata lives in pr_state.ORDER_META)
        _meta = pr_state.order_meta(merge_order)
        order_emoji = _meta["emoji"]
        order_label = _meta["label"]
        companion_order = pr_state.companion_orders(
            merge_order, ["ascending", "descending", "by-updated"]
        )
        order_title = merge_order.replace("-", " ").title()
        merge_order_banner = (
            f"## {order_emoji} Merge Order: {order_title}\n\n"
            f"PRs were merged in **{order_label}**. "
            f"BonsaiPR produces **up to three releases per automation run** — ascending (lowest PR# first), "
            f"descending (highest PR# first), and by-updated (most recently updated PR first) — to maximise "
            f"the number of PRs that can be included. When two PRs conflict with each other "
            f"(but not with the base branch), only one order can include both; the other is "
            f"skipped and may appear in the companion **{companion_order}** release. "
            f"If a PR you need is listed under *\u201cSkipped \u2013 Conflict with other PRs\u201d* below, "
            f"check the companion release for that PR.\n\n"
        )

        # --- Per-order state snapshot + run-to-run delta --------------------
        # Keyed by merge order so we never diff ascending against by-updated
        # (that would be pure phantom churn). The delta summary is placed at the
        # TOP of the body so it survives even if the tables below get truncated.
        # See pr_state.py for the schema and diff semantics.
        delta_summary_section = ""
        try:
            order_suffix = _ORDER_SUFFIX.get(merge_order, "asc")
            state_path = os.path.join(REPORTS_DIR, f"state.{order_suffix}.json")
            events_path = os.path.join(REPORTS_DIR, f"events.{order_suffix}.jsonl")
            delta_path = os.path.join(REPORTS_DIR, f"delta.{order_suffix}.md")

            # Stage 0 owns the manifest — it is the only place that knows what was
            # actually built (which commit per PR, which base, which rivals). It
            # hands the rendered delta over here rather than this function
            # reconstructing a second snapshot by parsing its own report, which is
            # what used to produce two versions of one artefact that disagreed.
            #
            # The fallback below is the legacy path, kept for a stage 0 that
            # predates this: absence of the file means "nobody wrote it", not
            # "nothing changed" — stage 0 writes it even when the delta is empty.
            if os.path.exists(delta_path):
                with open(delta_path, "r", encoding="utf-8") as df:
                    delta_summary_section = df.read().strip()
                print(
                    f"📎 Using the manifest and delta written by stage 0 "
                    f"({os.path.basename(state_path)})"
                )
                raise _StageZeroOwnsManifest

            new_state = pr_state.build_state(
                applied_prs=applied_prs,
                failed_prs=failed_prs,
                skipped_conflict_prs=skipped_conflict_prs,
                skipped_draft_prs=skipped_draft_prs,
                merge_order=merge_order,
                base=SOURCE_BASE_BRANCH,
                base_commit=base_commit,
                total_prs=total_prs,
                # Stamp the release this snapshot describes, so the NEXT run's
                # report can link each "Merges under" order at the exact build
                # that contains the PR.
                release_tag=tag_name,
                release_url=(
                    f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tag/{tag_name}"
                    if tag_name
                    else None
                ),
            )

            # Stage 0 knows which PRs were built at a curator-validated commit
            # rather than at their current tip; the rendered report this function
            # parses does not carry it per-record, so it arrives by sidecar. Left
            # unapplied, every pinned PR would be recorded as built at a tip that
            # the build proved does not merge.
            pinned_path = os.path.join(REPORTS_DIR, f"pinned.{order_suffix}.json")
            if os.path.exists(pinned_path):
                try:
                    with open(pinned_path, "r", encoding="utf-8") as pf:
                        pinned_map = (json.load(pf) or {}).get("pinned") or {}
                    for num, built in pinned_map.items():
                        rec = new_state["prs"].get(str(num))
                        if not rec:
                            continue
                        rec["tip"] = rec.get("head")
                        rec["head"] = built[:7]
                        rec["pinned"] = True
                    if pinned_map:
                        print(
                            f"📌 Manifest marks {len(pinned_map)} PR(s) as built at a "
                            f"curator-validated commit"
                        )
                except (OSError, ValueError) as e:
                    print(f"⚠️  Could not apply pinned commits to the manifest: {e}")

            # Previous run's committed snapshot for THIS order (working-tree copy;
            # git history holds older ones). Absent on the very first run.
            prev_state = pr_state.load_state(state_path)
            if prev_state:
                delta = pr_state.compute_delta(
                    prev_state, new_state, strict_order=True
                )
                delta_summary_section = pr_state.render_delta_md(delta)
                pr_state.append_events(
                    events_path, pr_state.delta_to_events(delta)
                )

            # Overwrite the snapshot; the commit step turns git history into the
            # durable run-to-run diff record.
            pr_state.write_state(new_state, state_path)
        except _StageZeroOwnsManifest:
            pass
        except Exception as e:
            import traceback

            print(f"⚠️ Could not compute PR state delta: {e}")
            print(traceback.format_exc())

        # The curator's notes go after the per-build sections (people coming
        # back for an update want downloads and changes first), with a pointer
        # up here for anyone arriving for the first time.
        curator_notes = profile_release_notes()
        notes_pointer = (
            "_New here? The background, how to contribute, and how to make your own "
            "build are at the end of these notes._\n\n"
            if curator_notes
            else ""
        )

        # Generate markdown description
        release_body = f"""This is an automated build of BonsaiPR with the latest pull requests merged from the IfcOpenShell repository.

{notes_pointer}{merge_order_banner}{install_section()}{downloads_section}
## 📊 Build Statistics
- **Total PRs Processed**: {total_prs}
- **Successfully Merged**: {successfully_merged}
- **Skipped (draft PRs)**: {len(skipped_draft_prs)}
- **Skipped (conflict with other PRs)**: {len(skipped_conflict_prs)}
- **Failed PRs**: {len(failed_prs)}
- **Success Rate**: {success_rate:.1f}%

{delta_summary_section}"""

        # --- Helpers for rendering PR sections as markdown tables ---
        def _cell(value):
            """Escape a value for safe inclusion in a markdown table cell."""
            return str(value).replace("|", "\\|").replace("\n", " ").strip()

        def _pr_num_title(pr_line):
            _num_m = re.match(r"- \*\*PR #(\d+)\*\*", pr_line)
            _num = _num_m.group(1) if _num_m else "?"
            _title_m = re.match(r"- \*\*PR #\d+\*\*:\s*(.+)", pr_line)
            _title = _title_m.group(1) if _title_m else pr_line
            return _num, _title

        def _commit_cell(last_commit):
            if last_commit:
                return f"[{last_commit['sha']}]({last_commit['url']})"
            return ""

        def _author_cell(pr_dict):
            """Link the PR author to their profile without triggering a real @mention."""
            author = pr_dict.get("author")
            return f"[@{author}](https://github.com/{author})" if author else ""

        def _extract_author_login(raw_author):
            """Normalize author values from different report formats to a login."""
            if not raw_author:
                return None

            author = str(raw_author).strip()

            # Format: [@login](https://github.com/login)
            m = re.match(r"\[@([^\]]+)\]\([^\)]+\)", author)
            if m:
                return m.group(1).strip()

            # Format: @login
            if author.startswith("@"):
                author = author[1:]

            # Keep only the login part if extra text sneaks in
            author = author.split()[0].strip()
            return author or None

        def _broken_by_cell(pr):
            """Render the commit(s) a failed PR most likely broke on.

            The new report format already provides a pre-rendered markdown cell
            ("Broken by" column). For older block-style reports we fall back to
            the parsed ``breaking_commits`` list and link each hash ourselves.
            """
            raw = pr.get("broken_by")
            if raw:
                # Already a rendered, pipe-escaped markdown cell from the report.
                return raw.strip()
            rendered = []
            for bc in pr.get("breaking_commits") or []:
                parts = bc.split(None, 1)
                if len(parts) == 2:
                    commit_hash, rest = parts
                    commit_url = (
                        f"https://github.com/{SOURCE_REPO_OWNER}/"
                        f"{SOURCE_REPO_NAME}/commit/{commit_hash}"
                    )
                    rendered.append(f"[{commit_hash[:7]}]({commit_url}) {_cell(rest)}")
                else:
                    rendered.append(f"`{_cell(bc)}`")
            return "<br>".join(rendered)

        def _pr_table(pr_dicts):
            """Render a PR | Branch | Title | Author | Last commit table for simple sections."""
            if not pr_dicts:
                return "_None._\n"
            rows = "| PR | Branch | Title | Author | Last commit |\n"
            rows += "|----|--------|-------|--------|-------------|\n"
            for pr_dict in pr_dicts:
                _num, _title = _pr_num_title(pr_dict["line"])
                _pr_url = pr_dict.get("url") or ""
                _pr_link = f"[**#{_num}**]({_pr_url})" if _pr_url else f"**#{_num}**"
                rows += (
                    f"| {_pr_link} | {_cell(pr_dict.get('branch') or '')} | "
                    f"{_cell(_title)} | {_author_cell(pr_dict)} | "
                    f"{_commit_cell(pr_dict.get('last_commit'))} |\n"
                )
            return rows

        # The full per-PR tables (failed / skipped-conflict / skipped-draft /
        # merged) are no longer inlined — with 400+ PRs they blew past GitHub's
        # ~125k body limit. The full report is (a) committed to the repo as a
        # rendered, diffable markdown file and (b) still attached to the release
        # as the .txt asset. The body links the in-repo markdown as primary.
        readme_asset_name = os.path.basename(report_file_path)

        # (a) Write the report as committed markdown: reports/archive/<tag>.md.
        #     commit_reports.py commits reports/, so this lands on the reports
        #     branch shortly after publish. `content` is the raw report text.
        repo_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )
        md_repo_link = None
        if tag_name:
            try:
                archive_dir = os.path.join(REPORTS_DIR, "archive")
                os.makedirs(archive_dir, exist_ok=True)
                md_path = os.path.join(archive_dir, f"{tag_name}.md")
                with open(md_path, "w", encoding="utf-8") as mf:
                    mf.write(content)
                branch = _reports_publish_branch(repo_dir)
                rel = os.path.relpath(md_path, repo_dir).replace(os.sep, "/")
                md_url = (
                    f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/"
                    f"blob/{branch}/{rel}"
                )
                md_repo_link = f"[`{tag_name}.md`]({md_url})"
            except Exception as e:
                print(f"⚠️ Could not write markdown report archive: {e}")

        # (b) Direct link to the .txt asset attached to this release.
        if tag_name:
            asset_url = (
                f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/"
                f"releases/download/{tag_name}/{quote(readme_asset_name)}"
            )
            asset_link = f"[`{readme_asset_name}`]({asset_url})"
        else:
            asset_link = (
                f"the **{readme_asset_name}** file in this release's "
                f"**Assets** section"
            )

        if md_repo_link:
            report_link = (
                f"{md_repo_link} _(rendered in-repo; also attached to this "
                f"release as {asset_link})_"
            )
        else:
            report_link = asset_link

        release_body += (
            f"\n## 📄 Full per-PR breakdown\n\n"
            f"The complete per-PR tables — "
            f"**{len(failed_prs)}** failed, "
            f"**{len(skipped_conflict_prs)}** skipped (conflict with other PRs), "
            f"**{len(skipped_draft_prs)}** skipped (draft), and "
            f"**{len(applied_prs)}** successfully merged — "
            f"are in the full report: {report_link}.\n"
        )

        # Explicit contributor rollup from merged PRs.
        # GitHub's built-in Contributors widget can be confusing when tags/releases are mixed,
        # so keep a deterministic list in the generated release body.
        merged_contributors = sorted(
            {
                login
                for login in (
                    _extract_author_login(pr.get("author")) for pr in applied_prs
                )
                if login
            },
            key=str.lower,
        )

        release_body += f"\n## Contributors from Merged PRs ({len(merged_contributors)})\n\n"
        if merged_contributors:
            for login in merged_contributors:
                release_body += f"- [@{login}](https://github.com/{login})\n"
        else:
            release_body += "_None._\n"

        if curator_notes:
            release_body += f"\n---\n\n{curator_notes}\n"

        release_body += "\n"
        return release_body
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"Error reading report file: {e}")
        print(tb)
        return f"Weekly BonsaiPR build with latest PRs merged.\n\n**Error generating release body:**\n```\n{tb}\n```"


def cleanup_old_releases():
    """Delete old releases from GitHub, keeping only the last 30"""
    print("\n🧹 Checking for old releases to clean up...")

    try:
        # Get all releases from the repository (handle pagination)
        url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
        all_releases = []
        page = 1

        while True:
            params = {"per_page": 100, "page": page}
            response = requests.get(url, headers=github_headers(), params=params)

            if response.status_code != 200:
                print(f"⚠️ Could not fetch releases: {response.status_code}")
                return

            page_releases = response.json()
            if not page_releases:
                break

            all_releases.extend(page_releases)
            page += 1

            # Safety limit: don't fetch more than 200 releases
            if len(all_releases) >= 200:
                break

        # Filter for versioned releases (matching pattern vX.X.X-alphaYYMMDDHHMM)
        # Example tag: v0.8.5-alpha2601071435
        versioned_releases = []
        for release in all_releases:
            tag_name = release["tag_name"]
            # Match pattern: vX.X.X-alphaYYMMDDHHMM
            if VERSIONED_TAG_PATTERN.match(tag_name):
                versioned_releases.append(release)

        if len(versioned_releases) <= 30:
            print(
                f"✅ Found {len(versioned_releases)} releases (≤30), no cleanup needed"
            )
            return

        # Sort releases by created_at date (newest first)
        versioned_releases.sort(key=lambda x: x["created_at"], reverse=True)

        # Keep first 30 (newest), delete the rest
        releases_to_delete = versioned_releases[30:]

        print(f"📊 Found {len(versioned_releases)} releases, keeping last 30")
        print(f"🗑️  Deleting {len(releases_to_delete)} old releases...")

        deleted_count = 0
        for release in releases_to_delete:
            release_id = release["id"]
            tag_name = release["tag_name"]

            # Delete the release
            delete_url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/{release_id}"
            delete_response = requests.delete(delete_url, headers=github_headers())

            if delete_response.status_code == 204:
                # Also delete the associated tag
                tag_deleted = delete_remote_tag_ref(tag_name)

                deleted_count += 1
                print(
                    f"  ✓ Deleted release: {tag_name} (tag: {'✓' if tag_deleted else '✗'})"
                )
            else:
                print(
                    f"  ✗ Failed to delete release {tag_name}: {delete_response.status_code}"
                )

        print(
            f"✅ Cleanup complete: {deleted_count}/{len(releases_to_delete)} releases deleted"
        )

    except Exception as e:
        print(f"⚠️ Error during release cleanup: {e}")


def stamp_release_in_manifest(order_suffix, tag_name, release_url):
    """Record the release this run published in the run's manifest (state.<order>.json).

    Stage 0 writes the manifest, before any release exists; stage 2 used to build
    its own snapshot with the release in it, and stopped once stage 0 took the
    manifest over. Since then every full run published a release that its own
    manifest recorded as `"release": {"tag": null}` - and the next run's report
    and federation peers read that field to link a PR to the build containing it.
    Called only after the release exists, so the manifest never names one that
    failed to publish.
    """
    path = pr_state.order_state_path(REPORTS_DIR, order_suffix)
    state = pr_state.load_state(path)
    if not state:
        print(f"⚠️  No manifest at {path} to record release {tag_name} in")
        return False
    state["release"] = {"tag": tag_name, "url": release_url}
    pr_state.write_state(state, path)
    print(f"🧾 Recorded release {tag_name} in {os.path.basename(path)}")
    return True


def upload_to_falken10vdl():
    print("Starting upload to GitHub releases...")

    # Validate GitHub token
    if not GITHUB_TOKEN:
        print("❌ Error: GITHUB_TOKEN not found in environment variables")
        print("Please check your .env file and ensure GITHUB_TOKEN is set")
        return False

    # Get build paths
    built_addons_path = get_build_paths()

    # Check if the built addons directory exists
    if not os.path.exists(built_addons_path):
        print(
            f"Error: The built addons directory '{built_addons_path}' does not exist."
        )
        return False

    # Find addon files
    addon_files = glob.glob(os.path.join(built_addons_path, "*.zip"))
    if not addon_files:
        print(f"Error: No addon zip files found in '{built_addons_path}'")
        return False

    print(f"Found {len(addon_files)} addon files to upload:")
    for file in addon_files:
        print(f"  - {os.path.basename(file)}")

    # Find report file (only for generating release body, not for uploading)
    report_file = find_report_file()
    if report_file:
        print(
            f"Found report file: {os.path.basename(report_file)} (will be used for release description)"
        )
    else:
        print("Warning: No report file found")

    # Extract timestamp from README filename (e.g., README-bonsaiPR_py311-0.8.4-alpha2512142235.txt)
    timestamp_from_readme = None
    if report_file:
        import re

        readme_basename = os.path.basename(report_file)
        # Pattern: README-bonsaiPR_py311-VERSION-alphaYYMMDDHHMM.txt
        match = re.search(r"alpha(\d{10})", readme_basename)
        if match:
            timestamp_from_readme = match.group(1)
            print(f"Extracted timestamp from README: {timestamp_from_readme}")

    # Generate release information using timestamp from README
    tag_name = get_release_tag(timestamp_from_readme)
    # Read commit hash and branch name from README report file
    commit_hash = "unknown"
    branch_name = "unknown"
    merge_order = "ascending"
    if report_file and os.path.exists(report_file):
        with open(report_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("IfcOpenShell source commit:"):
                    commit_hash = line.split(":", 1)[1].strip()
                elif line.startswith("Branch:"):
                    branch_name = line.split(":", 1)[1].strip()
                elif line.startswith("Merge Order:"):
                    merge_order = line.split(":", 1)[1].strip().split("(")[0].strip()
                # Stop reading once we reach the first section header
                if line.startswith("## "):
                    break

    # Format commit hash as a short hash and link, using the short hash from the GitHub commit page if possible
    commit_url = (
        f"https://github.com/{SOURCE_REPO_OWNER}/{SOURCE_REPO_NAME}/commit/{commit_hash}"
        if commit_hash != "unknown"
        else None
    )
    short_hash = commit_hash[:7] if commit_hash not in (None, "unknown") else "unknown"
    # Try to fetch the short hash from the commit page if possible
    try:
        import requests

        if commit_url and commit_hash != "unknown":
            resp = requests.get(commit_url, timeout=10)
            if resp.ok:
                import re

                m = re.search(r"Commit ([0-9a-f]{7,})", resp.text)
                if m:
                    short_hash = m.group(1)
    except Exception:
        pass
    if commit_url and commit_hash != "unknown":
        commit_link = f"[`{short_hash}`]({commit_url})"
    else:
        commit_link = short_hash

    # Compose release name using the short hash of the latest commit on the branch used to create this release
    ts_full = (
        timestamp_from_readme
        if timestamp_from_readme
        else datetime.now().strftime("%y%m%d%H%M")
    )
    ts_short = ts_full[:6]  # YYMMDD only

    # Release naming should follow the Git tag version (single source of truth).
    version = parse_version_from_tag(tag_name) or "unknown"

    # Fetch the latest commit hash from the branch using the GitHub API
    branch_short_hash = "unknown"
    if branch_name != "unknown":
        api_url = f"https://api.github.com/repos/{FORK_OWNER}/{FORK_REPO}/commits/{branch_name}"
        try:
            resp = requests.get(api_url, headers=github_headers(), timeout=10)
            if resp.ok:
                data = resp.json()
                branch_commit_hash = data.get("sha", "unknown")
                branch_short_hash = (
                    branch_commit_hash[:7]
                    if branch_commit_hash not in (None, "unknown")
                    else "unknown"
                )
        except Exception as e:
            print(f"Warning: Could not fetch branch commit hash: {e}")

    order_suffix = pr_state.order_meta(merge_order)["suffix"]
    # The instance prefix also titles the release (e.g. "Frankenstein_BonsaiPR
    # v0.9.0-alpha261004-7c9cd3f [rec]"), as it names the zips and the branch.
    release_name = (
        f"{ASSET_PREFIX}BonsaiPR v{version}-alpha{ts_short}-{branch_short_hash} [{order_suffix}]"
    )

    # Build release body with source commit and branch information
    _hdr = pr_state.order_meta(merge_order)
    order_label_header = f"{merge_order} ({_hdr['short']})"
    release_body_header = (
        f"IfcOpenShell source commit (before PR merging): {commit_link}\n"
    )
    release_body_header += f"Merge order: {order_label_header}\n"

    if branch_name != "unknown":
        branch_url = f"https://github.com/{FORK_OWNER}/{FORK_REPO}/tree/{branch_name}"
        release_body_header += (
            f"Branch used to create this release: [{branch_name}]({branch_url})\n"
        )

    publish_names_in_report(
        report_file, addon_files, timestamp_from_readme, parse_version_from_tag(tag_name)
    )

    release_body = (
        release_body_header
        + "\n"
        + generate_release_body(
            report_file, addon_files, timestamp_from_readme, tag_name
        )
    )

    print(f"Creating GitHub release: {tag_name}")

    # Clean up any existing local tag to prevent conflicts
    cleanup_local_tag(tag_name)

    # Create the release
    release = create_github_release(tag_name, release_name, release_body)
    if not release:
        print("Failed to create GitHub release")
        # GitHub can create the tag before rejecting a release body.
        # Remove the just-created tag so failed runs don't accumulate stale refs.
        if delete_remote_tag_ref(tag_name):
            print(f"🧹 Removed orphan tag created by failed release: {tag_name}")
        cleanup_old_tags()
        return False

    release_id = release["id"]
    release_url = release["html_url"]
    print(f"✅ Successfully created release: {release_url}")
    stamp_release_in_manifest(order_suffix, tag_name, release_url)

    # Upload addon files with updated timestamp (YYMMDD -> YYMMDDHHMM from README)
    success_count = 0

    tag_version = parse_version_from_tag(tag_name)

    for addon_file in addon_files:
        original_name = os.path.basename(addon_file)
        asset_name = normalize_asset_name(
            original_name,
            timestamp_10=timestamp_from_readme,
            target_version=tag_version,
        )
        if asset_name != original_name:
            print(f"Renaming asset: {original_name} -> {asset_name}")
        elif not timestamp_from_readme:
            print(f"⚠️ No timestamp from README, using original: {asset_name}")
        else:
            print(f"⚠️ Could not normalize filename, using original: {asset_name}")

        if upload_asset_to_release(release_id, addon_file, asset_name):
            success_count += 1

    # REMOVED: Upload of original report file (redundant)
    # The complete README contains all the information

    # Append upload information to the existing README file
    readme_path = append_upload_info_to_readme(
        report_file, release_url, tag_name, addon_files, timestamp_from_readme
    )

    # Upload the complete README as an asset
    if readme_path and os.path.exists(readme_path):
        readme_asset_name = os.path.basename(readme_path)
        if upload_asset_to_release(release_id, readme_path, readme_asset_name):
            success_count += 1
            print(f"✅ Successfully uploaded complete README: {readme_asset_name}")

    # Update index.json with new release info
    try:
        from automation.scripts.update_index_json import update_index_json
    except ImportError:
        from update_index_json import update_index_json

    index_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../index.json")
    )
    # Use the actual asset names as uploaded to GitHub (renamed if needed)
    # Build a list of the actual uploaded file paths (with correct names)
    uploaded_files = []
    tag_version = parse_version_from_tag(tag_name)
    for addon_file in addon_files:
        original_name = os.path.basename(addon_file)
        asset_name = normalize_asset_name(
            original_name,
            timestamp_10=timestamp_from_readme,
            target_version=tag_version,
        )
        # The file on disk is still addon_file, but the asset on GitHub is asset_name.
        uploaded_files.append((addon_file, asset_name))

    # Call update_index_json with correct asset names
    # Patch update_index_json to accept (local_path, asset_name) tuples

    def update_index_json_with_asset_names(index_path, release_tag, uploaded_files):
        import json, hashlib, os, re

        if not os.path.exists(index_path):
            print(f"index.json not found at {index_path}")
            return False
        with open(index_path, "r", encoding="utf-8") as f:
            index = json.load(f)

        def get_platform(filename):
            if "linux-x64" in filename:
                return "linux-x64"
            elif "macos-x64" in filename:
                return "macos-x64"
            elif "macos-arm64" in filename:
                return "macos-arm64"
            elif "windows-x64" in filename:
                return "windows-x64"
            return None

        def get_pyversion(filename):
            m = re.search(r'_(py\d+)-', filename)
            return m.group(1) if m else "py311"

        # key: (platform, pyversion) -> file metadata
        file_info = {}
        for local_path, asset_name in uploaded_files:
            plat = get_platform(asset_name)
            pyver = get_pyversion(asset_name)
            if not plat:
                continue
            size = os.path.getsize(local_path)
            with open(local_path, "rb") as f:
                hashval = hashlib.sha256(f.read()).hexdigest()
            file_info[(plat, pyver)] = {
                "filename": asset_name,
                "size": size,
                "hash": hashval,
                "version": feed_version(local_path, asset_name),
            }
        def entry_pyver(entry):
            # python_versions (e.g. ["3.11"]) -> pyversion key (e.g. "py311")
            py_versions = entry.get("python_versions", ["3.11"])
            return "py" + py_versions[0].replace(".", "") if py_versions else "py311"

        def point_at(entry, key):
            entry["archive_url"] = (
                f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/download/{release_tag}/{file_info[key]['filename']}"
            )
            entry["archive_size"] = file_info[key]["size"]
            entry["archive_hash"] = f"sha256:{file_info[key]['hash']}"
            entry["version"] = file_info[key]["version"]

        # The feed describes THIS release. An entry for a target this release did
        # not build used to be left pointing at whichever older release last built
        # it: after v0.9.0 dropped Intel macOS, Intel Mac subscribers were still
        # offered an August v0.8.6 build of a different curation. Such entries are
        # now dropped, and a target with no entry yet gets one cloned from a
        # sibling of the same python version, so a target can also come back.
        # Nothing is dropped if nothing was uploaded: an empty release says
        # nothing about which targets exist.
        covered = set()
        kept = []
        for entry in index.get("data", []):
            plat_list = entry.get("platforms", [])
            if not plat_list:
                kept.append(entry)
                continue
            pyver = entry_pyver(entry)
            built = [p for p in plat_list if (p, pyver) in file_info]
            if not built and file_info:
                print(f"🗑️  Feed: dropping {pyver}/{','.join(plat_list)} (not built by {release_tag}; "
                      f"was {entry.get('archive_url', '').rsplit('/', 1)[-1] or '?'})")
                continue
            if file_info:
                entry["platforms"] = built
            if built:
                point_at(entry, (built[0], pyver))
                covered.update((p, pyver) for p in built)
            kept.append(entry)
        for key in sorted(set(file_info) - covered):
            plat, pyver = key
            sibling = next((e for e in kept if e.get("platforms") and entry_pyver(e) == pyver), None)
            if sibling is None:
                print(f"⚠️  Feed: no {pyver} entry to model {plat} on; not listed")
                continue
            entry = json.loads(json.dumps(sibling))
            entry["platforms"] = [plat]
            point_at(entry, key)
            kept.append(entry)
            print(f"➕ Feed: added {pyver}/{plat}")
        # The instance prefix names the extension in Blender's Get Extensions
        # list too ("Frankenstein_BonsaiPR"), as it names the zips and release.
        if ASSET_PREFIX:
            for entry in kept:
                name = entry.get("name") or "BonsaiPR"
                if not name.startswith(ASSET_PREFIX):
                    entry["name"] = ASSET_PREFIX + name
        index["data"] = kept
        with open(index_path, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2)
        print(f"index.json updated for release {release_tag}")
        return True

    update_index_json_with_asset_names(index_path, tag_name, uploaded_files)

    # --- Automatically commit and push updated index.json ---
    try:
        repo_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
        index_rel_path = os.path.relpath(index_path, repo_dir)
        to_stage = [index_rel_path]

        # RFC-001 §10: also publish the feed under the curation's own name, so a
        # subscriber picks a curation rather than picking whoever configured
        # theirs the way they wanted. The root index.json keeps working and keeps
        # its URL — existing subscribers are not moved.
        profile_name = os.getenv("BONSAIPR_PROFILE", "").strip()
        if profile_name:
            try:
                from update_index_json import write_profile_feed
            except ImportError:
                from automation.scripts.update_index_json import write_profile_feed
            feed = write_profile_feed(
                index_path, profile_name, owner=GITHUB_OWNER, repo=GITHUB_REPO,
                maintainer=bonsaipr_profile.load_profile(verbose=False).maintainer,
                name_prefix=ASSET_PREFIX,
            )
            if feed:
                to_stage.append(os.path.relpath(feed, repo_dir))

        # Stage index.json (and the curated feed, when there is one)
        subprocess.run(["git", "add"] + to_stage, cwd=repo_dir, check=True)
        # Commit with a standard message
        subprocess.run(
            ["git", "commit", "-m", f"Update index.json for release {tag_name}"],
            cwd=repo_dir,
            check=True,
        )
        # Push to the current branch (assumes main)
        subprocess.run(["git", "push"], cwd=repo_dir, check=True)
        print(f"✅ index.json committed and pushed to repository.")
    except Exception as e:
        print(f"⚠️ Could not commit/push index.json: {e}")

    # Update total files count (addon files + README only)
    total_files = len(addon_files) + 1  # +1 for README only
    print(f"\n🎉 Upload completed!")
    print(f"Successfully uploaded {success_count}/{total_files} files")
    print(f"Release URL: {release_url}")
    print(f"README updated and uploaded: {readme_path}")

    # Clean up old releases after successfully creating new one
    cleanup_old_releases()
    cleanup_old_tags()

    # Remove the local build directory to reclaim disk space now that
    # all artifacts have been uploaded to GitHub.
    build_base_dir = os.getenv(
        "BUILD_BASE_DIR", "/home/falken10vdl/bonsaiPRDevel/bonsaiPR-build"
    )
    if os.path.exists(build_base_dir):
        try:
            import shutil

            shutil.rmtree(build_base_dir)
            print(f"🧹 Removed build directory to free disk space: {build_base_dir}")
        except Exception as e:
            print(f"⚠️ Could not remove build directory {build_base_dir}: {e}")

    return success_count == total_files


def patch_existing_release(tag_name):
    """Regenerate and patch the body of an already-published release.

    Finds the matching README report, regenerates the release body with the
    current generate_release_body() logic, then PATCHes the release on GitHub.
    """
    print(f"🔧 Patching release body for tag: {tag_name}")

    # Locate the matching report file
    report_dir = get_reports_path()
    # Extract the timestamp portion from the tag  (e.g. v0.8.5-alpha2603101648 -> 2603101648)
    import re

    m = re.search(r"alpha(\d+)", tag_name)
    timestamp = m.group(1) if m else None

    report_file = None
    if timestamp:
        pattern = os.path.join(report_dir, f"README-bonsaiPR_*{timestamp}*.txt")
        matches = glob.glob(pattern)
        if matches:
            report_file = max(matches, key=os.path.getmtime)

    if not report_file:
        # Fall back: use the most recent report
        all_reports = sorted(
            glob.glob(os.path.join(report_dir, "README-bonsaiPR_*.txt")),
            key=os.path.getmtime,
            reverse=True,
        )
        if all_reports:
            report_file = all_reports[0]
            print(
                f"⚠️  No report matched tag timestamp, using most recent: {os.path.basename(report_file)}"
            )

    if not report_file:
        print("❌ No report file found. Cannot patch release.")
        return False

    print(f"📄 Using report: {os.path.basename(report_file)}")

    # Get existing release
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/tags/{tag_name}"
    resp = requests.get(url, headers=github_headers())
    if resp.status_code != 200:
        print(f"❌ Release not found for tag '{tag_name}': {resp.status_code}")
        return False

    release_data = resp.json()
    release_id = release_data["id"]
    release_name = release_data["name"]

    # Collect addon files from the release assets for the downloads section
    assets_url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/{release_id}/assets"
    assets_resp = requests.get(assets_url, headers=github_headers())
    addon_files = []
    if assets_resp.status_code == 200:
        addon_files = [
            a["name"] for a in assets_resp.json() if a["name"].endswith(".zip")
        ]

    new_body = generate_release_body(
        report_file, addon_files, timestamp_from_readme=timestamp, tag_name=tag_name
    )
    result = update_release_body(release_id, release_name, new_body)
    return result is not None


if __name__ == "__main__":
    # Support:  python3 02_upload_to_falken10vdl.py --patch-release v0.8.5-alpha2603101648
    if len(sys.argv) == 3 and sys.argv[1] == "--patch-release":
        tag = sys.argv[2]
        ok = patch_existing_release(tag)
        exit(0 if ok else 1)
    success = upload_to_falken10vdl()
    exit(0 if success else 1)

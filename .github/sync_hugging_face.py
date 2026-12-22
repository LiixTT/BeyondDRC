"""Publish the GitHub release tree while keeping the Hub's dataset metadata."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HUB = "https://huggingface.co"
DATASET = "datasets/LiixT/BeyondDRC"
MANAGED = ("README.md", "LICENSES", "assets", "tasks", "verifier")
HEADER = re.compile(rb"\A---[ \t]*\r?\n(.+?)^---[ \t]*\r?\n(?:[ \t]*\r?\n)*", re.S | re.M)


def authenticated_env():
    # Exchange the workflow identity for a short-lived, dataset-scoped token.
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    url += ("&" if "?" in url else "?") + urlencode({"audience": HUB})
    auth = {"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]}
    with urlopen(Request(url, headers=auth), timeout=30) as response:
        identity = json.load(response)["value"]
    exchange = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
        "subject_token": identity,
        "resource": DATASET,
    }
    request = Request(HUB + "/oauth/token", json.dumps(exchange).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=30) as response:
        token = json.load(response)["access_token"]
    print("::add-mask::" + token, flush=True)
    # Git and git-lfs share this in-memory helper. Never put a token in a URL.
    return dict(os.environ, HF_TOKEN=token, GIT_TERMINAL_PROMPT="0",
                GIT_LFS_SKIP_SMUDGE="1", GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="credential.https://huggingface.co.helper",
                GIT_CONFIG_VALUE_0="""!f() { if test "$1" = get; then
                    printf 'username=LiixT\\npassword=%s\\n' "$HF_TOKEN"
                fi; }; f""")


def sync_allowed(hf_token, github_token):
    info = Request(f"{HUB}/api/{DATASET}", headers={"Authorization": "Bearer " + hf_token})
    with urlopen(info, timeout=30) as response:
        private = json.load(response)["private"]
    if private is True:
        return True
    if private is not False:
        raise RuntimeError("Unknown Hugging Face visibility")

    # A manual rerun can have an old event payload. Check the current source.
    repo = Request("https://api.github.com/repos/LiixTT/BeyondDRC",
                   headers={"Authorization": "Bearer " + github_token})
    with urlopen(repo, timeout=30) as response:
        visibility = json.load(response)["visibility"]
    if visibility == "public":
        return True
    if visibility == "private":
        print("::warning::Sync paused: GitHub is private and Hugging Face is public.")
        return False
    raise RuntimeError("Unknown GitHub visibility")


def merge_card(hub, github):
    header = HEADER.match(hub)
    if not header or not header[1].strip():
        raise ValueError("Hub README must have a nonempty YAML header")
    source = HEADER.match(github)
    if source:
        github = github[source.end():]
    elif github.startswith((b"---\n", b"---\r\n")):
        raise ValueError("Incomplete GitHub README header")
    return header[0] + github


def git(directory, *args, env=None):
    return subprocess.check_output(["git", *args], cwd=directory, env=env)


def stage(source, destination):
    # Export tracked blobs only. Never mirror CI files or untracked runner files.
    tree = git(source, "ls-tree", "-rz", "HEAD", "--", *MANAGED)
    files = {}
    for record in tree.rstrip(b"\0").split(b"\0"):
        meta, path = record.split(b"\t", 1)
        mode, kind, oid = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"Unsupported file mode for {path!r}")
        files[os.fsdecode(path)] = (mode, oid)
    if ("tasks/dataset.toml" not in files
            or not any(p.endswith("/task.toml") for p in files)
            or not any(p.startswith("LICENSES/") for p in files)):
        raise ValueError("Incomplete source tree")

    readme = destination / "README.md"
    if readme.is_symlink():
        raise ValueError("Unexpected Hub README symlink")
    card = readme.read_bytes()
    git(destination, "rm", "-qr", "--ignore-unmatch", "--", *MANAGED)
    for name, (mode, oid) in files.items():
        data = (source / name).read_bytes()
        blob = b"blob %d\0" % len(data) + data
        if hashlib.sha1(blob).hexdigest().encode() != oid:
            raise ValueError(f"Working copy differs from Git for {name}")
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(merge_card(card, data) if name == "README.md" else data)
        path.chmod(int(mode, 8) & 0o777)
    git(destination, "add", "--force", "--", *MANAGED)
    print(f"Checked {len(files)} source files.")


def sync(source, destination, env, github_token):
    if not sync_allowed(env["HF_TOKEN"], github_token):
        return
    git(source, "clone", "--quiet", "--depth=1", "--branch=main", "--single-branch",
        "--no-tags", f"{HUB}/{DATASET}", str(destination), env=env)
    git(destination, "lfs", "install", "--local")
    stage(source, destination)
    if not git(destination, "diff", "--cached", "--name-only"):
        git(destination, "push", "--dry-run", "--no-verify", "origin", "HEAD:refs/heads/main", env=env)
        print("Dataset is already up to date.")
        return
    revision = git(source, "rev-parse", "HEAD").decode().strip()
    git(destination, "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", f"Sync BeyondDRC from GitHub {revision}")
    # Visibility may have changed during checkout and staging.
    if not sync_allowed(env["HF_TOKEN"], github_token):
        return
    # A concurrent card edit must cause a conflict, never a forced overwrite.
    git(destination, "push", "origin", "HEAD:refs/heads/main", env=env)
    print(f"Synced GitHub commit {revision}.")


if __name__ == "__main__":
    github_token = os.environ.pop("GH_TOKEN")
    with tempfile.TemporaryDirectory() as directory:
        sync(Path.cwd(), Path(directory) / "dataset", authenticated_env(), github_token)

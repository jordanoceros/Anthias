"""Prepare an isolated candidate. Never run upstream code with repository secrets."""
import datetime as dt
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = Path(os.environ["STATE"])
C = STATE / "candidate"
UP = "Screenly/Anthias"
PIN = ".balena/monthly/image-pin"
TEMPLATE = "docker-compose.balena.yml.tmpl"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def git(*args):
    return subprocess.check_output(["git", "-C", C, *args], text=True).strip()


def gh(path):
    return json.loads(subprocess.check_output(["gh", "api", "repos/" + path]))


def emit(msg):
    print(msg)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
        print(msg, file=stream)


def choose(rows, current):
    parse = lambda v: tuple(map(int, v.split(".")))
    valid = [r["tag_name"][1:] for r in rows
             if not r["draft"] and not r["prerelease"]
             and re.fullmatch(r"v[0-9]{4}\.(0[1-9]|1[0-2])\.0", r["tag_name"])
             and parse(r["tag_name"][1:]) > parse(current)]
    return max(valid, key=parse, default=None)


def merge(version, sha, old, current):
    subprocess.run(["git", "clone", "--local", "--no-hardlinks", str(ROOT), str(C)], check=True)
    git("remote", "set-url", "origin", "https://github.com/jordanoceros/Anthias.git")
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    require(git("rev-parse", "HEAD") == os.environ["GITHUB_SHA"], "Unexpected checkout")
    git("fetch", "--no-tags", "https://github.com/Screenly/Anthias.git", "refs/tags/v" + version)
    require(git("rev-parse", "FETCH_HEAD^{commit}") == sha, "Tag changed")
    git("merge-base", "--is-ancestor", old, sha)
    require(tomllib.loads(git("show", sha + ":pyproject.toml"))["project"]["version"] == version,
            "Release metadata mismatch")
    # Changes to the runtime layout or startup contract require an operator.
    require(not git("diff", "--name-only", old, sha, "--", TEMPLATE, "bin/deploy_to_balena.sh",
                    "bin/render_balena_yml.sh"), "Review upstream balena deployment changes")
    result = subprocess.run(["git", "-C", C, "merge", "--no-commit", "--no-ff", sha])
    require((C / ".git/MERGE_HEAD").exists() and result.returncode in (0, 1), "Merge failed")
    git("restore", "--source=HEAD", "--staged", "--worktree", "--",
        ".github", ".balena", "tools/anthias_update.py", "balena.yml", "bin/deploy_to_balena.sh")
    require(not git("diff", "--name-only", "--diff-filter=U"), "Resolve upstream conflicts manually")
    p = C / TEMPLATE
    source = p.read_text()
    require(source.count(".pre-upgrade-" + current) == 1 and "src.backup(copy)" in source,
            "Missing recovery hook")
    p.write_text(source.replace(".pre-upgrade-" + current, ".pre-upgrade-" + version))
    (C / PIN).write_text("--short-hash " + sha[:7] + "\n")
    git("add", PIN, TEMPLATE)
    git("commit", "-m", "Monthly Anthias v" + version + " with staged balena deployment")
    return git("rev-parse", "HEAD")


def main():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    old = re.fullmatch(r"--short-hash ([a-f0-9]{7,40})", (ROOT / PIN).read_text().strip())[1]
    head = gh("jordanoceros/Anthias/commits/master")["sha"]
    require(head == os.environ["GITHUB_SHA"], "Stale run")
    target = choose(gh(UP + "/releases?per_page=100"), current)
    check = os.environ["MODE"] == "check"
    emit(f"### Anthias {current} • " + ("access test" if check else "monthly maintenance"))
    if not target:
        emit("No newer stable monthly milestone. No deployment.")
        if not check:
            return
    else:
        emit(f"Eligible milestone [v{target}](https://github.com/{UP}/releases/tag/v{target}).")
    if not check:
        now = dt.datetime.now()
        require(now.weekday() == 4 and now.day <= 7 and now.hour == 6, "Outside the maintenance window")
        rev = gh(UP + "/commits/v" + target)["sha"]
        require(re.fullmatch("[a-f0-9]{40}", rev), "Unexpected upstream SHA")
        head = merge(target, rev, old, current)
        old = rev[:7]
    plan = dict(current=current, version=current if check else target, image=old, head=head)
    (STATE / "plan.json").write_text(json.dumps(plan))
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print("run=yes", file=out)
        if not check:
            print("deploy=yes", file=out)


if __name__ == "__main__":
    main()

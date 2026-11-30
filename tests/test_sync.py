"""End-to-end behaviour of one clone, against real git repos and the real git-sync
(tests/fixtures/git-sync) in tmp_path."""

import hashlib
import re
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from conftest import GIT_SYNC, FakeRunner, commit, fake_token, git, remote_head

from syncghrepo import save, sync
from syncghrepo.run import Git, Result

WIP = f"wip/{datetime.now().astimezone().strftime('%Y%m%d')}-{save.host_tag()}"
# Anything that could lose work or rewrite published history. None of it may ever run.
FORBIDDEN = ("reset", "clean", "checkout", "restore", "stash drop", "stash pop", "stash clear")


def assert_safe(runner: FakeRunner) -> None:
    for cmd in runner.git_commands():
        assert not cmd.startswith(FORBIDDEN), cmd
        assert "--force" not in cmd and " -f " not in f" {cmd} ", cmd


def apply(clone, runner=None, **kw):
    runner = runner or FakeRunner()
    kw.setdefault("can_push", True)
    kw.setdefault("git_sync", str(GIT_SYNC))
    return sync.process(runner, clone, dry_run=False, **kw), runner


def plan(clone, runner=None, **kw):
    kw.setdefault("can_push", True)
    kw.setdefault("git_sync", str(GIT_SYNC))
    return sync.process(runner or FakeRunner(), clone, dry_run=True, **kw)


def head(repo, ref="HEAD"):
    return git(repo, "rev-parse", ref)


def config(repo, key):
    try:
        return git(repo, "config", "--get", key)
    except Exception:
        return None


def git_in(repo):
    return Git(FakeRunner(), repo)


def cmds(result):
    return [a["cmd"] for a in result["actions"]]


def feature(clone, name="feat"):
    git(clone, "switch", "-q", "-c", name)
    git(clone, "push", "-q", "-u", "origin", name)


def test_clean_clone_is_not_touched(origin, clone):
    result, runner = apply(clone)
    assert result["status"] == "up-to-date"
    assert cmds(result) == ["git fetch --prune"]
    assert runner.git_sync_calls() == []
    assert config(clone, "branch.main.sync") is None


def test_default_branch_behind_is_fast_forwarded_without_git_sync(origin, clone):
    new = origin.advance()
    result, runner = apply(clone)
    assert result["status"] == "updated"
    assert head(clone) == new
    assert "git merge --ff-only origin/main" in cmds(result)
    assert runner.git_sync_calls() == []
    assert config(clone, "branch.main.sync") is None


def test_work_on_main_moves_to_wip_branch_and_git_sync_pushes_it(origin, clone):
    (clone / "a.txt").write_text("edited\n")
    (clone / "new.txt").write_text("new\n")
    main_before = head(clone)

    result, runner = apply(clone)

    assert re.fullmatch(r"wip/\d{8}-[a-z0-9-]+", WIP)
    assert result["status"] == "updated", result["actions"]
    assert cmds(result) == [
        "git fetch --prune",
        "git-sync -s -n check",
        f"git switch -c {WIP}",
        f"git push -u origin HEAD:refs/heads/{WIP}",
        f"git config --bool branch.{WIP}.sync true",
        f"git config --bool branch.{WIP}.syncNewFiles true",
        "git-sync",
    ]
    assert result["saved"] == {"branch": WIP, "files": ["a.txt", "new.txt"],
                               "commit": git(clone, "rev-parse", "--short", "HEAD")}  # fmt: skip
    assert git(clone, "branch", "--show-current") == WIP
    assert head(clone, "main") == main_before == remote_head(origin, "main")
    assert remote_head(origin, WIP) == head(clone)
    assert git(clone, "status", "--porcelain") == ""
    assert git(clone, "log", "-1", "--format=%s").startswith("changes from ")  # git-sync's
    assert config(clone, "branch.main.sync") is None  # never opted in
    assert result["git_sync"]["code"] == 0
    assert_safe(runner)


def test_second_wip_branch_the_same_day_gets_a_suffix(origin, clone):
    (clone / "a.txt").write_text("first\n")
    apply(clone)
    git(clone, "switch", "-q", "main")
    (clone / "a.txt").write_text("second\n")
    result, _ = apply(clone)
    assert result["saved"]["branch"] == f"{WIP}-2"


def test_a_wip_branch_whose_name_is_taken_on_origin_is_renamed_then_pushed(origin, clone):
    # Left by an earlier run: the clone moved to wip/..., but another clone of the
    # repo had pushed that name first, so its push -u is rejected on every run.
    git(origin.seed, "switch", "-q", "-c", WIP)
    theirs = commit(origin.seed, "theirs.txt", "other clone\n")
    git(origin.seed, "push", "-q", "origin", WIP)
    git(clone, "fetch", "-q")
    git(clone, "switch", "-q", "-c", WIP, "main")  # no upstream
    (clone / "mine.txt").write_text("mine\n")

    result, _ = apply(clone)

    assert result["status"] == "updated", result["actions"]
    assert result["branch"] == f"{WIP}-2"
    assert remote_head(origin, f"{WIP}-2") == head(clone)
    assert remote_head(origin, WIP) == theirs  # never overwritten
    assert "mine.txt" in git(clone, "show", "--name-only", "--format=", "HEAD").split()


def test_main_fast_forwards_while_work_moves_to_wip(origin, clone):
    (clone / "a.txt").write_text("edited\n")
    new = origin.advance()
    result, _ = apply(clone)
    assert head(clone, "main") == new
    assert "git fetch . origin/main:main" in cmds(result)


def test_feature_branch_is_opted_in_and_synced(origin, clone):
    feature(clone)
    (clone / "f.txt").write_text("more\n")
    result, runner = apply(clone)
    assert result["status"] == "updated"
    assert remote_head(origin, "feat") == head(clone)
    assert config(clone, "branch.feat.sync") == "true"
    assert config(clone, "branch.feat.syncNewFiles") == "true"
    assert "switch" not in runner.git_subcommands()


def test_local_only_branch_gets_a_remote_branch_then_git_sync(origin, clone):
    git(clone, "switch", "-q", "-c", "idea")
    commit(clone, "i.txt", "idea\n")
    (clone / "more.txt").write_text("more\n")
    result, _ = apply(clone)
    assert "git push -u origin HEAD:refs/heads/idea" in cmds(result)
    assert remote_head(origin, "idea") == head(clone)
    assert result["status"] == "updated"


def test_secret_hit_skips_the_whole_clone(origin, clone, monkeypatch):
    monkeypatch.setattr(save, "MAX_FILE_BYTES", 1000)
    (clone / ".gitignore").write_text("*.log\n")
    (clone / "debug.log").write_text("ignored\n")
    (clone / ".env").write_text("TOKEN=x\n")
    (clone / ".env.example").write_text("TOKEN=x\n")
    (clone / "config.py").write_text("TOKEN = '" + fake_token() + "'\n")
    (clone / "big.bin").write_bytes(b"0" * 2000)
    (clone / "ok.py").write_text("print('hi')\n")
    (clone / "server.pem").write_text("cert\n")
    git(clone, "add", "server.pem")  # staged by hand: still a hit
    origin.advance()  # upstream moved, but the clone must not be touched at all
    before = head(clone)

    result, runner = apply(clone)

    held = {h["path"]: h["reason"] for h in result["held_back"]}
    assert set(held) == {".env", "config.py", "big.bin", "server.pem"}  # not debug.log
    assert held["config.py"] == "contains a secret-looking string"
    assert fake_token() not in str(result)
    assert result["status"] == "held-back" and "clone skipped" in result["note"]
    assert result["saved"] is None and result["actions"] == []
    assert head(clone) == before
    assert runner.git_sync_calls() == []
    assert not {"commit", "add", "fetch", "pull", "push", "switch"} & set(runner.git_subcommands())
    assert_safe(runner)


def test_secrets_in_commits_on_no_remote_are_never_pushed(origin, clone):
    git(clone, "switch", "-q", "-c", "experiment")  # local only: syncghrepo would push it
    commit(clone, ".env", "API_KEY=x\n")
    commit(clone, "settings.py", "TOKEN = '" + fake_token() + "'\n")
    commit(clone, "settings.py", "TOKEN = None\n")  # removed again, but still in history
    commit(clone, "ok.py", "print('hi')\n")
    (clone / "notes.txt").write_text("uncommitted\n")

    result, runner = apply(clone)

    held = {h["path"]: h["reason"] for h in result["held_back"]}
    assert set(held) == {".env", "settings.py"}, result["actions"]
    assert "secret-looking string" in held["settings.py"]
    assert fake_token() not in str(result)
    assert result["status"] == "held-back" and "not pushed" in result["note"]
    assert remote_head(origin, "experiment") is None
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []
    assert git(clone, "status", "--porcelain") == "?? notes.txt"
    assert_safe(runner)


def test_secrets_added_in_a_merge_commit_are_never_pushed(origin, clone):
    """git log shows no diff for a merge commit unless asked: a file that only the merge
    commit adds is checked too."""
    git(clone, "switch", "-q", "-c", "side")
    commit(clone, "s.txt", "side\n")
    git(clone, "switch", "-q", "-c", "experiment", "main")  # local only: it would be pushed
    commit(clone, "e.txt", "experiment\n")
    git(clone, "merge", "-q", "--no-ff", "--no-commit", "side")
    (clone / ".env").write_text("API_KEY=x\n")
    git(clone, "add", ".env")
    git(clone, "commit", "-q", "-m", "merge side")
    (clone / "notes.txt").write_text("uncommitted\n")

    result, runner = apply(clone)

    assert [h["path"] for h in result["held_back"]] == [".env"], result["actions"]
    assert result["status"] == "held-back" and "not pushed" in result["note"]
    assert remote_head(origin, "experiment") is None
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []


def test_files_a_merge_brings_in_from_a_remote_are_not_checked_again(origin, clone):
    origin.advance("fixture.db", "public test data\n")  # already on GitHub
    git(clone, "switch", "-q", "-c", "experiment")
    commit(clone, "e.txt", "experiment\n")
    git(clone, "fetch", "-q")
    git(clone, "merge", "-q", "--no-ff", "-m", "merge main", "origin/main")
    (clone / "notes.txt").write_text("work\n")

    result, _ = apply(clone)

    assert result["status"] == "updated" and result["held_back"] == [], result["actions"]
    assert remote_head(origin, "experiment") == head(clone)


def test_secrets_in_local_default_branch_commits_do_not_leave_on_a_wip_branch(origin, clone):
    commit(clone, "deploy.cfg", "token = " + fake_token() + "\n")
    (clone / "notes.txt").write_text("uncommitted\n")
    result, runner = apply(clone)
    assert [h["path"] for h in result["held_back"]] == ["deploy.cfg"]
    assert result["status"] == "held-back"
    assert git(clone, "branch", "--show-current") == "main"
    assert git(origin.bare, "for-each-ref", "refs/heads/wip") == ""
    assert "push" not in runner.git_subcommands()


def test_commits_already_on_a_remote_are_not_checked_again(origin, clone):
    feature(clone)
    commit(clone, "fixture.db", "pushed earlier\n")
    git(clone, "push", "-q")
    commit(clone, "ok.py", "print('hi')\n")
    result, _ = apply(clone)
    assert result["status"] == "updated" and result["held_back"] == []
    assert remote_head(origin, "feat") == head(clone)


@pytest.mark.parametrize("during", ["fetch", "push"])
def test_secrets_that_appear_during_the_run_are_never_committed(origin, clone, during):
    git(clone, "switch", "-q", "-c", "idea")  # local only, so it is pushed with -u first
    commit(clone, "i.txt", "idea\n")
    (clone / "notes.txt").write_text("work\n")

    def write_secrets(cmd):  # e.g. a dev server or agent writing in the clone meanwhile
        if during in cmd:
            (clone / ".env").write_text("API_KEY=x\n")
            (clone / "app.db").write_text("data\n")

    result, runner = apply(clone, FakeRunner(git_hook=write_secrets))

    assert result["status"] == "held-back", result["actions"]
    assert {h["path"] for h in result["held_back"]} == {".env", "app.db"}
    assert result["saved"] is None
    assert [] not in runner.git_sync_calls()  # git-sync itself never ran
    assert git(clone, "status", "--porcelain").splitlines() == ["?? .env", "?? app.db",
                                                                "?? notes.txt"]  # fmt: skip
    assert not (remote_head(origin, "idea") and git(origin.bare, "ls-tree", "idea", ".env"))


def test_secret_in_a_never_pushed_commit_is_not_published(origin, clone):
    # The same check as for uncommitted files, before git push -u publishes the
    # branch's commits for the first time.
    git(clone, "switch", "-q", "-c", "try-local")
    commit(clone, "ok.py", "print('hi')\n")
    commit(clone, "config.py", "TOKEN = '" + fake_token() + "'\n")
    git(clone, "rm", "-q", "config.py")  # removed again, but still in a commit
    git(clone, "commit", "-q", "-m", "remove it")
    (clone / "more.txt").write_text("more\n")

    planned = plan(clone)
    result, runner = apply(clone)

    for report in (planned, result):
        assert report["status"] == "held-back", report["actions"]
        (held,) = report["held_back"]
        assert held["path"] == "config.py"
        assert held["reason"].startswith("contains a secret-looking string, in unpushed commit ")
    assert fake_token() not in str(result)
    assert remote_head(origin, "try-local") is None
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []
    assert config(clone, "branch.try-local.sync") is None


def test_secret_in_a_local_commit_on_main_is_not_carried_to_a_wip_branch(origin, clone):
    commit(clone, "deploy.pem", "not really a key\n")  # local commit, never pushed
    (clone / "a.txt").write_text("small edit\n")  # work on main moves to wip/ ...

    result, runner = apply(clone)

    assert result["status"] == "held-back", result["actions"]
    assert [h["path"] for h in result["held_back"]] == ["deploy.pem"]
    assert result["held_back"][0]["reason"].startswith("secret-looking file name, in unpushed")
    assert git(clone, "branch", "--show-current") == "main"
    assert remote_head(origin, WIP) is None
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []


def test_unpushed_scan_checks_names_sizes_and_only_unpushed_commits(origin, clone, monkeypatch):
    monkeypatch.setattr(save, "MAX_FILE_BYTES", 100)
    commit(clone, "fixture.pem", "already on the remote\n")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "switch", "-q", "-c", "x")
    commit(clone, "notes.txt", "same bytes\n")
    commit(clone, ".env", "same bytes\n")  # same blob as notes.txt: still a name hit
    commit(clone, "big.bin", "0" * 200)
    commit(clone, "fixture.pem", "changed in an unpushed commit\n")

    held = save.unpushed_held_back(Git(FakeRunner(), clone))

    assert {h["path"]: h["reason"].split(",")[0] for h in held} == {
        ".env": "secret-looking file name",
        "big.bin": "larger than 0 MB",
        "fixture.pem": "secret-looking file name",
    }


def test_secret_added_in_a_merge_commit_is_not_published(origin, clone):
    # A merge commit's own changes (a conflict resolution, an "evil merge") are
    # published by git push -u like those of any other commit.
    git(clone, "switch", "-q", "-c", "side")
    commit(clone, "side.txt", "side work\n")
    git(clone, "switch", "-q", "-c", "local-only", "main")
    commit(clone, "ok.py", "print('hi')\n")
    git(clone, "merge", "-q", "--no-commit", "side")
    (clone / "config.py").write_text("TOKEN = '" + fake_token() + "'\n")
    git(clone, "add", "config.py")
    git(clone, "commit", "-q", "-m", "merge side")
    (clone / "more.txt").write_text("more\n")

    planned = plan(clone)
    result, runner = apply(clone)

    for report in (planned, result):
        assert report["status"] == "held-back", report["actions"]
        (held,) = report["held_back"]
        assert held["path"] == "config.py"
        assert held["reason"].startswith("contains a secret-looking string, in unpushed commit ")
    assert fake_token() not in str(result)
    assert remote_head(origin, "local-only") is None
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []


def test_unpushed_scan_sees_merge_resolutions_and_type_changes(origin, clone):
    (clone / "settings.py").symlink_to("a.txt")
    git(clone, "add", "settings.py")
    git(clone, "commit", "-q", "-m", "link")
    git(clone, "push", "-q", "origin", "main")  # a published symlink: no content
    git(clone, "switch", "-q", "-c", "side")
    commit(clone, "c.txt", "side\n")
    git(clone, "switch", "-q", "-c", "x", "main")
    (clone / "settings.py").unlink()  # symlink -> regular file: a type change (T)
    commit(clone, "settings.py", "TOKEN = '" + fake_token() + "'\n")
    commit(clone, "c.txt", "mine\n")
    git(clone, "merge", "-q", "--no-commit", "-s", "ours", "side")
    (clone / "c.txt").write_text("resolved " + fake_token() + "\n")  # in neither parent
    (clone / ".env").write_text("added by the merge\n")
    git(clone, "add", "c.txt", ".env")
    git(clone, "commit", "-q", "-m", "merge side")

    held = save.unpushed_held_back(Git(FakeRunner(), clone))

    assert {h["path"]: h["reason"].split(",")[0] for h in held} == {
        ".env": "secret-looking file name",
        "c.txt": "contains a secret-looking string",
        "settings.py": "contains a secret-looking string",
    }


def test_new_files_are_saved_when_git_status_hides_untracked_files(origin, clone):
    feature(clone)
    git(clone, "config", "status.showUntrackedFiles", "no")  # common in big repos
    (clone / "notes.md").write_text("new notes\n")

    result, _ = apply(clone)

    assert result["status"] == "updated", result["actions"]
    assert result["saved"]["files"] == ["notes.md"]
    assert "notes.md" in git(origin.bare, "ls-tree", "--name-only", "feat").split()
    assert git(clone, "status", "--porcelain", "--untracked-files=all") == ""


def test_hidden_untracked_files_are_still_counted(origin, clone):
    feature(clone)
    git(clone, "config", "status.showUntrackedFiles", "no")
    (clone / "notes.md").write_text("new notes\n")
    result, _ = apply(clone, can_push=False)  # left as is: must still need attention
    assert result["untracked"] == 1


def test_ignored_files_are_never_committed(origin, clone):
    feature(clone)
    (clone / ".gitignore").write_text("*.log\n")
    (clone / "debug.log").write_text("ignored\n")
    (clone / ".env.example").write_text("TOKEN=x\n")
    (clone / "ok.py").write_text("print('hi')\n")
    result, _ = apply(clone)
    committed = git(clone, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(committed) == [".env.example", ".gitignore", "ok.py"]
    assert result["status"] == "updated"
    assert (clone / "debug.log").exists()


@pytest.mark.parametrize("branch", ["main", "feat"])
@pytest.mark.parametrize("diff_failed", [False, True])
def test_ignored_local_files_are_never_overwritten_by_an_update(origin, clone, branch, diff_failed):
    """git treats ignored files as expendable: a fast-forward or rebase that brings in a
    file at an ignored path would silently replace the only local copy."""
    commit(clone, ".gitignore", "settings.local.json\n")
    git(clone, "push", "-q", "origin", "main")
    if branch == "feat":
        feature(clone)
        commit(clone, "mine.txt", "local commit to push\n")
    (clone / "settings.local.json").write_text('{"my": "only copy"}\n')
    git(origin.seed, "fetch", "-q")
    git(origin.seed, "switch", "-q", "-C", branch, f"origin/{branch}")
    (origin.seed / "settings.local.json").write_text('{"template": true}\n')
    git(origin.seed, "add", "-f", "settings.local.json")
    git(origin.seed, "commit", "-q", "-m", "add a template")
    git(origin.seed, "push", "-q", "origin", branch)
    before = head(clone)

    def fail_incoming_diff(cmd):
        if diff_failed and "diff" in cmd and "--diff-filter=A" in cmd:
            return Result(124, "", "git diff timed out")
        return None

    result, runner = apply(clone, FakeRunner(git_hook=fail_incoming_diff))

    assert (clone / "settings.local.json").read_text() == '{"my": "only copy"}\n'
    assert head(clone) == before
    if diff_failed:
        assert result["status"] == "error"
        assert "git diff timed out" in result["note"]
    else:
        assert any("settings.local.json" in a["note"] for a in result["actions"])
    assert [] not in runner.git_sync_calls()
    assert_safe(runner)


def test_ignored_files_in_the_way_of_new_folders_and_files_are_found(origin, clone):
    commit(clone, ".gitignore", "conf\ncache\nfree\n")
    git(clone, "push", "-q", "origin", "main")
    (clone / "conf").write_text("precious\n")  # upstream adds conf/x.json: a folder here
    (clone / "cache").mkdir()
    (clone / "cache" / "a").write_text("inside\n")  # upstream adds a file named cache
    (clone / "free").mkdir()  # upstream adds free/new.txt: no file is replaced
    git(origin.seed, "pull", "-q")
    for name in ("conf/x.json", "cache", "free/new.txt"):
        (origin.seed / name).parent.mkdir(exist_ok=True)
        (origin.seed / name).write_text("{}\n")
        git(origin.seed, "add", "-f", name)
    git(origin.seed, "commit", "-q", "-m", "track them")
    git(origin.seed, "push", "-q")
    git(clone, "fetch", "-q")
    assert save.overwritten_ignored(git_in(clone), clone, "origin/main") == (
        ["cache/a", "conf"],
        None,
    )


def test_an_identical_ignored_file_does_not_block_the_update(origin, clone):
    commit(clone, ".gitignore", "gen.json\n")
    git(clone, "push", "-q", "origin", "main")
    (clone / "gen.json").write_text("{}\n")
    git(origin.seed, "fetch", "-q")
    git(origin.seed, "switch", "-q", "-C", "main", "origin/main")
    (origin.seed / "gen.json").write_text("{}\n")
    git(origin.seed, "add", "-f", "gen.json")
    git(origin.seed, "commit", "-q", "-m", "track gen.json")
    git(origin.seed, "push", "-q", "origin", "main")
    result, _ = apply(clone)
    assert result["status"] == "updated" and head(clone) == remote_head(origin, "main")


def test_too_many_files_is_not_auto_saved(origin, clone, monkeypatch):
    monkeypatch.setattr(save, "MAX_FILES", 2)
    for n in range(3):
        (clone / f"f{n}.txt").write_text("x\n")
    result, runner = apply(clone)
    assert result["status"] == "held-back"
    assert "over 2" in result["save_skipped"]
    assert runner.git_sync_calls() == []


def test_git_sync_refusal_is_reported_and_nothing_changes(origin, clone):
    feature(clone)
    (clone / "staged.txt").write_text("staged\n")
    git(clone, "add", "staged.txt")  # git-sync refuses staged changes
    before = head(clone)

    result, runner = apply(clone)

    assert result["status"] == "error"
    assert "handle manually" in result["note"]
    assert runner.git_sync_calls() == [["-s", "-n", "check"]]
    assert head(clone) == before
    assert config(clone, "branch.feat.sync") is None
    assert result["git_sync"]["code"] == 1


@pytest.mark.parametrize("branch", ["idea", "main"])
def test_git_sync_check_runs_first_for_a_branch_with_no_remote(origin, clone, branch):
    """idea is local only; main has lost its upstream config. Both would be pushed (main
    via a wip/ branch) before git-sync ran, so its read-only check must come first."""
    if branch == "main":
        git(clone, "branch", "--unset-upstream")
    else:
        git(clone, "switch", "-q", "-c", branch)
    commit(clone, "i.txt", "idea\n")
    (clone / "staged.txt").write_text("staged\n")
    git(clone, "add", "staged.txt")  # git-sync refuses staged changes
    refs = git(clone, "for-each-ref")

    result, runner = apply(clone)

    assert result["status"] == "error" and "handle manually" in result["note"]
    assert runner.git_sync_calls() == [["-s", "-n", "check"]]
    assert git(clone, "branch", "--show-current") == branch
    assert git(clone, "for-each-ref") == refs  # nothing pushed, no wip/ branch
    assert git(origin.bare, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert "branch.idea" not in git(clone, "config", "--list")
    assert_safe(runner)


@pytest.mark.parametrize("where", ["local-only branch", "default branch without upstream"])
def test_git_sync_refusal_without_a_remote_changes_nothing(origin, clone, where):
    # git-sync's check needs branch.<b>.remote; without one it must still run first,
    # before the branch is pushed, switched to wip/ or opted in.
    if where == "local-only branch":
        git(clone, "switch", "-q", "-c", "feat")
    else:
        git(clone, "branch", "--unset-upstream")
    branch = git(clone, "branch", "--show-current")
    (clone / "a.txt").write_text("staged\n")
    git(clone, "add", "a.txt")  # git-sync refuses staged changes
    (clone / "b.txt").write_text("untracked\n")
    remote_before = git(origin.bare, "for-each-ref", "--format=%(refname) %(objectname)")
    config_before = git(clone, "config", "--list", "--local")

    planned = plan(clone)
    result, runner = apply(clone)

    for report in (planned, result):
        assert report["status"] == "error", report["actions"]
        assert "handle manually" in report["note"]
        assert cmds(report)[-1] == "git-sync -s -n check"
    assert runner.git_sync_calls() == [["-s", "-n", "check"]]
    assert git(origin.bare, "for-each-ref", "--format=%(refname) %(objectname)") == remote_before
    assert git(clone, "config", "--list", "--local") == config_before
    assert git(clone, "branch", "--show-current") == branch


def diverge(origin, clone, files_upstream: dict, files_mine: dict):
    """Put Ben's clone on a pushed feature branch, then change both sides."""
    feature(clone)
    for name, text in files_upstream.items():
        origin.advance(name, text, branch="feat")
    for name, text in files_mine.items():
        commit(clone, name, text)
    git(clone, "fetch", "-q")


def test_trivial_conflicts_are_resolved_then_pushed(origin, clone):
    commit(clone, "uv.lock", "lock base\n")
    commit(clone, "style.py", "x = 1\ny = 2\n")
    git(clone, "push", "-q", "origin", "main")
    diverge(origin, clone, {"uv.lock": "lock upstream\n", "style.py": "x = 1   \ny = 2\n"},
            {"uv.lock": "lock mine\n"})  # fmt: skip
    (clone / "style.py").write_bytes(b"x = 1\r\ny = 2\n")
    (clone / "feature.py").write_text("feature = True\n")
    git(clone, "add", "style.py", "feature.py")
    git(clone, "commit", "-q", "-m", "feature plus line endings")
    mine_before = head(clone)
    regenerated = []

    def uv_lock(cmd, cwd):
        regenerated.append(cwd)
        (clone / "uv.lock").write_text("lock regenerated\n")
        return Result(0)

    result, runner = apply(clone, FakeRunner(tools={("uv", "lock"): uv_lock}))

    assert result["status"] == "updated", result["actions"]
    assert {r["path"]: r["how"] for r in result["resolved"]} == {
        "uv.lock": "lockfile",
        "style.py": "whitespace",
    }
    assert regenerated == [str(clone)]
    assert (clone / "uv.lock").read_text() == "lock regenerated\n"
    assert (clone / "style.py").read_bytes() == b"x = 1\r\ny = 2\n"  # mine kept
    assert (clone / "feature.py").exists()
    assert git(clone, "merge-base", "--is-ancestor", "origin/feat", "HEAD") == ""
    assert remote_head(origin, "feat") == head(clone)  # git-sync reran and pushed
    assert len(runner.git_sync_calls()) == 3  # check, sync (stopped), sync (push)
    (backup,) = result["backup_refs"]
    assert re.fullmatch(r"refs/syncghrepo/backup/\d{8}T\d{6}", backup)
    assert head(clone, backup) == mine_before
    assert_safe(runner)


@pytest.mark.parametrize("meanwhile", ["secrets", "merge"])
def test_git_sync_rerun_gets_the_same_last_look(origin, clone, meanwhile):
    """After the auto-resolved rebase, git-sync runs again: it commits (git add -A) and
    pushes. Files written during git-sync's fetch and rebase or the lockfile
    regeneration, or a merge someone started, stop it like before the first run."""
    commit(clone, "uv.lock", "lock base\n")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "branch", "other")
    git(clone, "switch", "-q", "other")
    commit(clone, "o.txt", "other\n")
    git(clone, "switch", "-q", "main")
    diverge(origin, clone, {"uv.lock": "lock upstream\n"}, {"uv.lock": "lock mine\n"})
    (clone / "notes.txt").write_text("work\n")  # committed by git-sync's first run
    remote_before = remote_head(origin, "feat")

    def uv_lock(cmd, cwd):
        (clone / "uv.lock").write_text("lock regenerated\n")
        if meanwhile == "secrets":  # e.g. a dev server or agent writing in the clone
            (clone / ".env").write_text("API_KEY=x\n")
            (clone / "app.db").write_text("data\n")
        return Result(0)

    class MergeStartsAfterTheRebase(FakeRunner):  # someone starts one as it finishes
        def __call__(self, cmd, cwd=None, env=None):
            result = super().__call__(cmd, cwd, env)
            if meanwhile == "merge" and cmd[0] == "git" and cmd[-2:] == ["rebase", "--continue"]:
                git(clone, "merge", "-q", "--no-ff", "--no-commit", "other")
            return result

    result, runner = apply(clone, MergeStartsAfterTheRebase(tools={("uv", "lock"): uv_lock}))

    assert len(runner.git_sync_calls()) == 2, result["actions"]  # check, sync; no rerun
    assert remote_head(origin, "feat") == remote_before  # nothing pushed
    assert git(clone, "merge-base", "--is-ancestor", "origin/feat", "HEAD") == ""  # rebased
    assert result["saved"]["files"] == ["notes.txt"]
    assert result["saved"]["commit"] == git(clone, "rev-parse", "--short", "HEAD")
    if meanwhile == "secrets":
        assert result["status"] == "held-back" and "not pushed" in result["note"]
        assert {h["path"] for h in result["held_back"]} == {".env", "app.db"}
        assert git(clone, "status", "--porcelain").splitlines() == ["?? .env", "?? app.db"]
    else:
        assert result["status"] == "skipped" and result["busy"] == "merge"
        assert (clone / ".git" / "MERGE_HEAD").exists()  # that merge is left alone
    assert_safe(runner)


def test_real_conflict_is_aborted_and_nothing_is_lost(origin, clone):
    diverge(origin, clone, {"a.txt": "upstream edit\n"}, {"a.txt": "my edit\n"})
    (clone / "notes.txt").write_text("uncommitted\n")
    remote_before = remote_head(origin, "feat")

    result, runner = apply(clone)

    assert result["status"] == "conflict"
    assert [c["path"] for c in result["conflicts"]] == ["a.txt"]
    assert not (clone / ".git" / "rebase-merge").exists()  # git-sync left it; we aborted
    (backup,) = result["backup_refs"]
    # The backup holds HEAD plus the uncommitted file, i.e. exactly what git-sync committed.
    assert head(clone, f"{backup}^{{tree}}") == head(clone, "HEAD^{tree}")
    assert (clone / "a.txt").read_text() == "my edit\n"
    assert "notes.txt" in git(clone, "show", "--name-only", "--format=", "HEAD")
    assert result["saved"]["commit"] == git(clone, "rev-parse", "--short", "HEAD")
    assert remote_head(origin, "feat") == remote_before  # nothing pushed over upstream
    assert "rebase --abort" in runner.git_commands()
    assert_safe(runner)

    again, _ = apply(clone)  # still conflicted: the same backup is reused, not duplicated
    assert again["backup_refs"] == [backup]
    assert git(clone, "for-each-ref", "refs/syncghrepo").count("\n") == 0


def test_failed_rebase_abort_is_an_error_not_nothing_lost(origin, clone):
    diverge(origin, clone, {"a.txt": "upstream edit\n"}, {"a.txt": "my edit\n"})

    def lock_index(cmd):  # e.g. an editor's git process holds the index lock
        if "rebase" in cmd and "--abort" in cmd:
            (clone / ".git" / "index.lock").write_text("")

    result, _ = apply(clone, FakeRunner(git_hook=lock_index))

    assert result["busy"] == "rebase"  # git rebase --abort failed: still mid-rebase
    assert result["status"] == "error"
    assert "still in progress" in result["note"] and "nothing lost" not in result["note"]
    (abort,) = [a for a in result["actions"] if a["cmd"] == "git rebase --abort"]
    assert abort["ok"] is False and "back as it was" not in abort["note"]
    (backup,) = result["backup_refs"]
    assert backup in result["note"]


class RebaseStartsInsideGitSync(FakeRunner):
    """git-sync is about to run when someone starts a rebase: the race git-sync's exit 2
    (unsafe state, nothing done) reports."""

    def __init__(self, start):
        super().__init__()
        self.start = start

    def __call__(self, cmd, cwd=None, env=None):
        if Path(cmd[0]).name == "git-sync" and len(cmd) == 1:
            self.start()
        return super().__call__(cmd, cwd, env)


@pytest.mark.parametrize("when", ["before git-sync", "inside git-sync"])
def test_someone_elses_rebase_is_never_taken_over(origin, clone, when):
    """A rebase syncghrepo did not start is left exactly as it is: never aborted or
    continued, and the person's conflict resolution in progress is kept."""
    git(clone, "switch", "-q", "-c", "other")
    commit(clone, "a.txt", "other side\n")
    git(clone, "switch", "-q", "main")
    feature(clone)
    commit(clone, "a.txt", "feat side\n")  # a local commit to push: git-sync will run

    def start_rebase():
        rebase = subprocess.run(["git", "rebase", "other"], cwd=clone, capture_output=True)
        assert rebase.returncode != 0  # stops on the conflict in a.txt
        (clone / "a.txt").write_text("my careful manual resolution\n")

    def hook(cmd):
        if "branch.feat.syncNewFiles" in cmd and "--get" not in cmd:  # after the check
            start_rebase()

    runner = (
        FakeRunner(git_hook=hook) if when == "before git-sync" else RebaseStartsInsideGitSync(
            start_rebase)
    )  # fmt: skip
    result, _ = apply(clone, runner)

    assert (clone / "a.txt").read_text() == "my careful manual resolution\n"
    assert (clone / ".git" / "rebase-merge").is_dir()  # still that person's rebase
    assert not {"git rebase --abort", "git rebase --continue"} & set(cmds(result))
    assert result["status"] in ("skipped", "error") and "nothing lost" not in result["note"]
    assert result["conflicts"] == [] and result["busy"] == "rebase"


def test_rejected_push_is_reported_never_forced(origin, clone):
    feature(clone)
    hook = origin.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected by test >&2\nexit 1\n")
    hook.chmod(0o755)
    (clone / "w.txt").write_text("work\n")

    result, runner = apply(clone)

    assert result["status"] == "error"
    assert result["git_sync"]["code"] == 3
    assert remote_head(origin, "feat") != head(clone)
    assert_safe(runner)


def test_dry_run_writes_nothing_and_shows_the_plan(origin, clone):
    commit(clone, "uv.lock", "base\n")
    git(clone, "push", "-q", "origin", "main")
    diverge(origin, clone, {"uv.lock": "upstream\n", "a.txt": "theirs\n"}, {})
    (clone / "uv.lock").write_text("mine\n")
    (clone / "a.txt").write_text("ours\n")

    def fingerprint():
        files = sorted(p for p in (clone / ".git").rglob("*") if p.is_file())
        digest = hashlib.sha256()
        for path in files:
            if path.name != "index":  # git may refresh index stat data on reads
                digest.update(str(path).encode() + path.read_bytes())
        return digest.hexdigest(), git(clone, "status", "--porcelain"), len(files)

    before = fingerprint()
    runner = FakeRunner()
    result = plan(clone, runner, fork="me/proj")

    assert fingerprint() == before
    assert result["status"] == "conflict"
    assert cmds(result) == [
        "gh repo sync me/proj",
        "git-sync -s -n check",
        "git config --bool branch.feat.sync true",
        "git config --bool branch.feat.syncNewFiles true",
        "git update-ref refs/syncghrepo/backup/<ts> <HEAD + 2 uncommitted file(s)>",
        "git-sync",
    ]
    note = result["actions"][-1]["note"]
    assert note.startswith("commit 2 file(s), rebase onto 2 new commit(s), push")
    assert "would stop on conflicts in a.txt" in note
    assert {r["path"]: r["how"] for r in result["resolved"]} == {"uv.lock": "lockfile"}
    assert runner.git_sync_calls() == [["-s", "-n", "check"]]  # read-only mode only
    assert not {"fetch", "pull", "push", "commit", "rebase", "switch"} & set(
        runner.git_subcommands()
    )
    assert not any(c[0] == "gh" for c in runner.calls)


def test_dry_run_on_main_plans_wip_branch(origin, clone):
    (clone / "a.txt").write_text("edited\n")
    result = plan(clone)
    assert cmds(result) == [
        "git-sync -s -n check",
        f"git switch -c {WIP}",
        f"git push -u origin HEAD:refs/heads/{WIP}",
        f"git config --bool branch.{WIP}.sync true",
        f"git config --bool branch.{WIP}.syncNewFiles true",
        "git-sync",
    ]
    assert result["actions"][-1]["note"] == "commit 1 file(s), push"
    assert result["status"] == "would-update"
    assert git(clone, "branch", "--show-current") == "main"


def test_dry_run_secret_skip(origin, clone):
    (clone / ".env").write_text("TOKEN=x\n")
    (clone / "a.txt").write_text("edited\n")
    result = plan(clone)
    assert result["status"] == "held-back"
    assert [h["path"] for h in result["held_back"]] == [".env"]
    assert result["actions"] == []


def test_dry_run_fetch_sees_new_upstream_commits(origin, clone):
    origin.advance()
    assert plan(clone)["status"] == "up-to-date"
    fresh = plan(clone, fetch=True)
    assert fresh["status"] == "would-update"
    assert cmds(fresh) == ["git fetch --prune", "git merge --ff-only origin/main"]


def test_commits_on_main_are_never_pushed(origin, clone):
    commit(clone, "local.txt", "on main\n")
    before = remote_head(origin, "main")
    result, runner = apply(clone)
    assert remote_head(origin, "main") == before
    assert "push" not in runner.git_subcommands() and runner.git_sync_calls() == []
    assert any("not pushed" in a["note"] for a in result["actions"])


def test_githubs_default_branch_is_protected_without_origin_head(origin, clone):
    git(origin.seed, "push", "-q", "origin", "main:develop")
    git(clone, "fetch", "-q")
    git(clone, "switch", "-q", "develop")
    git(clone, "remote", "set-head", "origin", "-d")  # e.g. git init + git remote add
    (clone / "a.txt").write_text("half-done\n")
    before = remote_head(origin, "develop")
    result, _ = apply(clone, default_branch="develop")
    assert result["status"] == "updated", result["actions"]
    assert remote_head(origin, "develop") == before
    assert result["saved"]["branch"] == WIP and config(clone, "branch.develop.sync") is None


def test_deleted_upstream_is_not_recreated(origin, clone):
    feature(clone, "merged")
    git(origin.bare, "branch", "-D", "merged")
    (clone / "late.txt").write_text("late\n")
    result, runner = apply(clone)
    assert remote_head(origin, "merged") is None
    assert runner.git_sync_calls() == []
    assert any("deleted" in a["note"] for a in result["actions"])
    assert (clone / "late.txt").exists()


def test_no_push_access_leaves_work_alone(origin, clone):
    feature(clone)
    (clone / "x.txt").write_text("x\n")
    result, runner = apply(clone, can_push=False)
    assert runner.git_sync_calls() == []
    assert "push" not in runner.git_subcommands()
    assert any("no known push access" in a["note"] for a in result["actions"])
    assert git(clone, "status", "--porcelain") == "?? x.txt"


def test_missing_git_sync_is_an_error(origin, clone):
    feature(clone)
    (clone / "x.txt").write_text("x\n")
    result, _ = apply(clone, git_sync=None)
    assert result["status"] == "error" and "git-sync not found" in result["note"]


def test_fork_is_synced_with_gh(origin, clone):
    def gh_sync(cmd):
        origin.advance("upstream.txt", "from parent\n")
        return Result(0, "", "✓ Synced")

    runner = FakeRunner({("repo", "sync"): gh_sync})
    result, _ = apply(clone, runner, fork="benpshore/proj")
    assert ["gh", "repo", "sync", "benpshore/proj"] in runner.calls
    assert (clone / "upstream.txt").exists()
    assert result["status"] == "updated"


def test_empty_repo_is_skipped(tmp_path):
    repo = tmp_path / "empty"
    git(tmp_path, "init", "-q", str(repo))
    (repo / "x.txt").write_text("x\n")
    result, runner = apply(repo)
    assert result["status"] == "skipped" and "no commits yet" in result["note"]
    assert runner.git_sync_calls() == []


@pytest.mark.parametrize("state", ["detached", "merge"])
def test_busy_or_detached_clones_are_left_alone(origin, clone, state):
    (clone / "a.txt").write_text("edit\n")
    if state == "detached":
        git(clone, "checkout", "-q", "--detach")
    else:
        (clone / ".git" / "MERGE_HEAD").write_text(head(clone) + "\n")
    result, runner = apply(clone)
    assert result["status"] == "skipped"
    assert runner.git_sync_calls() == []
    assert (clone / "a.txt").read_text() == "edit\n"


# Which changed_paths() status calls fail (1: secret check, 2: file limit after the
# fetch), and the untracked file that must not reach the remote. The submodule scan's
# porcelain=v2 status is left alone.
@pytest.mark.parametrize(("fail", "name"), [({1, 2}, ".env"), ({1}, ".env"), ({2}, "x.txt")])
def test_failed_change_list_skips_the_clone(origin, clone, fail, name):
    """If git status cannot list the changed files (before or after the fetch), the
    secret check and the file limit cannot run: the clone is an error and nothing is
    committed or pushed."""
    feature(clone)
    commit(clone, "c.txt", "local\n")
    (clone / name).write_text("X=1\n")
    before = remote_head(origin, "feat")
    local_before = git(clone, "rev-parse", "HEAD")
    calls = []

    def status_fails(cmd):
        if "status" in cmd and "--porcelain=v1" in cmd and "--untracked-files=all" in cmd:
            calls.append(cmd)
            if len(calls) in fail:
                return Result(124, "", "git timed out after 120s")
        return None

    result, runner = apply(clone, FakeRunner(git_hook=status_fails))
    assert result["status"] == "error" and "git status failed" in result["note"]
    assert result["actions"][-1]["ok"] is False
    assert "git status failed" in result["actions"][-1]["note"]
    assert runner.git_sync_calls() == []
    assert git(clone, "rev-parse", "HEAD") == local_before
    assert ("fetch" in runner.git_subcommands()) == (1 not in fail)
    assert remote_head(origin, "feat") == before
    assert name not in git(origin.bare, "ls-tree", "--name-only", "feat")
    assert_safe(runner)


def test_failed_submodule_scan_skips_the_clone(origin, clone):
    """If only the submodule scan's git status fails, a moved submodule could not be
    held back: the clone is an error and nothing is committed or pushed."""
    feature(clone)
    commit(clone, "c.txt", "local\n")
    (clone / "x.txt").write_text("x\n")
    before = remote_head(origin, "feat")
    local_before = git(clone, "rev-parse", "HEAD")

    def scan_fails(cmd):
        if "status" in cmd and "--porcelain=v2" in cmd:
            return Result(124, "", "git timed out after 120s")
        return None

    result, runner = apply(clone, FakeRunner(git_hook=scan_fails))
    assert result["status"] == "error" and "git status failed" in result["note"]
    assert result["actions"] == [
        {
            "cmd": "git status --porcelain=v2 -z --untracked-files=all",
            "ok": False,
            "note": f"{sync.STATUS_FAILED}: git timed out after 120s",
        }
    ]
    assert runner.git_sync_calls() == []
    assert git(clone, "rev-parse", "HEAD") == local_before
    assert remote_head(origin, "feat") == before
    assert "x.txt" not in git(origin.bare, "ls-tree", "--name-only", "feat")
    assert_safe(runner)


@pytest.mark.parametrize(
    ("read", "porcelain"), [(save.changed_paths, "v1"), (save.changed_submodules, "v2")]
)
def test_failed_git_status_raises(tmp_path, read, porcelain):
    def runner(cmd, cwd=None, env=None):
        return Result(128, "", "fatal: index file corrupt\n")

    with pytest.raises(save.StatusFailed) as failed:
        read(Git(runner, tmp_path))
    assert failed.value.cmd == f"git status --porcelain={porcelain} -z --untracked-files=all"
    assert failed.value.detail == "fatal: index file corrupt"


class StatusFailsAfterGitSync(FakeRunner):
    """Every porcelain=v1 git status fails once git-sync itself has run."""

    def __init__(self):
        super().__init__(git_hook=self.hook)
        self.synced = False

    def hook(self, cmd):
        if self.synced and "status" in cmd and "--porcelain=v1" in cmd:
            return Result(124, "", "git timed out after 120s")
        return None

    def __call__(self, cmd, cwd=None, env=None):
        result = super().__call__(cmd, cwd, env)
        if cmd and cmd[0] == str(GIT_SYNC) and len(cmd) == 1:
            self.synced = True
        return result


def test_failed_status_after_git_sync_is_reported_not_raised(origin, clone):
    """The reads after git-sync only shape the report: a failed status there must not
    escape process() (the CLI calls it per clone without a try) and is reported as an
    unconfirmed auto-commit, as before."""
    feature(clone)
    (clone / "x.txt").write_text("x\n")
    runner = StatusFailsAfterGitSync()

    result, _ = apply(clone, runner)

    assert runner.synced
    assert result["status"] == "error"
    assert "auto-commit did not complete" in result["note"] and "x.txt" in result["note"]
    assert_safe(runner)

"""One clone: secret check, opt in, back up, call git-sync, clean up, report.

git-sync (simonthum/git-sync) does the actual auto-commit, fetch, fast-forward or
rebase, and push; syncghrepo does not reimplement it. Around it, syncghrepo:

- skips the clone if any changed file looks like a secret or is huge, or one in
  the commits a new remote branch would publish for the first time;
- never runs git-sync on the default branch: work found there moves to a new
  wip/<YYYYMMDD>-<host> branch, which is pushed and opted in; the default branch
  itself is only ever fast-forwarded;
- opts a branch in (branch.<b>.sync, branch.<b>.syncNewFiles) only when it has
  something to sync and you can push;
- runs git-sync's read-only check first, so a clone it would refuse is untouched;
- makes a backup ref (refs/syncghrepo/backup/<ts>) of HEAD plus any uncommitted
  work before git-sync rebases;
- if git-sync's rebase stops on conflicts, resolves trivial ones and reruns
  git-sync to push, or aborts the rebase: a branch is never left mid-rebase.

Nothing is ever forced, reset, cleaned or discarded. With dry_run nothing is
written: the steps are listed, git-sync runs only in its read-only check mode,
and conflicts are predicted in a scratch object store.
"""

import tempfile
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from . import gitsync, local, resolve, save
from .run import Git, Result, Runner

BACKUP_PREFIX = "refs/syncghrepo/backup"
OPT_IN = ("sync", "syncNewFiles")
STATUS_FAILED = "git status failed; secret check and file limit not run, clone left alone"


def make_backup(git: Git, files: list[str], moment: datetime) -> tuple[str | None, str]:
    """(ref, note). Back up HEAD plus uncommitted files; reuse a backup of the same tree."""
    if files:
        with tempfile.TemporaryDirectory(prefix="syncghrepo-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp, "index")), **resolve.SCRATCH_IDENTITY}
            commit = resolve.snapshot(git, files, env)
    else:
        commit = git.out("rev-parse", "HEAD")
    tree = git.out("rev-parse", f"{commit}^{{tree}}") if commit else None
    if not tree:
        return None, "could not snapshot the work"
    existing = git.out("for-each-ref", "--format=%(refname) %(tree)", f"{BACKUP_PREFIX}/") or ""
    for line in existing.splitlines():
        ref, _, ref_tree = line.partition(" ")
        if ref_tree == tree:
            return ref, "an earlier backup holds the same work"
    ref = f"{BACKUP_PREFIX}/{moment.strftime('%Y%m%dT%H%M%S')}"
    made = git("update-ref", ref, commit, "")
    return (ref, "backup before rebase") if made.ok else (None, made.last_line())


def process(
    runner: Runner,
    path: Path,
    *,
    can_push: bool = False,
    fork: str | None = None,
    dry_run: bool = True,
    fetch: bool = False,
    git_sync: str | None = None,
    stale_days: int = 30,
    now: float | None = None,
    default_branch: str | None = None,
    synced: set[Path] | None = None,
) -> dict:
    """Process one clone. fetch makes a dry run fetch first (it only updates
    remote-tracking refs), so its plan reflects what is on the remote now.
    default_branch is the repo's default branch on GitHub, if known: it and the
    clone's origin/HEAD are both protected, and it is the one fast-forwarded.
    synced is the set of repos synced on their own (every discovered clone), if
    known: an untracked nested repo outside it is reported as not synced."""
    now = time.time() if now is None else now
    moment = datetime.fromtimestamp(now).astimezone()
    git = Git(runner, path)
    where = str(path)
    actions: list[dict] = []
    changed = {"any": False}
    report: dict = {
        "saved": None,
        "held_back": [],
        "save_skipped": None,
        "resolved": [],
        "conflicts": [],
        "backup_refs": [],
        "git_sync": None,
        "actions": actions,
    }

    def act(cmd, result: Result | None = None, note="", ok=None, change=False):
        if result is not None:
            ok = result.ok
            if not result.ok:
                note = f"{note}: {result.last_line()}" if note else result.last_line()
        actions.append({"cmd": cmd, "ok": ok, "note": note})
        if change and ok is not False:
            changed["any"] = True

    def inspect() -> dict:
        return local.inspect(
            runner, path, stale_days=stale_days, now=now, default_branch=default_branch
        )

    def finish(status: str, note: str = "") -> dict:
        extra = {"status": status, "note": note, "fork": fork, "can_push": can_push}
        return {**inspect(), **report, **extra}

    def done() -> dict:
        aborted = next((a for a in actions if a["cmd"] == "git rebase --abort"), None)
        if aborted and aborted["ok"] is False:  # the clone is left mid-rebase
            backup = ", ".join(report["backup_refs"]) or "none"
            return finish("error", f"{aborted['note']}; backup: {backup}")
        if report["conflicts"]:
            if dry_run:
                return finish("conflict", "predicted conflicts; the rebase would be aborted")
            return finish("conflict", "unresolved conflicts; rebase aborted, nothing lost")
        if any(action["ok"] is False for action in actions):
            return finish("error", next(a["note"] for a in actions if a["ok"] is False))
        if report["save_skipped"]:
            return finish("held-back", report["save_skipped"])
        if changed["any"]:
            return finish("would-update" if dry_run else "updated")
        return finish("up-to-date")

    def update_blocked(target: str, cmd: str) -> bool:
        lost, error = save.overwritten_ignored(git, path, target)
        if error:
            act(cmd, ok=False, note=f"cannot check ignored paths for {target}: {error}")
        elif lost:
            names = ", ".join(lost[:5]) + (" ..." if len(lost) > 5 else "")
            act(
                cmd,
                note=f"{target} adds files ignored here; updating would overwrite them: {names}",
            )
        return bool(error or lost)

    def fast_forward_default(branch: str | None) -> None:
        """Fast-forward the default branch when it is not checked out here."""
        default = info["default_branch"]
        if not default or branch == default:
            return
        if not git("show-ref", "--quiet", "--verify", f"refs/heads/{default}").ok:
            return
        tracking = f"refs/remotes/origin/{default}"
        lag = git.out("rev-list", "--count", f"refs/heads/{default}..{tracking}")
        if lag and lag != "0" and git("merge-base", "--is-ancestor", default, tracking).ok:
            cmd, note = (
                f"git fetch . origin/{default}:{default}",
                f"fast-forward {default} by {lag}",
            )
            # git refuses non-fast-forwards and branches checked out in any worktree.
            fetched = (
                None
                if dry_run
                else git("fetch", "--quiet", ".", f"{tracking}:refs/heads/{default}")
            )
            act(cmd, fetched, note, change=True)

    def secret_check(outcome: str) -> dict | None:
        """The finished report if a changed file is secret-looking or too large."""
        try:
            report["held_back"] = save.held_back(git, path, synced)
        except save.StatusFailed as err:
            act(err.cmd, ok=False, note=f"{STATUS_FAILED}: {err.detail}")
            return finish("error", STATUS_FAILED)
        if not report["held_back"]:
            return None
        files = ", ".join(h["path"] for h in report["held_back"][:5])
        return finish("held-back", f"files that must not be auto-committed ({files}); {outcome}")

    info = inspect()
    if info["busy"]:
        return finish("skipped", f"{info['busy']} in progress; left alone")
    if not info["branch"]:
        return finish("skipped", "detached HEAD; left alone")
    if not info["head"]:
        return finish("skipped", f"no commits yet on {info['branch']}; left alone")

    try:
        # 1. Secret check: a hit skips the whole clone (nothing saved, synced or pushed).
        submodules = save.changed_submodules(git)
        held = save.held_back(git, path, synced, submodules)
        report["held_back"] = held
        if held:
            files = ", ".join(h["path"] for h in held[:5])
            return finish(
                "held-back", f"files that must not be auto-committed ({files}); clone skipped"
            )

        # 2. Forks: bring the fork on GitHub up to date with its parent (never --force).
        if fork and can_push:
            cmd = f"gh repo sync {fork}"
            act(cmd) if dry_run else act(cmd, runner(["gh", "repo", "sync", fork], where))

        # 3. Fetch. Without fetch, a dry run uses remote-tracking refs as of the last fetch.
        if not dry_run or fetch:
            act("git fetch --prune", git("fetch", "--quiet", "--prune"))
            info = inspect()
            if held := secret_check("clone skipped"):
                return held
        listed = save.changed_paths(git)
    except save.StatusFailed as err:
        # The secret check or the file limit cannot run, so the clone is skipped too.
        act(err.cmd, ok=False, note=f"{STATUS_FAILED}: {err.detail}")
        return finish("error", STATUS_FAILED)
    branch, upstream = info["branch"], info["upstream"]
    ahead, behind = info["ahead"] or 0, info["behind"] or 0
    # A submodule with only its own files changed: nothing the parent can commit.
    files = [f for f in listed if f not in submodules]
    if len(files) > save.MAX_FILES:
        report["save_skipped"] = (
            f"{len(files)} files changed (over {save.MAX_FILES}; missing .gitignore?)"
        )
        return done()
    protected = local.is_protected(branch, info["default_branch"], local.origin_default(git))

    # 4a. The default branch with no uncommitted work: fast-forward only, never git-sync.
    if protected and not files:
        if upstream and ahead and behind:
            act(
                "git merge --ff-only (skipped)",
                note=f"{branch} diverged from {upstream} ({ahead} ahead, {behind} behind)",
            )
        elif upstream and ahead:
            act("git push (skipped)", note=f"{ahead} local commit(s) on {branch} are not pushed")
        elif upstream and behind:
            if update_blocked(upstream, "git merge --ff-only (skipped)"):
                return done()
            merged = None if dry_run else git("merge", "--ff-only", "--quiet", upstream)
            act(f"git merge --ff-only {upstream}", merged, f"fast-forward by {behind}", change=True)
        elif not upstream and info["unpushed"]:
            act(
                "git push (skipped)",
                note=f"{info['unpushed']} local commit(s) on {branch} are not pushed",
            )
        return done()

    pending = ahead if upstream else (info["unpushed"] or 0)
    if not (files or pending or behind):
        fast_forward_default(branch)
        return done()

    # 4b. Something to sync. Can git-sync do it?
    if info["upstream_gone"] and not protected:
        act("git-sync (skipped)", note="upstream branch was deleted (merged?); not recreating it")
        fast_forward_default(branch)
        return done()
    if not can_push:
        act("git-sync (skipped)", note="no known push access; local work left as is")
        fast_forward_default(branch)
        return done()
    if not git_sync:
        act("git-sync (skipped)", ok=False, note="git-sync not found; see $SYNCGHREPO_GIT_SYNC")
        return done()
    remote = git.out("config", f"branch.{branch}.remote")
    if upstream and not protected and upstream != f"{remote}/{branch}":
        act(
            "git-sync (skipped)",
            note=f"upstream {upstream} is not {remote}/{branch}; git-sync needs the same name",
        )
        return done()

    # A new remote branch (git push -u, or a wip/ branch carrying the default branch's
    # local commits) publishes commits that are on no remote yet: they get the same
    # secret check as uncommitted files first.
    if protected or not upstream or ahead:
        unpushed = save.unpushed_held_back(git)
        if unpushed is None:
            act("git rev-list HEAD --not --remotes", ok=False, note="could not list them")
            return done()
        if unpushed:
            report["held_back"] = unpushed
            names = ", ".join(h["path"] for h in unpushed[:5])
            return finish(
                "held-back",
                f"files that must not be published, in unpushed commits ({names}); not pushed",
            )

    # git-sync would fast-forward or rebase onto the upstream: the same ignored-file check.
    if behind and not protected and update_blocked(upstream, "git-sync (skipped)"):
        return done()

    # git-sync's own read-only check: refuses staged changes, odd file states, ...
    # It runs before anything is changed, also on a branch with no remote yet (it
    # would stop at "no configured remote"): origin is the remote it is pushed to.
    probe = None if remote else gitsync.config_env((f"branch.{branch}.remote", "origin"))
    command = [git_sync, "-s", "-n", "check"]
    check = runner(command, where, probe) if probe else runner(command, where)
    act("git-sync -s -n check", ok=check.ok, note=gitsync.summary(check))
    if not check.ok:
        report["git_sync"] = {"code": check.code, "log": gitsync.log(check)}
        return done()

    # 5. Work on the default branch moves to a new wip/ branch first.
    if protected:
        target = save.wip_branch(git, moment.strftime("%Y%m%d"))
        switched = None if dry_run else git("switch", "--quiet", "-c", target)
        act(f"git switch -c {target}", switched, f"never commit to {branch}", change=True)
        if switched is not None and not switched.ok:
            return done()
        branch, upstream, behind, pending = target, None, 0, 0
    elif not upstream and save.WIP_NAME.match(branch):
        # A wip/ branch left without its remote branch because another clone of the
        # repo pushed that name first (its push -u is rejected): take a free name.
        theirs = f"refs/remotes/origin/{branch}"
        if (
            git("show-ref", "--quiet", "--verify", theirs).ok
            and not git("merge-base", "--is-ancestor", theirs, "HEAD").ok
        ):
            target = save.wip_branch(git, moment.strftime("%Y%m%d"))
            renamed = None if dry_run else git("branch", "-m", target)
            act(f"git branch -m {target}", renamed, f"{branch} is taken on origin", change=True)
            if renamed is not None and not renamed.ok:
                return done()
            branch = target
    if not upstream:  # git-sync needs a same-named remote branch: create it
        pushed = (
            None if dry_run else git("push", "--quiet", "-u", "origin", f"HEAD:refs/heads/{branch}")
        )
        act(
            f"git push -u origin HEAD:refs/heads/{branch}",
            pushed,
            "create the remote branch",
            change=True,
        )
        if pushed is not None and not pushed.ok:
            return done()
        pending = 0
    fast_forward_default(branch)

    # 6. Opt the branch in (never the default branch: we are not on it any more).
    for key in OPT_IN:
        name = f"branch.{branch}.{key}"
        if git.out("config", "--bool", "--get", name) != "true":
            set_ = None if dry_run else git("config", "--bool", name, "true")
            act(f"git config --bool {name} true", set_, "opt in for git-sync")

    # 7. Back up before a possible rebase, and predict it in a dry run.
    if behind and (files or pending):
        what = f"HEAD + {len(files)} uncommitted file(s)" if files else "HEAD"
        if dry_run:
            act(f"git update-ref {BACKUP_PREFIX}/<ts> <{what}>", note="backup before rebase")
            with resolve.scratch(git) as env:
                mine = resolve.snapshot(git, files, env) if files else "HEAD"
                predicted = resolve.predict(git, upstream, mine or "HEAD", env)
            if predicted:
                report["resolved"], report["conflicts"] = predicted
        else:
            ref, note = make_backup(git, files, moment)
            act(
                f"git update-ref {ref or BACKUP_PREFIX + '/<ts>'} <{what}>", ok=bool(ref), note=note
            )
            if not ref:
                return done()
            report["backup_refs"].append(ref)

    # 8. git-sync.
    if dry_run:
        if files:
            report["saved"] = {"branch": branch, "files": files, "commit": None}
        steps = [f"commit {len(files)} file(s)"] if files else []
        if behind:
            steps.append(
                f"rebase onto {behind} new commit(s)"
                if (files or pending)
                else f"fast-forward {behind} commit(s)"
            )
        if files or pending:
            steps.append("push")
        note = ", ".join(steps)
        if report["conflicts"]:
            names = ", ".join(c["path"] for c in report["conflicts"])
            note += f"; would stop on conflicts in {names}, then git rebase --abort"
        elif report["resolved"]:
            note += f"; would auto-resolve {len(report['resolved'])} conflict(s), rerun git-sync"
        act("git-sync", note=note, change=True)
        return done()

    def committed() -> bool:
        """Whether every file is in a new commit. git-sync can exit 0 when its own
        commit was refused (a commit hook, signing, no identity): it only checks for
        unstaged changes afterwards, and the refused files are left staged."""
        try:
            remaining = save.changed_paths(git)
        except save.StatusFailed:
            return False  # cannot tell, so not committed
        moved = git.out("rev-parse", "HEAD") != head_before
        return moved and not set(files) & set(remaining)

    def record_saved_commit() -> None:
        if files and committed():
            commit = git.out("rev-parse", "--short", "HEAD")
            report["saved"] = {"branch": branch, "files": files, "commit": commit}

    head_before = git.out("rev-parse", "HEAD")
    # git-sync decides whether to commit from git status, which status.showUntrackedFiles=no
    # would leave without the new files; and it checks the tree is clean after its
    # commit with git diff, which counts edits inside a submodule (the parent cannot
    # commit those).
    settings = [("status.showUntrackedFiles", "normal")]
    if submodules:
        settings.append(("diff.ignoreSubmodules", "dirty"))
    marker = f"syncghrepo-{uuid4().hex}"
    env = {**gitsync.config_env(*settings), "GIT_REFLOG_ACTION": marker}
    # Last look right before git-sync commits (git add -A): the push above took a while.
    if held := secret_check("not committed"):
        return held
    if busy := local.busy(git):  # started by someone else since the start: not ours
        return finish("skipped", f"{busy} in progress; left alone")
    result = runner([git_sync], where, env)
    report["git_sync"] = {"code": result.code, "log": gitsync.log(result)}
    if result.ok and files and not committed():
        try:
            left = sorted(set(files) & set(save.changed_paths(git) or files))
        except save.StatusFailed:
            left = files  # cannot tell which, so all of them
        shown = ", ".join(left[:5]) + (" ..." if len(left) > 5 else "")
        note = f"auto-commit did not complete (a commit hook, signing or identity?); {shown}"
        act("git-sync", ok=False, note=note)
    elif result.ok:
        act("git-sync", ok=True, note=gitsync.summary(result), change=gitsync.did_something(result))
    elif result.code == 1 and local.busy(git) == "rebase":
        # A rebase started independently during git-sync's fetch also gives exit 1.
        # Only recover a rebase whose HEAD reflog identifies this invocation.
        action = git.out("reflog", "show", "-1", "--format=%gs", "HEAD")
        if not action or not action.startswith(f"{marker} ("):
            return finish("skipped", "cannot identify the rebase as ours; left in progress")
        report["resolved"], report["conflicts"] = resolve.finish_rebase(git, runner, path)
        if report["conflicts"]:
            names = ", ".join(c["path"] or "?" for c in report["conflicts"])
            act("git-sync", ok=False, note=f"rebase stopped on conflicts in {names}")
            aborted = git("rebase", "--abort")
            act(
                "git rebase --abort",
                aborted,
                "branch back as it was; backup kept"
                if aborted.ok
                else "git rebase --abort failed, the rebase is still in progress",
            )
        else:
            act(
                "git-sync",
                ok=True,
                change=True,
                note=f"rebase stopped; auto-resolved {len(report['resolved'])} conflict(s)",
            )
            # The rerun commits (git add -A) and pushes: the same last look first, for
            # files written during git-sync's fetch and rebase or a lockfile regeneration.
            record_saved_commit()
            if held := secret_check("rebased here, not pushed"):
                return held
            if busy := local.busy(git):
                return finish("skipped", f"{busy} in progress; left alone")
            again = runner([git_sync], where, env)
            report["git_sync"] = {"code": again.code, "log": gitsync.log(again)}
            act("git-sync", ok=again.ok, note=gitsync.summary(again), change=True)
    else:
        act("git-sync", ok=False, note=f"exit {result.code}: {gitsync.summary(result)}")

    record_saved_commit()
    return done()

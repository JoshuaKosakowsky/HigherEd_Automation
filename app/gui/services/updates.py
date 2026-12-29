"""Git updates and administrator branch switches, independent of Qt."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

from app.gui.services.access import (
    AccessConfigurationError, get_current_login, load_access_configuration,
)

UPDATE_BRANCHES = ("main", "Development")
# Earlier installations cannot switch back from a temporary branch in the GUI.
OWNER_BRANCH_MIN_VERSION = (0, 38, 1)


class UpdateError(RuntimeError):
    def __init__(self, message: str, *, restart_required: bool = False) -> None:
        super().__init__(message)
        self.restart_required = restart_required


@dataclass(frozen=True)
class UpdatePlan:
    root: Path
    branch: str
    remote: str
    upstream: str
    current_commit: str
    target_commit: str
    commit_count: int
    setup_required: bool
    branches_equivalent: bool = False


@dataclass(frozen=True)
class InstalledRevision:
    branch: str
    commit: str


@dataclass(frozen=True)
class BranchSwitchPlan:
    root: Path
    source_state: tuple[str, str, str, str]
    branch: str
    target_commit: str
    version: str
    setup_required: bool


@dataclass(frozen=True)
class EquivalentBranches:
    installed_branch: str
    installed_commit: str
    shared_commit: str


class RepositoryUpdater:
    """Check, fast-forward, or explicitly switch the installed Git branch."""

    def __init__(self, root: Path, *, access_config_path: Path | None = None) -> None:
        self.root = root.resolve()
        self.access_config_path = access_config_path

    def can_switch_branch(self, *, owner_only: bool = False) -> bool:
        if self.access_config_path is None:
            return False
        try:
            policy = load_access_configuration(self.access_config_path)
        except (AccessConfigurationError, OSError):
            return False
        login = get_current_login()
        if not login or not policy.is_administrator(login):
            return False
        return not owner_only or login.casefold() == (policy.owner_login or "").casefold()

    def _require_switch_authorization(self, *, owner_only: bool = False) -> None:
        if not self.can_switch_branch(owner_only=owner_only):
            if owner_only:
                raise UpdateError("Only the active protected administrator can use additional update branches.")
            raise UpdateError("Only an administrator can switch the update branch. Check that staff access settings are available.")

    def _git(self, *arguments: str, message: str = "Git could not inspect this installation.") -> str:
        executable = shutil.which("git")
        if not executable:
            raise UpdateError("Git is not installed or is unavailable to the app. Ask IT to install Git and reopen the app.")
        environment = os.environ.copy()
        environment.update({
            "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15",
            "GIT_ASKPASS": "", "SSH_ASKPASS": "",
        })
        try:
            result = subprocess.run(
                [executable, "-c", f"core.hooksPath={os.devnull}", *arguments],
                cwd=self.root, env=environment, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise UpdateError("The Git operation timed out. Check your connection and try again.") from None
        except OSError:
            raise UpdateError(message) from None
        if result.returncode:
            # Git diagnostics can contain credential-bearing URLs and private
            # filenames. Neither display nor log raw command output.
            raise UpdateError(message)
        return result.stdout.strip()

    def _require_clone_root(self) -> None:
        top = self._git("rev-parse", "--show-toplevel", message=(
            "This folder is not a Git clone. Ask your administrator to provision a clone with repository access."
        ))
        if Path(top).resolve() != self.root:
            raise UpdateError("The app must run from the root of its own Git clone.")

    def installed_revision(self) -> InstalledRevision:
        self._require_clone_root()
        return InstalledRevision(
            self._git("rev-parse", "--abbrev-ref", "HEAD"),
            self._git("rev-parse", "--short=12", "HEAD"),
        )

    def _state(self) -> tuple[str, str, str, str]:
        self._require_clone_root()
        for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "index.lock"):
            location = Path(self._git("rev-parse", "--git-path", marker))
            if not location.is_absolute():
                location = self.root / location
            if location.exists():
                raise UpdateError("Another Git operation is unfinished. Ask your administrator to resolve it before updating.")
        if self._git("status", "--porcelain", "--untracked-files=all"):
            raise UpdateError("This installation has local changes or untracked files. Ask your administrator to review them before updating.")
        branch = self._git("symbolic-ref", "--quiet", "--short", "HEAD", message=(
            "This installation is not on a branch. Ask your administrator to configure its update branch."
        ))
        remote = self._git("config", "--get", f"branch.{branch}.remote", message=(
            "No update source is configured. Ask your administrator to configure a tracking branch."
        ))
        if remote == "." or remote.startswith("-"):
            raise UpdateError("The update branch must track a configured remote repository.")
        # Keep the configured upstream name even after Git prunes a merged branch.
        upstream = self._git("for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}")
        if not upstream:
            raise UpdateError("No update source is configured. Ask your administrator to configure a tracking branch.")
        return branch, remote, upstream, self._git("rev-parse", "HEAD")

    def _remote_branches(self, remote: str) -> dict[str, str]:
        listing = self._git("ls-remote", "--heads", "--refs", remote, message=(
            "Could not list remote branches. Check your connection and repository access, then try again."
        ))
        # Only actual remote heads are eligible, never tags or cached tracking refs.
        branches = {}
        for line in listing.split("\n"):
            commit, separator, name = line.partition("\trefs/heads/")
            if separator and name and not name.startswith("-") and name.casefold() != "head":
                branches[name] = commit
        return branches

    def refresh_branches(self) -> tuple[str, ...]:
        self._require_switch_authorization(owner_only=True)
        _, remote, _, _ = self._state()
        branches = self._remote_branches(remote)
        # Inspect each distinct tip without checking out code, moving tracking
        # refs, or expanding a single-branch clone's normal fetch configuration.
        commits = set(branches.values())
        if commits:
            self._git("fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                      "--refmap=", remote, *sorted(commits), message=(
                          "Could not retrieve branch versions. Refresh branches and try again."
                      ))
        compatible = set()
        for commit in commits:
            try:
                if self._version_at(commit) >= OWNER_BRANCH_MIN_VERSION:
                    compatible.add(commit)
            except UpdateError:
                # Archives may predate the GUI or lack a readable version.
                continue
        self._require_switch_authorization(owner_only=True)
        return tuple(sorted((name for name, tip in branches.items() if tip in compatible), key=str.casefold))

    def _fetch(self, remote: str, *refs: tuple[str, str]) -> None:
        # Fetch exact branches so a deleted branch cannot appear up to date.
        refspecs = [f"+{source}:{tracking}" for source, tracking in refs]
        self._git("fetch", "--atomic", "--no-tags", "--no-recurse-submodules", remote, *refspecs, message=(
            "Could not reach the update source. Check network/VPN access or ask IT to verify Git authentication and repository access."
        ))

    def _setup_required(self, current: str, target: str) -> bool:
        changed = self._git("diff", "--no-renames", "--name-only", current, target).splitlines()
        return any(
            path in {"requirements.txt", "setup.ps1"} or path.startswith(("setup/", "powershell/", "launcher/"))
            for path in changed
        )

    def _requires_owner(self, branch: str, remote: str, upstream: str) -> bool:
        return branch not in UPDATE_BRANCHES or upstream not in {
            f"refs/remotes/{remote}/{name}" for name in UPDATE_BRANCHES
        }

    def check(self, *, compare_branches: bool = False) -> UpdatePlan:
        before = self._state()
        remote_branch = self._git("config", "--get", f"branch.{before[0]}.merge")
        if not remote_branch.startswith("refs/heads/") or not before[2].startswith("refs/remotes/"):
            raise UpdateError("The update source must be a remote tracking branch.")
        owner_only = self._requires_owner(*before[:3])
        if owner_only:
            self._require_switch_authorization(owner_only=True)
        self._fetch(before[1], (remote_branch, before[2]))
        branch, remote, upstream, current = self._state()
        if before != (branch, remote, upstream, current):
            raise UpdateError("The installation changed during the check. Check for updates again.")
        target = self._git("rev-parse", upstream)
        if owner_only:
            self._require_switch_authorization(owner_only=True)
            self._require_supported_version(branch, self._version_at(target))
        ahead, behind = map(int, self._git("rev-list", "--left-right", "--count", f"{current}...{target}").split())
        if ahead:
            raise UpdateError("This installation has local commits or differs from the update source. Ask your administrator to resolve it; automatic updates cannot merge or discard commits.")
        branches_equivalent = False
        if compare_branches and not behind and branch in UPDATE_BRANCHES and remote_branch == f"refs/heads/{branch}":
            branches_equivalent = self._branches_equivalent(branch, remote, target)
        return UpdatePlan(self.root, branch, remote, upstream, current, target, behind,
                          self._setup_required(current, target), branches_equivalent)

    def _branches_equivalent(self, branch: str, remote: str, target: str) -> bool:
        if not self.can_switch_branch():
            return False
        other = next(name for name in UPDATE_BRANCHES if name != branch)
        other_upstream = f"refs/remotes/{remote}/{other}"
        try:
            self._fetch(remote, (f"refs/heads/{other}", other_upstream))
            return self._git("rev-parse", other_upstream) == target
        except UpdateError:
            # An unavailable alternate branch does not invalidate an ordinary check.
            return False

    def install(self, plan: UpdatePlan) -> None:
        if plan.root != self.root or self._state() != (
            plan.branch, plan.remote, plan.upstream, plan.current_commit,
        ) or self._git("rev-parse", plan.upstream) != plan.target_commit:
            raise UpdateError("The installation or update source changed. Check for updates again.")
        if not plan.commit_count:
            return
        if self._requires_owner(plan.branch, plan.remote, plan.upstream):
            if self.check() != plan:
                raise UpdateError("The installation or update source changed. Check for updates again.")
            self._require_switch_authorization(owner_only=True)
        self._git("merge-base", "--is-ancestor", plan.current_commit, plan.target_commit,
                  message="The update cannot be installed as a fast-forward. Check for updates again.")
        try:
            # Even ignored credentials/data must not be overwritten if a future
            # commit introduces a tracked file at the same path.
            self._git("merge", "--ff-only", "--no-overwrite-ignore", "--no-edit", plan.target_commit,
                      message="Git could not install the update. Close other automation tools and ask your administrator to check file locks or conflicting local files.")
            if self._git("rev-parse", "HEAD") != plan.target_commit:
                raise UpdateError("The installation changed while updating. Ask your administrator to inspect it.")
        except UpdateError as error:
            raise UpdateError(f"{error} Close and reopen the app before using workflows.", restart_required=True) from None

    def _switch_state(self, target_branch: str) -> tuple[str, str, str, str]:
        self._require_switch_authorization(owner_only=target_branch not in UPDATE_BRANCHES)
        before = self._state()
        branch, remote, upstream, current = before
        if branch not in UPDATE_BRANCHES:
            self._require_switch_authorization(owner_only=True)
        if branch == target_branch:
            raise UpdateError(f"This installation already follows {target_branch}.")
        if (upstream != f"refs/remotes/{remote}/{branch}"
                or self._git("config", "--get", f"branch.{branch}.merge") != f"refs/heads/{branch}"):
            raise UpdateError("Switching requires the installed branch to track its matching remote branch.")
        return before

    def _version_at(self, commit: str) -> tuple[int, ...]:
        source = self._git("show", f"{commit}:app/gui/__init__.py",
                           message="Could not read the application version at the checked revision.")
        match = re.search(r'''^APP_VERSION\s*=\s*["'](\d+\.\d+\.\d+)["']\s*$''', source, re.MULTILINE)
        if not match:
            raise UpdateError("Could not identify the application version at the checked revision.")
        return tuple(map(int, match[1].split(".")))

    def _require_supported_version(self, branch: str, version: tuple[int, ...]) -> None:
        if version < OWNER_BRANCH_MIN_VERSION:
            raise UpdateError(f"Bring {branch} up to 0.38.1 or later before testing it.")

    def check_branch(self, target_branch: str) -> BranchSwitchPlan | EquivalentBranches:
        before = self._switch_state(target_branch)
        branch, remote, upstream, current = before
        target_ref = f"refs/heads/{target_branch}"
        target_upstream = f"refs/remotes/{remote}/{target_branch}"
        permanent_pair = branch in UPDATE_BRANCHES and target_branch in UPDATE_BRANCHES
        source_deleted = False
        if not permanent_pair:
            active = self._remote_branches(remote)
            if target_branch not in active:
                raise UpdateError("That remote branch is unavailable. Refresh branches and choose an active branch.")
            source_deleted = branch not in UPDATE_BRANCHES and branch not in active
        if source_deleted:
            if target_branch not in UPDATE_BRANCHES:
                raise UpdateError("The installed branch was removed. Return to main or Development first.")
            # Keep the local branch intact. If pruned, verify its work reached the destination.
            self._fetch(remote, (target_ref, target_upstream))
            if not self._git("for-each-ref", "--format=%(refname)", upstream):
                upstream = target_upstream
        else:
            self._fetch(remote, (f"refs/heads/{branch}", upstream), (target_ref, target_upstream))
        if self._state() != before:
            raise UpdateError("The installation changed during the check. Check for updates again.")
        self._git("merge-base", "--is-ancestor", current, upstream, message=(
            "The current branch has local commits or differs from its update source. Review it before switching."
        ))
        target = self._git("rev-parse", target_upstream)
        if permanent_pair and target == self._git("rev-parse", upstream):
            return EquivalentBranches(branch, current, target)
        target_version = self._version_at(target)
        version = ".".join(map(str, target_version))
        if not permanent_pair:
            self._require_switch_authorization(owner_only=True)
            if target_branch not in UPDATE_BRANCHES:
                self._require_supported_version(target_branch, target_version)
        if permanent_pair and target_branch == "Development" and target_version < self._version_at(current):
            raise UpdateError(f"Development offers older version {version}. Bring Development up to the released main and check again.")
        return BranchSwitchPlan(self.root, before, target_branch, target, version,
                                self._setup_required(current, target))

    def switch_branch(self, plan: BranchSwitchPlan) -> None:
        target_branch = plan.branch
        # Recheck the live source and destination, including branches that
        # may have been merged and deleted while the preview was open.
        checked = self.check_branch(target_branch)
        if isinstance(checked, EquivalentBranches):
            raise UpdateError("main and Development are on the same commit. Check for updates on the current branch.")
        if checked != plan:
            raise UpdateError("The installation or update source changed. Check for updates again.")
        before = plan.source_state
        branch, remote, _, _ = before
        target = plan.target_commit
        target_ref = f"refs/heads/{target_branch}"
        target_upstream = f"refs/remotes/{remote}/{target_branch}"
        local_target = self._git("for-each-ref", "--format=%(refname) %(upstream)", target_ref).splitlines()
        existing_target = any(entry.split()[0] == target_ref for entry in local_target)
        if existing_target and f"{target_ref} {target_upstream}" not in local_target:
            raise UpdateError(f"The local {target_branch} branch must track {remote}/{target_branch} before switching.")

        if self._state() != before or self._git("rev-parse", target_upstream) != target:
            raise UpdateError("The installation or update source changed. Check for updates again.")
        self._require_switch_authorization(owner_only=branch not in UPDATE_BRANCHES or target_branch not in UPDATE_BRANCHES)
        if existing_target:
            # Advance the inactive branch without resetting it or checking out
            # an intermediate revision. Git rejects divergence and worktree use.
            self._git("fetch", "--no-tags", "--no-recurse-submodules", ".", f"{target}:{target_ref}", message=(
                f"Could not advance the local {target_branch} branch. Review it for local commits or use in another worktree."
            ))
            checkout = (target_branch,)
        else:
            fetch_specs = self._git("config", "--get-all", f"remote.{remote}.fetch").splitlines()
            if not {spec.lstrip("+") for spec in fetch_specs}.intersection({
                f"{target_ref}:{target_upstream}", f"refs/heads/*:refs/remotes/{remote}/*",
            }):
                # A single-branch clone needs one additional tracking refspec.
                self._git("remote", "set-branches", "--add", remote, target_branch, message=(
                    f"Could not configure updates from {remote}/{target_branch}."
                ))
            checkout = ("-b", target_branch, "--track", target_upstream)
        try:
            self._git("checkout", "--no-overwrite-ignore", *checkout, message=(
                f"Git could not switch to {target_branch}. Close other automation tools and check for file locks or conflicting local files."
            ))
            if self._state() != (target_branch, remote, target_upstream, target):
                raise UpdateError("The installation changed while switching branches. Ask your administrator to inspect it.")
        except UpdateError as error:
            raise UpdateError(f"{error} Close and reopen the app before using workflows.", restart_required=True) from None

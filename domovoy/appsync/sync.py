"""Keep the live app checkout on the configured branch.

One AppSync.run_once() pass:

1. Finishes a deploy journaled before its merge (a pass killed mid-deploy).
2. Fetches the branch with the read-only deploy key and fast-forwards the
   checkout with `git merge --ff-only --no-overwrite-ignore`. It never resets,
   cleans, stashes or forces: a dirty tree, a checkout off the branch, or a
   HEAD that is not an ancestor of the branch skips the deploy and raises one
   alert for that condition.
3. When the range changes what the engine installs at startup
   ([project].dependencies, <app_dir>/**/requirements*.txt), installs those
   packages first. A failed install holds the deploy. After the merge it asks
   the supervisor to restart the engine process.
4. Checks the result: every changed app module must appear in a clean reload
   of the engine's own reload history (GraphQL recentReloads) recorded since
   the deploy that last changed it; after a restart, the engine must come back
   with every app RUNNING. Failures are reported at once; anything it cannot
   confirm is reported as unverified after VERIFY_DEADLINE_SECONDS. Neither an
   unreadable answer nor a missing one ever counts as a pass.
5. Sends queued reports to the event hub. A report stays in state.json until the hub
   accepts it and is resent as exactly the same payload.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import os
import pwd
import shutil
import signal
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from domovoy.appsync.config import AppSyncConfig
from domovoy.core.services.pip_dependencies import build_install_command, runtime_site_path

log = logging.getLogger("domovoy.appsync")

SOURCE = "domovoy_app_sync"
# Consecutive fetch failures before alerting, so one Git host blip stays quiet.
FETCH_FAILURES_BEFORE_ALERT = 3
# Time the engine's file watcher needs to notice new files and finish reloading.
RELOAD_SETTLE_SECONDS = 30
# How long a reload or a restart may stay unconfirmed before it is reported.
VERIFY_DEADLINE_SECONDS = 600
# The engine keeps its last 50 reload events in memory; ask for all of them.
RELOAD_HISTORY_LIMIT = 50
# A failed dependency install is retried no more often than this.
INSTALL_RETRY_SECONDS = 600
# Same limit the engine applies to its own startup install.
INSTALL_TIMEOUT_SECONDS = 300
# A restart request that the engine has not acted on is sent again after this.
RESTART_RESEND_SECONDS = 120

RELOADS_QUERY = """
query AppSyncReloads($limit: Int!) {
  recentReloads(limit: $limit) {
    reloadId timestamp triggerFiles outcome oldCodeStillRunning firstErrorLine summary
    appOutcomes { appName status firstErrorLine }
  }
}
"""
APPS_QUERY = "query AppSyncApps { applications { appName status filepath } }"
# After an engine start, how long its app list may still be filling in.
STARTUP_SETTLE_SECONDS = 30
# Pending-check entry for a scheduled engine restart; never a repository path.
RESTART_ENTRY = "<engine restart>"
# Staged package environments kept beside the runtime site: the active one and
# the one it replaced (for a manual rollback).
ENVS_KEPT = 2

Json = dict[str, Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so a 3xx raises HTTPError.

    A redirect would carry the bearer token to another origin, and it is not
    an accepted event either.
    """

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:  # type: ignore[override]
        return None


# Every authenticated request goes through this opener (a 3xx raises HTTPError).
_OPENER = urllib.request.build_opener(_NoRedirect)


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def iso(ts: datetime.datetime) -> str:
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(text: str) -> datetime.datetime:
    ts = datetime.datetime.fromisoformat(text)
    return ts if ts.tzinfo else ts.replace(tzinfo=datetime.UTC)


def make_report(event_id: str, title: str, message: str, *, priority: int) -> Json:
    """Freeze one report. A retry sends exactly this payload again."""
    clean = "".join(c for c in message if c in "\n\t" or c >= " ")
    return {
        "event_id": event_id[:200],
        "occurred_at": iso(now_utc()),
        "title": title[:200],
        "message": clean[:2000],
        "priority": priority,
    }


def queue(state: Json, report: Json) -> None:
    outbox = state.setdefault("outbox", [])
    if all(item["event_id"] != report["event_id"] for item in outbox):
        outbox.append(report)


def event_problems(event: Json) -> list[str]:
    if event.get("oldCodeStillRunning") or event.get("outcome") == "aborted":
        error = event.get("firstErrorLine") or event.get("summary")
        return [f"reload #{event['reloadId']} aborted, previous code still running: {error}"]
    return [
        f"reload #{event['reloadId']}: {app['appName']} failed: {app.get('firstErrorLine') or 'no error line'}"
        for app in event.get("appOutcomes") or []
        if app.get("status") == "failed"
    ]


def event_key(event: Json) -> str:
    # reloadId restarts at 1 when the engine restarts; the timestamp keeps keys unique.
    return f"{event['timestamp']}#{event['reloadId']}"


def _remove_tree(path: Path) -> None:
    """Remove an app-sync-generated package directory (rebuilt from the index on demand)."""
    shutil.rmtree(path)


def requirement_includes(text: str) -> list[str]:
    """Paths a requirements file includes with -r/-c (or the long forms)."""
    out = []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        for flag in ("-r", "-c", "--requirement", "--constraint"):
            if line.startswith((f"{flag} ", f"{flag}=")):
                out.append(line[len(flag) + 1 :].strip())
                break
            if len(flag) == 2 and line.startswith(flag) and len(line) > 2:
                out.append(line[2:].strip())
                break
    return out


def describe_dependency_change(before: Json, after: Json) -> str:
    lines = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        if isinstance(old, list) or isinstance(new, list):
            old_set, new_set = set(old or []), set(new or [])
            added = ", ".join(sorted(new_set - old_set)) or "none"
            removed = ", ".join(sorted(old_set - new_set)) or "none"
            lines.append(f"{name} [project].dependencies: added {added}; removed {removed}")
        elif old is None:
            lines.append(f"{name}: added")
        elif new is None:
            lines.append(f"{name}: removed")
        else:
            lines.append(f"{name}: changed")
    return "\n".join(lines)


class AppSync:
    """One app-sync instance. The callables are seams for tests."""

    def __init__(
        self,
        config: AppSyncConfig,
        *,
        graphql: Callable[[str, Json], Json] | None = None,
        healthz: Callable[[], Json] | None = None,
        publish: Callable[[Json], bool] | None = None,
        install: Callable[[list[str], list[Path], Path], subprocess.CompletedProcess[str]] | None = None,
        request_restart: Callable[[], None] | None = None,
        runtime_site: Path | None = None,
    ) -> None:
        self.config = config
        self.state_path = config.state_dir / "state.json"
        self.tracking_ref = f"refs/remotes/origin/{config.branch}"
        self.graphql = graphql or self._graphql
        self.healthz = healthz or self._healthz
        self.publish = publish or self._publish
        self.install = install or self._install
        # Without a supervisor nobody can restart the engine; deploys that need
        # it then send "restart needed" to a person instead.
        self.request_restart = request_restart
        # The directory the engine imports runtime installs from. Installs are
        # staged in a sibling directory and swapped in only with matching code.
        self.runtime_site = runtime_site if runtime_site is not None else runtime_site_path()
        self._git_env: dict[str, str] | None = None

    # ------------------------------------------------------------------ state

    def read_state(self) -> Json:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def write_state(self, state: Json) -> None:
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    # ------------------------------------------------------------------- http

    def _post_json(self, url: str, body: Json, headers: dict[str, str], timeout: float) -> Json:
        request = urllib.request.Request(  # noqa: S310 - URL from operator config
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        with _OPENER.open(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")

    def _graphql(self, query: str, variables: Json) -> Json:
        token = self.config.api_token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        body = self._post_json(self.config.api_url + "/graphql", {"query": query, "variables": variables}, headers, 15)
        if body.get("errors"):
            msg = f"GraphQL errors: {json.dumps(body['errors'])[:300]}"
            raise RuntimeError(msg)
        return body.get("data") or {}

    def _healthz(self) -> Json:
        with urllib.request.urlopen(self.config.api_url + "/healthz", timeout=10) as response:  # noqa: S310
            return json.loads(response.read())

    def _publish(self, report: Json) -> bool:
        payload = {
            "event_id": report["event_id"],
            "category": "notification",
            "event_type": "notify",
            "key": {"type": "source", "value": SOURCE},
            "occurred_at": report["occurred_at"],
            "message": report["message"],
            "data": {"title": report["title"], "priority": report["priority"], "tags": ["deploy"]},
        }
        try:
            self._post_json(
                self.config.event_webhook_url + "/v1/events",
                payload,
                {"Authorization": f"Bearer {self.config.event_webhook_token}"},
                10,
            )
        except Exception as exc:
            log.warning("Event webhook publish failed for %s: %s: %s", report["event_id"], type(exc).__name__, exc)
            return False
        log.info("alert sent: %s", report["title"])
        return True

    def flush_outbox(self, state: Json) -> None:
        """Send queued reports in order; keep each until the hub accepts it.

        Stops at the first report the hub does not accept, so a later report
        (a recovery) never arrives before the one it follows (the outage).
        """
        outbox = state.get("outbox", [])
        sent = 0
        for report in outbox:
            if not self.publish(report):
                break
            sent += 1
        state["outbox"] = outbox[sent:]

    # -------------------------------------------------------------------- git

    def git_env(self) -> dict[str, str]:
        """Environment for git and ssh.

        OpenSSH refuses to start when the uid has no passwd entry, which is
        the normal case for this image run with --user. Give it one through
        nss_wrapper, scoped to these child processes only.
        """
        if self._git_env is not None:
            return self._git_env
        env = dict(os.environ)
        env["HOME"] = str(self.config.state_dir)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        try:
            pwd.getpwuid(os.getuid())
        except KeyError:
            passwd = self.config.state_dir / "passwd"
            group = self.config.state_dir / "group"
            passwd.write_text(
                f"app-sync:x:{os.getuid()}:{os.getgid()}::{self.config.state_dir}:/usr/sbin/nologin\n",
                encoding="utf-8",
            )
            group.write_text(f"app-sync:x:{os.getgid()}:\n", encoding="utf-8")
            env.update(LD_PRELOAD="libnss_wrapper.so", NSS_WRAPPER_PASSWD=str(passwd), NSS_WRAPPER_GROUP=str(group))
        self._git_env = env
        return env

    def _git_command(self, args: tuple[str, ...]) -> list[str]:
        return [
            "git",
            "--no-optional-locks",
            "-c", f"safe.directory={self.config.repo}",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-C", str(self.config.repo),
            *args,
        ]  # fmt: skip

    def git_paths(self, *args: str) -> list[str]:
        """Run a NUL-separated (-z) git path listing; return the literal paths.

        Without -z git quotes unusual names (apps/café_apps.py comes out as an
        escaped, quoted string), which then match nothing. os.fsdecode keeps
        bytes that are not UTF-8, and subprocess encodes them back the same way.
        """
        result = subprocess.run(
            self._git_command(args),
            capture_output=True,
            timeout=60,
            check=False,
            env=self.git_env(),
        )
        if result.returncode != 0:
            msg = f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}"
            raise RuntimeError(msg)
        return [os.fsdecode(p) for p in result.stdout.split(b"\0") if p]

    def git(
        self,
        *args: str,
        check: bool = True,
        timeout: int = 60,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = self._git_command(args)
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**self.git_env(), **(env or {})},
        )
        if check and result.returncode != 0:
            msg = f"git {' '.join(args)} failed: {result.stderr.strip()}"
            raise RuntimeError(msg)
        return result

    def fetch(self) -> str | None:
        """Fetch the branch into the tracking ref. Return an error text or None."""
        ssh = (
            f"ssh -F none -i {self.config.ssh_key} -o IdentitiesOnly=yes -o IdentityAgent=none"
            f" -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={self.config.known_hosts}"
            " -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=15"
            " -o ServerAliveInterval=10 -o ServerAliveCountMax=3"
        )
        try:
            result = self.git(
                "-c", f"core.sshCommand={ssh}",
                "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                self.config.remote, f"+refs/heads/{self.config.branch}:{self.tracking_ref}",
                check=False, timeout=90,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            return "git fetch timed out after 90 s"
        if result.returncode != 0:
            return result.stderr.strip() or f"git fetch exited {result.returncode}"
        return None

    # ----------------------------------------------------------- dependencies

    def dependency_inputs(self, rev: str) -> Json:
        """Return what the engine installs at startup, as of rev.

        [project].dependencies from <app_dir>/pyproject.toml, falling back to
        ./pyproject.toml, plus every <app_dir>/**/requirements*.txt. uv.lock is
        not read at runtime, so it is ignored here.
        """
        app_dir = self.config.app_dir
        names = self.git_paths("ls-tree", "-r", "-z", "--name-only", "--full-tree", rev)
        inputs: Json = {}
        pyproject = f"{app_dir}/pyproject.toml" if f"{app_dir}/pyproject.toml" in names else "pyproject.toml"
        if pyproject in names:
            text = self.git("show", f"{rev}:{pyproject}").stdout
            inputs[pyproject] = tomllib.loads(text).get("project", {}).get("dependencies", [])
        tracked = set(names)
        for name in names:
            base = name.rsplit("/", 1)[-1]
            if name.startswith(f"{app_dir}/") and base.startswith("requirements") and base.endswith(".txt"):
                inputs[name] = self.git("show", f"{rev}:{name}").stdout
        # Files pulled in by -r/-c are inputs too: a changed pin in an included
        # constraints file changes what gets installed. Keyed "include:<path>"
        # so they are compared but never passed to the installer themselves.
        todo = [name for name in inputs if name.endswith(".txt")]
        while todo:
            name = todo.pop()
            text = inputs.get(name) if name in inputs else inputs[f"include:{name}"]
            for ref in requirement_includes(str(text or "")):
                path = os.path.normpath(Path(name).parent / ref)
                key = f"include:{path}"
                if key in inputs or path in inputs:
                    continue
                inputs[key] = self.git("show", f"{rev}:{path}").stdout if path in tracked else None
                if inputs[key] is not None:
                    todo.append(path)
        return inputs

    def _install(
        self,
        packages: list[str],
        requirement_files: list[Path],
        target_dir: Path,
    ) -> subprocess.CompletedProcess[str]:
        # Same uv command and interpreter as the engine's startup install, into
        # a staged directory the engine does not import from yet.
        args = [*packages]
        for path in requirement_files:
            args += ["-r", str(path)]
        return subprocess.run(
            build_install_command(args, target_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=INSTALL_TIMEOUT_SECONDS,
        )

    def engine_settings(self) -> tuple[bool, str]:
        """(install_pip_dependencies, app_suffix) from the engine's config.yml.

        Read with yaml.safe_load like the engine; both keys are required there,
        so a missing one is an error here too, not a guess.
        """
        data = yaml.safe_load(self.config.engine_config_path.read_text(encoding="utf-8")) or {}
        install, suffix = data.get("install_pip_dependencies"), data.get("app_suffix")
        if not isinstance(install, bool) or not isinstance(suffix, str):
            msg = f"{self.config.engine_config_path} lacks install_pip_dependencies or app_suffix"
            raise ValueError(msg)  # noqa: TRY004 - a config error, reported as one
        return install, suffix

    def env_root(self) -> Path:
        """Staged environments for this interpreter only, like the runtime site (pyX.Y).

        A later image with another Python never reuses, keeps or prunes these.
        """
        assert self.runtime_site is not None  # noqa: S101 - callers check
        return self.runtime_site.parent / "app-sync-envs" / self.runtime_site.name

    def env_dir(self, target: str) -> Path:
        return self.env_root() / target

    def active_env(self) -> Path | None:
        site_path = self.runtime_site
        if site_path is not None and site_path.is_symlink():
            return site_path.readlink()
        return None

    def install_dependencies(self, target: str, inputs: Json) -> str | None:
        """Stage the target's full startup environment. Return an error text or None.

        Everything is installed into a new directory beside the runtime site,
        which the running engine does not import from. It is swapped in by
        activate_env() only after the matching code is merged, so a merge that
        is refused or deferred leaves the live environment exactly as it was.

        Requirement files are installed from an export of the whole target
        tree at their own paths, so -r/-c includes resolve anywhere in the
        repo, as they do for the engine's own install from the checkout.
        """
        if self.runtime_site is None:
            return (
                "the engine installs packages into its own environment, so app-sync cannot stage them apart "
                "from the running code; set DOMOVOY_RUNTIME_SITE or use the read-only image venv"
            )
        env = self.env_dir(target)
        if (env / ".complete").exists():
            return None  # staged on an earlier pass whose merge was deferred
        packages = [str(item) for value in inputs.values() if isinstance(value, list) for item in value]
        names = [n for n, v in inputs.items() if not isinstance(v, list) and not n.startswith("include:")]
        env.parent.mkdir(parents=True, exist_ok=True)
        # app-sync is the only writer here: any partial is from a killed pass.
        for stale in env.parent.glob(".partial-*"):
            _remove_tree(stale)
        self._prune_envs()
        partial = env.parent / f".partial-{target}-{os.getpid()}"
        partial.mkdir()
        if not packages and not names:
            # The target removed its last package: an empty environment is the
            # right result, and uv refuses to run with nothing to install.
            (partial / ".complete").write_text(f"{target}\n", encoding="utf-8")
            partial.replace(env)
            return None
        with tempfile.TemporaryDirectory(dir=self.config.state_dir) as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            if names:
                archive = Path(tmp) / "tree.tar"
                self.git("archive", "--format=tar", f"--output={archive}", target)
                with tarfile.open(archive) as tar:
                    tar.extractall(root, filter="data")
            error = None
            try:
                result = self.install(packages, [root / name for name in names], partial)
            except subprocess.TimeoutExpired:
                error = f"uv pip install timed out after {INSTALL_TIMEOUT_SECONDS} s"
            except OSError as exc:
                error = f"uv pip install could not run: {exc}"
            else:
                if result.returncode != 0:
                    error = (result.stderr or result.stdout or f"uv pip install exited {result.returncode}").strip()
        if error is not None:
            _remove_tree(partial)
            return error
        (partial / ".complete").write_text(f"{target}\n", encoding="utf-8")
        partial.replace(env)
        return None

    def activate_env(self, target: str) -> None:
        """Point the runtime site at the target's staged environment.

        The runtime site becomes a symlink, swapped with one rename, so the
        engine sees either the old environment or the new one, never a mix.
        The first switch moves the engine's own directory aside first; it is
        kept as "initial" and never written to again.
        """
        site_path = self.runtime_site
        if site_path is None:
            return
        env = self.env_dir(target)
        if site_path.is_symlink() and site_path.readlink() == env:
            return  # already active (a pass that died after activating)
        if site_path.exists() and not site_path.is_symlink():
            initial = env.parent / "initial"
            if initial.exists():
                _remove_tree(initial)
            site_path.replace(initial)
        link = site_path.parent / f".{site_path.name}.app-sync-link"
        with contextlib.suppress(FileNotFoundError):
            link.unlink()
        link.symlink_to(env, target_is_directory=True)
        link.replace(site_path)
        log.info("runtime site now points at the environment for %s", target[:9])
        self._prune_envs()

    def _prune_envs(self) -> None:
        """Keep the active environment, "initial", and the newest ENVS_KEPT - 1 others.

        Others include environments staged for deploys that were then refused,
        so retries of large installs cannot fill the volume.
        """
        root = self.env_root()
        if not root.is_dir():
            return
        active = self.active_env()
        keep = {"initial", *([active.name] if active is not None else [])}
        staged = sorted(
            (p for p in root.iterdir() if p.is_dir() and p.name not in keep and not p.name.startswith(".")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in staged[ENVS_KEPT - 1 :]:
            _remove_tree(old)

    # ------------------------------------------------------------- conditions

    def record_condition(self, state: Json, condition: str | None, alert: tuple[str, str] | None) -> None:
        """Alert once on each occurrence of a condition and once when it clears.

        An occurrence starts when the condition appears and gets its own ID
        (condition plus start time), so a second outage after a recovery is a
        new event for the hub, not a duplicate of the first.
        """
        previous = state.get("condition")
        if condition != previous:
            occurrence = state.get("occurrence")
            if previous is not None and state.get("alerted") and occurrence:
                queue(
                    state,
                    make_report(
                        f"{SOURCE}:recovered:{occurrence}",
                        "Domovoy app sync recovered",
                        f"The earlier problem ({previous.split(':', 1)[0]}) is gone. "
                        f"Sync of {self.config.branch} is running again.",
                        priority=2,
                    ),
                )
            state["condition"] = condition
            state["alerted"] = False
            state["occurrence"] = None if condition is None else f"{condition}"[:160] + f":{iso(now_utc())}"
        if condition is not None and alert is not None and not state.get("alerted"):
            queue(state, make_report(f"{SOURCE}:{state['occurrence']}", alert[0], alert[1], priority=4))
            state["alerted"] = True

    # ----------------------------------------------------------------- deploy

    def deploy_once(self, state: Json) -> tuple[str | None, tuple[str, str] | None]:  # noqa: PLR0911
        branch_name = self.config.branch
        error = self.fetch()
        if error is not None:
            failures = int(state.get("fetch_failures", 0)) + 1
            state["fetch_failures"] = failures
            log.warning("fetch failed (%d in a row): %s", failures, error)
            if failures < FETCH_FAILURES_BEFORE_ALERT:
                return state.get("condition"), None
            return "fetch-failed", (
                f"Domovoy app sync can't fetch {branch_name}",
                f"git fetch of {self.config.remote} has failed {failures} times in a row, "
                f"so nothing new deploys.\n{error[-800:]}",
            )
        state["fetch_failures"] = 0

        branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        head = self.git("rev-parse", "HEAD").stdout.strip()
        target = self.git("rev-parse", self.tracking_ref).stdout.strip()

        if head == target:
            return None, None
        if self.git("merge-base", "--is-ancestor", target, head, check=False).returncode == 0:
            # HEAD already has the branch plus local commits: nothing to do.
            return None, None

        waiting = self.git("log", "--format=%h %s", "--max-count=10", f"{head}..{target}").stdout.strip()

        # Condition keys name the blocker, not the target: a new commit on the
        # branch while the same blocker remains is not a recovery.
        if branch != branch_name:
            return f"off-branch:{branch or 'detached'}", (
                f"Domovoy app sync skipped: checkout is not on {branch_name}",
                f"The live checkout is on {branch or 'a detached HEAD'} at {head[:9]}, so {branch_name} "
                f"{target[:9]} was not deployed.\nWaiting:\n{waiting}",
            )

        dirty = self.git("status", "--porcelain=v1", "--untracked-files=no").stdout.strip()
        if dirty:
            files = "\n".join(dirty.splitlines()[:15])
            return "dirty", (
                "Domovoy app sync skipped: uncommitted changes",
                f"The live checkout has uncommitted changes, so {branch_name} {target[:9]} was not deployed. "
                "Once they are committed or dropped it deploys on the next pass."
                f"\nChanged:\n{files}\nWaiting:\n{waiting}",
            )

        if self.git("merge-base", "--is-ancestor", head, target, check=False).returncode != 0:
            return "diverged", (
                f"Domovoy app sync skipped: checkout has diverged from {branch_name}",
                f"HEAD {head[:9]} is not an ancestor of origin/{branch_name} {target[:9]}: there are local "
                f"commits {branch_name} doesn't have, or it was rewritten. Nothing was changed; this needs a "
                f"manual rebase or merge.\nWaiting on {branch_name}:\n{waiting}",
            )

        try:
            deps_before, deps_after = self.dependency_inputs(head), self.dependency_inputs(target)
        except (RuntimeError, tomllib.TOMLDecodeError) as exc:
            return "deps-unreadable", (
                "Domovoy app sync skipped: can't read dependencies",
                f"Could not read the dependency files at {target[:9]}, so it was not deployed: {exc}",
            )
        deps_changed = describe_dependency_change(deps_before, deps_after) if deps_before != deps_after else None
        install_enabled = True
        if deps_changed:
            try:
                install_enabled, _ = self.engine_settings()
            except (OSError, ValueError, yaml.YAMLError) as exc:
                return "engine-config-unreadable", (
                    "Domovoy app sync held: engine config unreadable",
                    f"{branch_name} {target[:9]} changes the packages the engine installs at startup, but "
                    f"install_pip_dependencies could not be read from {self.config.engine_config_path}, so it "
                    f"was not deployed: {exc}",
                )

        if deps_changed and install_enabled:
            # Install before merging: code that imports a new package must find
            # it when the engine restarts, and a failed install leaves the
            # running code untouched.
            last = state.get("install_failed")
            if last and last.get("target") == target:
                age = (now_utc() - parse_iso(last["at"])).total_seconds()
                if age < INSTALL_RETRY_SECONDS:
                    return "install-failed", None
            install_error = self.install_dependencies(target, deps_after)
            if install_error is not None:
                state["install_failed"] = {"target": target, "at": iso(now_utc())}
                return "install-failed", (
                    "Domovoy app sync held: package install failed",
                    f"{branch_name} {target[:9]} changes the packages the engine installs at startup, and "
                    f"installing them failed, so it was not deployed. Retried every "
                    f"{INSTALL_RETRY_SECONDS // 60} minutes.\n{deps_changed}\n{install_error[-1200:]}",
                )
            state.pop("install_failed", None)
            log.info("installed dependencies for %s", target[:9])

        # The checkout is shared with people, and the install can take minutes.
        # Check again right before merging that it is still on the branch, at
        # the same HEAD and clean; otherwise leave it for the next pass. Known
        # limit: a person switching to another branch *at the same commit* in
        # the milliseconds between this check and the merge would have that
        # branch fast-forwarded instead. git merge has no compare-and-swap on
        # the branch it updates; closing that window means reimplementing
        # checkout, which the previous revision showed is worse.
        if (
            self.git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip() != branch_name
            or self.git("rev-parse", "HEAD").stdout.strip() != head
            or self.git("status", "--porcelain=v1", "--untracked-files=no").stdout.strip()
        ):
            log.info("checkout changed while preparing %s; deferring to the next pass", target[:9])
            return state.get("condition"), None

        # Journal the deploy before merging. git merge writes the files and the
        # index first and moves the branch last, so if the pass dies part-way
        # reconcile() finds HEAD not at the target and drops the journal.
        state["journal"] = {
            "from": head,
            "to": target,
            "started_at": iso(now_utc()),
            "deps_changed": deps_changed,
            "install_enabled": install_enabled,
            "commits": waiting,
        }
        self.write_state(state)

        merge = self.git(
            "-c", "user.name=domovoy-app-sync",
            "-c", "user.email=domovoy-app-sync@localhost",
            # --no-overwrite-ignore: never replace an ignored live file (config.yml,
            # a backup) with a path the branch starts tracking; the merge aborts.
            "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", target,
            check=False, timeout=120,
        )  # fmt: skip
        if merge.returncode != 0:
            state.pop("journal", None)
            return "merge-failed", (
                "Domovoy app sync failed to fast-forward",
                f"git merge --ff-only {target[:9]} failed and the checkout was left as it was.\n"
                f"{merge.stderr.strip()[-800:]}",
            )

        log.info("deployed %s..%s", head[:9], target[:9])
        return self.reconcile(state) or (None, None)

    def reconcile(self, state: Json) -> tuple[str | None, tuple[str, str] | None] | None:
        """Finish a journaled deploy against the checkout's actual state.

        Applied: fold the range into the pending checks and, when startup
        dependencies changed, activate the staged packages and schedule an
        engine restart. Not applied: drop it. HEAD at the target but the
        checkout unfinished: return a blocking condition; nothing is activated
        or restarted until git status is clean.
        """
        journal = state.get("journal")
        if not journal:
            return None
        target = journal["to"]
        # --is-ancestor exits 0 (yes), 1 (no) or something else on an error.
        # Only a definite "no" drops the journal; an error raises and the
        # journal stays for the next pass, before any new deploy.
        ancestry = self.git("merge-base", "--is-ancestor", target, "HEAD", check=False)
        if ancestry.returncode == 1:
            log.info("journaled deploy of %s was not applied; dropping it", target[:9])
            state.pop("journal", None)
            return None
        if ancestry.returncode != 0:
            msg = (
                f"can't tell whether {target[:9]} was merged (git merge-base exit {ancestry.returncode}): "
                f"{ancestry.stderr.strip()[:300]}"
            )
            raise RuntimeError(msg)
        # HEAD at the target is necessary but not sufficient: before any
        # package is activated or the engine restarted, git's own view must
        # show a finished checkout (no index.lock, files and index match HEAD).
        lock = Path(self.git("rev-parse", "--absolute-git-dir").stdout.strip()) / "index.lock"
        dirty = self.git("status", "--porcelain=v1", "--untracked-files=no").stdout.strip()
        if lock.exists() or dirty:
            problem = (
                "git's index.lock is present"
                if lock.exists()
                else ("the files and index do not match it:\n" + "\n".join(dirty.splitlines()[:15]))
            )
            return "update-unfinished", (
                f"Domovoy app sync: checkout at {target[:9]} is not finished",
                f"{self.config.branch} is at {target[:9]}, but {problem}\nNew packages were not activated and "
                "the engine was not restarted. app-sync finishes the deploy once git status is clean.",
            )
        branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        if branch != self.config.branch:
            # The documented same-commit race, for every deploy (code-only too):
            # say so, loudly, once.
            queue(
                state,
                make_report(
                    f"{SOURCE}:wrong-branch:{target}",
                    f"Domovoy app sync deployed {target[:9]} onto {branch or 'a detached HEAD'}",
                    f"The checkout switched from {self.config.branch} to {branch or 'a detached HEAD'} while "
                    f"{target[:9]} was being merged, so that branch moved instead of {self.config.branch}. "
                    "The engine runs what is checked out; check the branches.",
                    priority=4,
                ),
            )
        span = f"{journal['from'][:9]}..{target[:9]}"
        if journal.get("deps_changed") and not journal.get("install_enabled", True):
            # The engine itself would not install these (install_pip_dependencies
            # is off), so neither does app-sync, and a restart would not help.
            queue(
                state,
                make_report(
                    f"{SOURCE}:packages-not-installed:{target}",
                    "Domovoy apps deployed: packages not installed",
                    f"Deployed {span}, which changes the packages the engine installs at startup. "
                    "install_pip_dependencies is off in the engine config, so they were not installed and "
                    f"the engine was not restarted.\n{journal['deps_changed']}",
                    priority=3,
                ),
            )
        elif journal.get("deps_changed"):
            # The code is in place: now, and only now, the engine may see the
            # packages for it, for exactly what is checked out.
            blocked = self._activate_for_checkout(state, target)
            if blocked is not None:
                return blocked
            self._schedule_restart(state, journal, span)
        # Each app module carries the start of the latest deploy that changed
        # it, so a reload of an earlier version never verifies a later one.
        earlier = state.get("verify") or {}
        files = dict(earlier.get("files") or {})
        for name in self.reloadable_files(journal["from"], target):
            files[name] = {"since": journal["started_at"], "status": None, "evidence": None}
        if state.get("restart") and state["restart"]["to"] == target:
            # The restart's outcome is part of this deploy's result even when no
            # app module changed; handle_restart settles this entry.
            files[RESTART_ENTRY] = {"since": journal["started_at"], "status": None, "evidence": None}
        state["verify"] = {
            "from": earlier.get("from", journal["from"]),
            "to": target,
            "started_at": journal["started_at"],
            "files": files,
            "reported": list(earlier.get("reported") or []),
        }
        state["last_deployed"] = target
        state["last_deployed_at"] = journal["started_at"]
        state.pop("journal", None)
        self.write_state(state)
        return None

    def _activate_for_checkout(self, state: Json, target: str) -> tuple[str | None, tuple[str, str] | None] | None:
        """Activate the packages for the revision actually checked out.

        The environment staged before the merge is for the target on the
        configured branch. If the checkout is on another branch, or a person
        committed on top before this ran (is-ancestor accepts both), its
        dependencies may differ: derive and stage the environment for the
        actual HEAD instead. Their work is never touched.
        """
        branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        head = self.git("rev-parse", "HEAD").stdout.strip()
        if branch == self.config.branch and head == target:
            self.activate_env(target)
            return None
        last = state.get("install_failed")
        if (
            last
            and last.get("target") == head
            and (now_utc() - parse_iso(last["at"])).total_seconds() < INSTALL_RETRY_SECONDS
        ):
            return "install-failed", None
        try:
            error = self.install_dependencies(head, self.dependency_inputs(head))
        except (RuntimeError, tomllib.TOMLDecodeError) as exc:
            error = f"could not read the dependency files at {head[:9]}: {exc}"
        if error is not None:
            state["install_failed"] = {"target": head, "at": iso(now_utc())}
            return "install-failed", (
                "Domovoy app sync held: package install failed",
                f"{target[:9]} was deployed and the checkout is now at {head[:9]}"
                f"{f' on {branch}' if branch else ''}. Installing the packages for {head[:9]} failed, so none "
                f"were activated and the engine was not restarted. Retried every "
                f"{INSTALL_RETRY_SECONDS // 60} minutes.\n{error[-1200:]}",
            )
        state.pop("install_failed", None)
        # The install can take minutes: the checkout may have moved or been
        # edited meanwhile. Activate only if it is still exactly, and cleanly,
        # what was staged for. A dirty tree is reported by the next pass's
        # unfinished-checkout check, which keeps the journal until it is clean.
        now_branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        now_head = self.git("rev-parse", "HEAD").stdout.strip()
        dirty = self.git("status", "--porcelain=v1", "--untracked-files=no").stdout.strip()
        dirty = dirty or (Path(self.git("rev-parse", "--absolute-git-dir").stdout.strip()) / "index.lock").exists()
        if (now_branch, now_head) != (branch, head) or dirty:
            log.info(
                "checkout %s during the install for %s; not activating, checking again on the next pass",
                "changed" if dirty else f"moved to {now_head[:9]}", head[:9],
            )  # fmt: skip
            return state.get("condition"), None
        log.info("checkout moved to %s after the merge; activating its packages instead of %s", head[:9], target[:9])
        self.activate_env(head)
        return None

    def _schedule_restart(self, state: Json, journal: Json, span: str) -> None:
        target = journal["to"]
        restart = state.get("restart") or {}
        state["restart"] = {
            "from": restart.get("from", journal["from"]),
            "to": target,
            "deps_changed": "\n".join(x for x in (restart.get("deps_changed"), journal["deps_changed"]) if x),
            # The restart must start after the newest deploy that needs it.
            "deployed_at": journal["started_at"],
            "requested_at": None,
            "manual": self.request_restart is None,
        }
        if self.request_restart is None:
            # Nobody here can restart the engine. Ask a person, and keep the
            # restart check open (without a deadline) until the engine is seen
            # starting after this deploy: the old interpreter is still running.
            queue(
                state,
                make_report(
                    f"{SOURCE}:restart-needed:{target}",
                    "Domovoy apps deployed: restart needed",
                    f"Deployed {span}, which changes what the engine installs at startup. The packages are "
                    "installed, but code that imports them needs an engine restart, and app-sync is not "
                    f"running under domovoy supervise.\n{journal['deps_changed']}\nCommits:\n{journal['commits']}",
                    priority=4,
                ),
            )
            log.warning("dependency inputs changed in %s and no supervisor: restart needed", span)
            return
        log.info("dependency inputs changed in %s: engine restart scheduled", span)

    # -------------------------------------------------------- restart + check

    def handle_restart(self, state: Json) -> None:
        """Request a scheduled restart and confirm the engine came back healthy.

        Supervised: ask the supervisor, resend if ignored, and report it as
        unverified after VERIFY_DEADLINE_SECONDS. Manual (no supervisor): only
        watch for an engine start after the deploy; a person was asked to
        restart, so there is no deadline, and the deploy is not verified until
        the engine is seen running the new packages.
        """
        restart = state.get("restart")
        if not restart:
            return
        span = f"{restart['from'][:9]}..{restart['to'][:9]}"
        now = now_utc()
        manual = bool(restart.get("manual"))
        if not manual and self.request_restart is None:
            manual = restart["manual"] = True
        if not manual and restart["requested_at"] is None:
            restart["requested_at"] = iso(now)
            restart["sent_at"] = iso(now)
            self.write_state(state)
            log.info("requesting engine restart for %s", span)
            self.request_restart()  # type: ignore[misc]
            return
        # The restart must begin after the request (supervised) or after the
        # newest deploy that needs it (manual).
        floor = parse_iso(restart["deployed_at"] if manual else restart["requested_at"])
        reason = None
        try:
            health = self.healthz()
            started = now - datetime.timedelta(seconds=float(health["uptime_s"]))
        except Exception as exc:
            reason = f"the engine's /healthz did not answer: {type(exc).__name__}: {str(exc)[:300]}"
        else:
            if started < floor:
                reason = "the engine has not restarted since the deploy"
                if (
                    not manual
                    and (now - parse_iso(restart.get("sent_at") or restart["requested_at"])).total_seconds()
                    >= RESTART_RESEND_SECONDS
                ):
                    restart["sent_at"] = iso(now)
                    log.info("engine has not restarted yet; asking again")
                    self.request_restart()  # type: ignore[misc]
            elif (now - started).total_seconds() < STARTUP_SETTLE_SECONDS:
                reason = "the engine is still starting"
            else:
                reason = self._check_apps_after_restart(state, restart, span, floor)
                if reason is None:
                    return
        if manual:
            log.info("waiting for a manual engine restart for %s: %s", span, reason)
            return
        waited = (now - floor).total_seconds()
        if waited < VERIFY_DEADLINE_SECONDS:
            log.info("waiting for engine restart for %s (%.0f s): %s", span, waited, reason)
            return
        queue(
            state,
            make_report(
                f"{SOURCE}:restart-unverified:{restart['to']}:{restart['requested_at']}",
                f"Domovoy apps deploy {restart['to'][:9]}: restart unverified",
                f"Deployed {span} and asked for an engine restart to load new packages, but after "
                f"{waited / 60:.0f} minutes it is not confirmed: {reason}.\n{restart['deps_changed']}",
                priority=4,
            ),
        )
        self._settle_after_restart(state, floor, {}, "unverified")
        state.pop("restart", None)

    def _check_apps_after_restart(
        self,
        state: Json,
        restart: Json,
        span: str,
        floor: datetime.datetime,
    ) -> str | None:
        """None once the restart is settled (verified or reported); else why not yet.

        A restart re-imports every app file. Each changed app file that still
        exists must have registered at least one app, and none of its apps may
        be FAILED: an app file that raises before registering has no apps at
        all, so a healthy neighbour never vouches for it.
        """
        try:
            apps = self.graphql(APPS_QUERY, {}).get("applications")
        except Exception as exc:
            return f"the app list could not be read: {type(exc).__name__}: {str(exc)[:300]}"
        if not isinstance(apps, list):
            return "the engine's answer has no applications list"
        starting = sorted(a["appName"] for a in apps if a.get("status") in {"created", "initializing"})
        if starting:
            return f"{len(starting)} apps are still starting: {', '.join(starting[:10])}"
        try:
            _, suffix = self.engine_settings()
        except (OSError, ValueError, yaml.YAMLError) as exc:
            return f"the engine config could not be read: {exc}"
        root = str(self.config.repo).rstrip("/") + "/"
        by_file: dict[str, list[Json]] = {}
        for app in apps:
            by_file.setdefault(str(app.get("filepath") or "").removeprefix(root), []).append(app)
        failed = sorted(a["appName"] for a in apps if a.get("status") == "failed")
        verdicts: dict[str, str] = {}
        missing: list[str] = []
        pending = state.get("verify") or {}
        for name, entry in (pending.get("files") or {}).items():
            # Every changed app file the restart covers is judged in the new
            # process, whatever its hot reload in the old one showed: a module
            # can reload fine and still fail at a cold start.
            if name == RESTART_ENTRY or parse_iso(entry["since"]) > floor:
                continue
            if not name.endswith(f"{suffix}.py"):
                continue  # helpers are judged by reload history, not by this restart
            if not (self.config.repo / name).exists():
                verdicts[name] = "ok"  # deleted: nothing to load
                continue
            mine = by_file.get(name, [])
            if not mine:
                missing.append(name)
                verdicts[name] = "failed"
            elif any(a.get("status") == "failed" for a in mine):
                verdicts[name] = "failed"
            else:
                verdicts[name] = "ok"
        if failed or missing:
            lines = [f"{len(failed)} apps are FAILED:", *failed[:20]] if failed else []
            if missing:
                lines += ["These changed app files registered no apps (they failed before registering):", *missing[:20]]
            queue(
                state,
                make_report(
                    f"{SOURCE}:restart-failed:{restart['to']}:{restart.get('requested_at') or restart['deployed_at']}",
                    f"Domovoy apps deploy {restart['to'][:9]}: apps failed after restart",
                    f"Deployed {span} and the engine restarted to load new packages.\n"
                    + "\n".join(lines)
                    + f"\n{restart['deps_changed']}",
                    priority=4,
                ),
            )
            log.warning("restart for %s: %d apps failed, %d app files missing", span, len(failed), len(missing))
            self._settle_after_restart(state, floor, verdicts, "failed")
        else:
            log.info("restart for %s verified: %d apps running", span, len(apps))
            self._settle_after_restart(state, floor, verdicts, "ok")
        state.pop("restart", None)
        return None

    @staticmethod
    def _settle_after_restart(state: Json, floor: datetime.datetime, verdicts: dict[str, str], restart: str) -> None:
        """Record the restart's own outcome and the app files it decided.

        Helper modules are left to the reload history and its deadline: a
        restart does not show that any app imported them.
        """
        pending = state.get("verify")
        if not pending:
            return
        files = pending["files"]
        if RESTART_ENTRY in files and files[RESTART_ENTRY]["status"] is None:
            files[RESTART_ENTRY]["status"] = restart
        for name, status in verdicts.items():
            entry = files.get(name)
            if entry is None or parse_iso(entry["since"]) > floor:
                continue
            # The restart decides; an earlier failure stays failed (it was
            # already reported), an earlier ok does not survive a cold-start failure.
            if entry["status"] != "failed":
                entry["status"] = status

    # ----------------------------------------------------------- reload check

    def reloadable_files(self, old: str, new: str) -> set[str]:
        """App modules the range adds, changes or deletes.

        The engine watches only *.py under its app path and records one reload
        event per changed or deleted file. Other files produce none.
        """
        out = self.git_paths("diff", "-z", "--name-only", "--no-renames", old, new)
        prefix = f"{self.config.app_dir}/"
        return {name for name in out if name.startswith(prefix) and name.endswith(".py")}

    def names(self, trigger_files: list[str], files: Json) -> set[str]:
        """Pending modules named by these reload trigger paths, by exact path."""
        root = str(self.config.repo).rstrip("/") + "/"
        relative = {t.removeprefix(root) for t in trigger_files if t.startswith(root)}
        return {name for name in files if name in relative}

    def apply_history(self, pending: Json, reloads: list[Json]) -> list[tuple[Json, set[str], list[str]]]:
        """Fold reload events into the per-module evidence kept in state.json.

        A module's evidence is the newest reload that names it and started at
        or after the deploy that last changed it (both clocks are the
        container's). That reload decides the module: "ok" when it reloaded
        code, "failed" on a problem, "noop" when the engine reloaded nothing for
        it (no app imports it): a noop is not evidence that the code loaded.
        Evidence persists across passes, so a reload that later drops out of
        the 50-event window still counts. Returns failures not reported before.
        """
        files = pending["files"]
        fresh = []
        for event in sorted(reloads, key=lambda e: (parse_iso(e["timestamp"]), e["reloadId"])):
            at = parse_iso(event["timestamp"])
            hit = {
                name
                for name in self.names(event.get("triggerFiles") or [], files)
                if name != RESTART_ENTRY
                and files[name]["status"] in {None, "ok", "failed", "noop"}
                and at >= parse_iso(files[name]["since"])
                and (files[name]["evidence"] is None or at >= parse_iso(files[name]["evidence"]))
            }
            if not hit:
                continue
            problems = event_problems(event)
            outcome = "failed" if problems else "noop" if event.get("outcome") == "noop" else "ok"
            for name in hit:
                files[name].update(status=outcome, evidence=event["timestamp"])
            if problems and event_key(event) not in pending["reported"]:
                pending["reported"].append(event_key(event))
                fresh.append((event, hit, problems))
        return fresh

    @staticmethod
    def history_gap(pending: Json, reloads: list[Json]) -> bool:
        """Tell whether a full history window starts after the oldest waiting module."""
        waiting = [
            parse_iso(f["since"]) for n, f in pending["files"].items() if f["status"] is None and n != RESTART_ENTRY
        ]
        if not waiting or len(reloads) < RELOAD_HISTORY_LIMIT:
            return False
        return min(parse_iso(e["timestamp"]) for e in reloads) > min(waiting)

    def verify(self, state: Json) -> None:
        """Check the pending deploy against the engine's reload history.

        Each changed module needs a clean reload since the deploy that last
        changed it, or an engine restart requested after that deploy. The
        deploy is verified (last_verified) only when every module is ok.
        """
        pending = state.get("verify")
        if not pending:
            return
        span = f"{pending['from'][:9]}..{pending['to'][:9]}"
        files = pending.get("files") or {}
        if not files:
            log.info("verified %s: no app modules changed, nothing to reload", span)
            state["last_verified"] = pending["to"]
            state.pop("verify", None)
            return
        # No global settle gate: a steady stream of new deploys must not keep
        # earlier modules from being judged or expired. History is read every
        # pass; a module only needs a reload since its own deploy. The settle
        # time only delays the first read after a deploy.
        if all(
            (now_utc() - parse_iso(f["since"])).total_seconds() < RELOAD_SETTLE_SECONDS
            for f in files.values()
            if f["status"] is None
        ):
            self.close_if_done(state)
            return
        reloads: list[Json] | None = None
        read_error = None
        try:
            reloads = self.graphql(RELOADS_QUERY, {"limit": RELOAD_HISTORY_LIMIT}).get("recentReloads")
            if not isinstance(reloads, list):
                reloads = None
                read_error = "The engine's answer has no recentReloads list."
        except Exception as exc:
            read_error = (
                f"The engine's reload history could not be read.\nLast error: {type(exc).__name__}: {str(exc)[:600]}"
            )
            log.warning("reload history unreadable for %s: %s", span, exc)
        if reloads is not None:
            for event, hit, problems in self.apply_history(pending, reloads):
                shown = "\n".join(problems[:8])
                more = f"\n(+{len(problems) - 8} more)" if len(problems) > 8 else ""
                queue(
                    state,
                    make_report(
                        f"{SOURCE}:reload-failed:{pending['to']}:{event_key(event)}",
                        f"Domovoy apps deploy {pending['to'][:9]} failed to reload",
                        f"Deployed {span}. The engine reported for {', '.join(sorted(hit))}:\n{shown}{more}",
                        priority=4,
                    ),
                )
                log.warning("reload problem after %s: reload #%s", span, event["reloadId"])
        self.finish_or_expire(state, pending, span, read_error, reloads)

    def finish_or_expire(
        self,
        state: Json,
        pending: Json,
        span: str,
        read_error: str | None,
        reloads: list[Json] | None,
    ) -> None:
        """Close the check once every module has an outcome; expire overdue modules.

        Each waiting module's deadline runs from the deploy that last changed
        it, so later merges neither postpone nor reset it.
        """
        files = pending["files"]
        now = now_utc()
        expired = sorted(
            name
            for name, f in files.items()
            if name != RESTART_ENTRY  # handle_restart owns the restart's deadline
            and f["status"] is None
            and (now - parse_iso(f["since"])).total_seconds() >= VERIFY_DEADLINE_SECONDS
        )
        if expired:
            oldest = min(parse_iso(files[name]["since"]) for name in expired)
            waited = (now - oldest).total_seconds()
            shown = "\n".join(expired[:10])
            if read_error is not None:
                reason = f"{read_error}\nModules without a confirmed reload:\n{shown}"
            else:
                reason = f"The engine has not recorded a reload for {len(expired)} changed app modules:\n{shown}"
                if reloads is not None and self.history_gap(pending, reloads):
                    reason += (
                        f"\nThe engine keeps only its last {RELOAD_HISTORY_LIMIT} reloads and the oldest one "
                        "returned is newer than these deploys, so a reload of these modules may have dropped "
                        "out of the history unseen."
                    )
            queue(
                state,
                make_report(
                    f"{SOURCE}:unverified:{pending['to']}:{iso(oldest)}",
                    f"Domovoy apps deploy {pending['to'][:9]} unverified",
                    f"Deployed {span}, but after {waited / 60:.0f} minutes whether the new code loaded is "
                    f"unknown. {reason}",
                    priority=4,
                ),
            )
            for name in expired:
                files[name]["status"] = "unverified"
            log.warning("unverified after the deadline in %s: %d modules", span, len(expired))
        self.close_if_done(state)

    @staticmethod
    def close_if_done(state: Json) -> None:
        pending = state.get("verify")
        if not pending:
            return
        statuses = {f["status"] for f in pending["files"].values()}
        if None in statuses:
            return
        if statuses <= {"ok"}:  # every module ok, or none to check
            log.info("verified %s..%s", pending["from"][:9], pending["to"][:9])
            state["last_verified"] = pending["to"]
        elif statuses <= {"ok", "noop"}:
            # Nothing failed, but some changed modules are not loaded by any app,
            # so there is no evidence their code runs. Not verified, not failed.
            unloaded = sorted(n for n, f in pending["files"].items() if f["status"] == "noop")
            log.info("deployed %s..%s; not loaded by any app: %s", pending["from"][:9], pending["to"][:9], unloaded)
            state["last_not_loaded"] = {"to": pending["to"], "files": unloaded}
        else:
            log.warning("closed %s..%s without verification: %s", pending["from"][:9], pending["to"][:9], statuses)
            state["last_failed"] = pending["to"]
        state.pop("verify", None)

    # ------------------------------------------------------------------- pass

    def run_once(self) -> None:
        state = self.read_state()
        try:
            blocked = self.reconcile(state)
            condition, alert = blocked if blocked is not None else self.deploy_once(state)
            self.record_condition(state, condition, alert)
            self.write_state(state)
            # Read hot-reload history before a restart wipes the engine's
            # in-memory history, then handle the restart.
            self.verify(state)
            self.write_state(state)
            self.handle_restart(state)
            self.close_if_done(state)
            # Only a pass that got through every stage clears the crash marker,
            # so the same failure in any stage alerts once, not every pass.
            state.pop("crash", None)
            self.write_state(state)
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}"
            log.exception("app-sync pass failed")
            if state.get("crash") != text:
                state["crash"] = text
                queue(
                    state,
                    make_report(
                        f"{SOURCE}:crash:{iso(now_utc())}",
                        "Domovoy app sync failed",
                        f"An app-sync pass failed unexpectedly and is retried: {text[-1500:]}",
                        priority=4,
                    ),
                )
        finally:
            self.flush_outbox(state)
            self.write_state(state)


def signal_supervisor(pid: int) -> Callable[[], None]:
    def request() -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGUSR1)

    return request

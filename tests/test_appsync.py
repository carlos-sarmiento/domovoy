"""App-sync deploys, checks and reports against real Git repos.

Each test builds a bare origin, a clone to push from, and the live checkout
app-sync manages. The engine (GraphQL, /healthz), the event hub, the package install
and the supervisor signal are fakes; time is a fake clock.
"""

from __future__ import annotations

import datetime
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from domovoy.appsync import sync as sync_mod
from domovoy.appsync.config import AppSyncConfig, AppSyncConfigError, load_config
from domovoy.appsync.supervisor import Supervisor
from domovoy.appsync.sync import AppSync

T0 = datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.UTC)
LIVE_CONFIG = "app_suffix: _apps\ninstall_pip_dependencies: true\n"


def run(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(work: Path, files: dict[str, str | None], message: str) -> str:
    for name, text in files.items():
        path = work / name
        if text is None:
            path.unlink()
            run("git", "rm", "-q", "--cached", name, cwd=work) if False else None
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    run("git", "add", "-A", *files, cwd=work)
    run("git", "commit", "-q", "-m", message, cwd=work)
    run("git", "push", "-q", "origin", "HEAD:master", cwd=work)
    return run("git", "rev-parse", "HEAD", cwd=work)


class FakeEngine:
    def __init__(self, world: World) -> None:
        self.world = world
        self.reloads: list[dict[str, Any]] = []
        self.apps: list[dict[str, str]] = [{"appName": "lights", "status": "running", "filepath": "/x/lights_apps.py"}]
        self.started_at = T0 - datetime.timedelta(days=1)
        self.down = False
        self.next_id = 1

    def reload(
        self, *names: str, outcome: str = "ok", failed: str | None = None, at: datetime.datetime | None = None
    ) -> None:
        when = at or self.world.now
        self.reloads.append({
            "reloadId": self.next_id,
            "timestamp": when.isoformat().replace("+00:00", "Z"),
            "triggerFiles": [f"{self.world.live}/{n}" for n in names],
            "outcome": outcome,
            "oldCodeStillRunning": outcome == "aborted",
            "firstErrorLine": "SyntaxError: invalid syntax" if outcome == "aborted" else None,
            "summary": outcome,
            "appOutcomes": [{"appName": failed, "status": "failed", "firstErrorLine": "KeyError: x"}] if failed else [],
        })  # fmt: skip
        self.next_id += 1

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if self.down:
            raise ConnectionRefusedError("engine down")
        if "recentReloads" in query:
            return {"recentReloads": self.reloads[-variables["limit"] :]}
        return {"applications": self.apps}

    def healthz(self) -> dict[str, Any]:
        if self.down:
            raise ConnectionRefusedError("engine down")
        return {"uptime_s": (self.world.now - self.started_at).total_seconds()}


class World:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = T0
        monkeypatch.setattr(sync_mod, "now_utc", lambda: self.now)
        self.origin = tmp / "origin.git"
        self.work = tmp / "work"
        self.live = tmp / "live"
        self.state = tmp / "state"
        self.state.mkdir()
        # The engine's runtime site, with what its own startup install put there.
        self.site = tmp / "runtime-site" / "py3.14"
        self.site.mkdir(parents=True)
        (self.site / "requests.py").write_text("VERSION = 'old'\n")
        run("git", "init", "-q", "--bare", "-b", "master", str(self.origin), cwd=tmp)
        run("git", "clone", "-q", str(self.origin), str(self.work), cwd=tmp)
        for repo in (self.work,):
            run("git", "config", "user.email", "t@example.com", cwd=repo)
            run("git", "config", "user.name", "t", cwd=repo)
        commit(
            self.work,
            {
                ".gitignore": "config.yml\nstorage/\n",
                "pyproject.toml": '[project]\nname = "apps"\nversion = "1"\ndependencies = ["requests"]\n',
                "apps/a.py": "A = 1\n",
                "apps/b.py": "B = 1\n",
            },
            "base",
        )
        run("git", "clone", "-q", "-b", "master", str(self.origin), str(self.live), cwd=tmp)
        run("git", "config", "user.email", "live@example.com", cwd=self.live)
        run("git", "config", "user.name", "live", cwd=self.live)
        (self.live / "config.yml").write_text(LIVE_CONFIG)
        self.engine = FakeEngine(self)
        self.sent: list[dict[str, Any]] = []
        self.event_webhook_up = True
        self.installs: list[tuple[list[str], list[str]]] = []
        self.install_hook: Any = None
        self.install_rc = 0
        self.restarts = 0
        self.supervised = True
        self.sync = self.make()

    def make(self) -> AppSync:
        config = AppSyncConfig(
            remote=str(self.origin),
            branch="master",
            ssh_key=self.state / "key",
            known_hosts=self.state / "known_hosts",
            state_dir=self.state,
            event_webhook_url="http://events.invalid",
            event_webhook_token_file=self.state / "token",
            repo=self.live,
        )
        return AppSync(
            config,
            graphql=self.engine.graphql,
            healthz=self.engine.healthz,
            publish=self.publish,
            install=self.install,
            request_restart=self.restart if self.supervised else None,
            runtime_site=self.site,
        )

    def publish(self, report: dict[str, Any]) -> bool:
        if not self.event_webhook_up:
            return False
        self.sent.append(report)
        return True

    def install(self, packages: list[str], files: list[Path], target: Path) -> subprocess.CompletedProcess[str]:
        # Like uv, resolve -r/-c includes relative to the file that names them.
        for f in files:
            for line in f.read_text().splitlines():
                if line.startswith(("-r ", "-c ")):
                    assert (f.parent / line[3:].strip()).is_file(), f"{line} not beside {f}"
        assert target.is_dir()
        assert self.site.resolve() != target.resolve()  # never into the live environment
        (target / "requests.py").write_text("VERSION = 'new'\n")
        self.installs.append((packages, [f.read_text() for f in files]))
        if self.install_hook is not None:
            self.install_hook()
        return subprocess.CompletedProcess(
            [], self.install_rc, "", "no matching distribution" if self.install_rc else ""
        )

    def restart(self) -> None:
        self.restarts += 1

    def advance(self, seconds: float) -> None:
        self.now += datetime.timedelta(seconds=seconds)

    def pass_(self, after: float = 0) -> None:
        self.advance(after)
        self.sync.run_once()

    def head(self) -> str:
        return run("git", "rev-parse", "HEAD", cwd=self.live)

    def state_json(self) -> dict[str, Any]:
        return self.sync.read_state()

    def ids(self) -> list[str]:
        return [r["event_id"].removeprefix("domovoy_app_sync:") for r in self.sent]


@pytest.fixture
def w(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


# --------------------------------------------------------------------- deploy


def test_nothing_new_is_quiet(w: World) -> None:
    before = w.head()
    w.pass_()
    assert w.head() == before
    assert w.sent == []


def test_app_change_deploys_and_verifies_on_clean_reload(w: World) -> None:
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    assert w.head() == target
    assert w.state_json()["verify"]["files"]["apps/a.py"]["status"] is None
    w.advance(5)
    w.engine.reload("apps/a.py")
    w.pass_(after=30)
    assert w.state_json()["last_verified"] == target
    assert w.sent == []
    assert w.installs == []
    assert w.restarts == 0


def test_dirty_tree_skips_alerts_once_and_recovers(w: World) -> None:
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    (w.live / "apps/b.py").write_text("B = local\n")
    before = w.head()
    w.pass_()
    w.pass_(after=45)
    assert w.head() == before
    assert len(w.sent) == 1
    assert w.ids()[0].startswith("dirty:")
    assert target[:9] in w.sent[0]["message"]
    run("git", "checkout", "-q", "--", "apps/b.py", cwd=w.live)
    w.pass_(after=45)
    assert w.head() == target
    assert w.ids()[1].startswith("recovered:dirty:")


def test_untracked_and_ignored_files_survive(w: World) -> None:
    (w.live / "notes.txt").write_text("mine\n")
    (w.live / "storage").mkdir()
    (w.live / "storage" / "db").write_text("data\n")
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    assert (w.live / "notes.txt").read_text() == "mine\n"
    assert (w.live / "storage" / "db").read_text() == "data\n"
    assert (w.live / "config.yml").read_text() == LIVE_CONFIG


def test_local_commit_ahead_is_left_alone(w: World) -> None:
    (w.live / "apps/c.py").write_text("C = 1\n")
    run("git", "add", "apps/c.py", cwd=w.live)
    run("git", "commit", "-q", "-m", "local", cwd=w.live)
    ahead = w.head()
    w.pass_()
    assert w.head() == ahead
    assert w.sent == []


def test_diverged_checkout_is_not_touched(w: World) -> None:
    (w.live / "apps/c.py").write_text("C = 1\n")
    run("git", "add", "apps/c.py", cwd=w.live)
    run("git", "commit", "-q", "-m", "local", cwd=w.live)
    local = w.head()
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    assert w.head() == local
    assert w.ids()[0].startswith("diverged:")
    assert local[:9] in w.sent[0]["message"]


def test_ignored_live_file_blocks_merge_without_changing_it(w: World) -> None:
    run("git", "rm", "-q", "--cached", ".gitignore", cwd=w.work) if False else None
    (w.work / ".gitignore").write_text("storage/\n")
    target = commit(w.work, {"config.yml": "upstream: true\n", ".gitignore": "storage/\n"}, "track config")
    before = w.head()
    w.pass_()
    assert w.head() == before
    assert (w.live / "config.yml").read_text() == LIVE_CONFIG
    assert w.ids()[0].startswith("merge-failed:")
    assert target[:9] in w.sent[0]["message"]
    assert "journal" not in w.state_json()
    assert "verify" not in w.state_json()


def test_fetch_failures_alert_after_three_and_each_outage_is_its_own_event(w: World) -> None:
    good = w.origin
    w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "remote": str(good) + "-missing"})
    for _ in range(4):
        w.pass_(after=45)
    assert [i.split(":")[0] for i in w.ids()] == ["fetch-failed"]
    w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "remote": str(good)})
    w.pass_(after=45)
    w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "remote": str(good) + "-missing"})
    for _ in range(3):
        w.pass_(after=45)
    w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "remote": str(good)})
    w.pass_(after=45)
    kinds = [i.split(":")[0] for i in w.ids()]
    assert kinds == ["fetch-failed", "recovered", "fetch-failed", "recovered"]
    assert len(set(w.ids())) == 4


# ----------------------------------------------------------------- reload check


def test_aborted_reload_is_reported_and_closes_failed(w: World) -> None:
    target = commit(w.work, {"apps/a.py": "A = (\n"}, "broken")
    w.pass_()
    w.advance(2)
    w.engine.reload("apps/a.py", outcome="aborted")
    w.pass_(after=30)
    assert w.ids() == [f"reload-failed:{target}:{w.engine.reloads[0]['timestamp']}#1"]
    assert "SyntaxError" in w.sent[0]["message"]
    state = w.state_json()
    assert state["last_failed"] == target
    assert state.get("last_verified") != target


def test_reload_before_the_deploy_does_not_count(w: World) -> None:
    w.engine.reload("apps/a.py", at=T0 - datetime.timedelta(seconds=1))
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    w.pass_(after=30)
    assert "verify" in w.state_json()
    w.pass_(after=600)
    assert w.ids() == [f"unverified:{target}:{sync_mod.iso(T0)}"]


def test_nested_path_with_same_suffix_does_not_count(w: World) -> None:
    target = commit(w.work, {"apps/a.py": "A = 2\n", "apps/sub/apps/a.py": "X = 1\n"}, "nested")
    w.pass_()
    w.advance(2)
    w.engine.reload("apps/sub/apps/a.py")
    w.pass_(after=30)
    files = w.state_json()["verify"]["files"]
    assert files["apps/sub/apps/a.py"]["status"] == "ok"
    assert files["apps/a.py"]["status"] is None


def test_unrelated_merge_does_not_postpone_a_waiting_module(w: World) -> None:
    first = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    w.advance(540)
    commit(w.work, {"README.md": "docs\n"}, "docs")
    w.pass_()
    w.pass_(after=61)
    assert any(i.startswith("unverified:") for i in w.ids())


def test_unreadable_history_is_never_a_pass(w: World) -> None:
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    w.engine.down = True
    w.pass_(after=30)
    assert w.sent == []
    w.pass_(after=600)
    assert w.ids()[0].startswith(f"unverified:{target}")
    assert "could not be read" in w.sent[0]["message"]
    assert w.state_json().get("last_verified") != target


def test_docs_only_range_passes_at_once(w: World) -> None:
    target = commit(w.work, {"README.md": "docs\n"}, "docs")
    w.pass_()
    assert w.state_json()["last_verified"] == target


# ------------------------------------------------------------ dependencies


def test_dependency_change_installs_first_then_restarts_and_verifies(w: World) -> None:
    w.engine.reload("apps/a.py", at=T0 - datetime.timedelta(hours=1))
    target = commit(
        w.work,
        {
            "pyproject.toml": '[project]\nname = "apps"\nversion = "1"\ndependencies = ["requests", "rich"]\n',
            "apps/requirements.txt": "httpx\n",
            "apps/a.py": "import rich\n",
        },
        "rich",
    )
    w.pass_()
    assert w.head() == target
    assert w.installs == [(["requests", "rich"], ["httpx\n"])]
    assert w.restarts == 1
    assert w.state_json()["restart"]["requested_at"] == sync_mod.iso(T0)
    # The file watcher reloads a.py, then the engine restarts 20 s in.
    w.advance(1)
    w.engine.reload("apps/a.py")
    w.advance(19)
    w.engine.started_at = w.now
    w.engine.apps = [{"appName": "lights", "status": "initializing"}]
    w.pass_(after=40)
    assert "restart" in w.state_json()
    w.engine.apps = [{"appName": "lights", "status": "running"}]
    w.pass_(after=10)
    state = w.state_json()
    assert "restart" not in state
    assert state["last_verified"] == target
    assert w.sent == []
    assert w.restarts == 1


def test_install_failure_holds_deploy_and_retries_later(w: World) -> None:
    before = w.head()
    target = commit(
        w.work,
        {"pyproject.toml": '[project]\nname = "apps"\nversion = "1"\ndependencies = ["nope-not-a-package"]\n'},
        "bad dep",
    )
    w.install_rc = 1
    w.pass_()
    assert w.head() == before
    assert w.ids()[0].startswith("install-failed:")
    assert target[:9] in w.sent[0]["message"]
    assert "no matching distribution" in w.sent[0]["message"]
    w.pass_(after=45)
    assert len(w.installs) == 1  # not retried inside the window
    w.install_rc = 0
    w.pass_(after=600)
    assert len(w.installs) == 2
    assert w.head() == target
    assert w.ids()[1].startswith("recovered:install-failed:")
    assert w.restarts == 1


def test_apps_failed_after_restart_are_reported(w: World) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.pass_()
    w.advance(5)
    w.engine.started_at = w.now
    w.engine.apps = [{"appName": "lights", "status": "running"}, {"appName": "heat", "status": "failed"}]
    w.pass_(after=35)
    assert w.ids() == [f"restart-failed:{target}:{sync_mod.iso(T0)}"]
    assert "heat" in w.sent[0]["message"]
    assert w.state_json()["last_failed"] == target


def test_dependency_only_deploy_with_failed_apps_is_not_verified(w: World) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep only")
    w.pass_()
    w.advance(5)
    w.engine.started_at = w.now
    w.engine.apps = [{"appName": "heat", "status": "failed"}]
    w.pass_(after=35)
    state = w.state_json()
    assert state["last_failed"] == target
    assert state.get("last_verified") != target
    assert w.ids()[0].startswith(f"restart-failed:{target}")


def test_restart_that_never_happens_is_resent_then_reported(w: World) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.pass_()
    assert w.restarts == 1
    w.pass_(after=60)
    assert w.restarts == 1
    w.pass_(after=60)
    assert w.restarts == 2
    w.pass_(after=500)
    assert w.ids()[0].startswith(f"restart-unverified:{target}")
    assert "has not restarted" in w.sent[0]["message"]
    assert "restart" not in w.state_json()


def test_without_supervisor_a_person_is_asked_to_restart(w: World) -> None:
    w.supervised = False
    w.sync = w.make()
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.pass_()
    assert w.head() == target
    assert w.installs
    assert w.ids() == [f"restart-needed:{target}"]
    # The old interpreter is still running: not verified, however long it takes.
    for _ in range(30):
        w.pass_(after=60)
    state = w.state_json()
    assert state.get("last_verified") != target
    assert state["restart"]["manual"] is True
    assert w.ids() == [f"restart-needed:{target}"]
    # Someone restarts the engine; once it is up the deploy is verified.
    w.engine.started_at = w.now
    w.pass_(after=40)
    assert w.state_json()["last_verified"] == target
    assert w.restarts == 0


def test_restart_survives_a_crash_after_merge(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    real = w.sync.reconcile
    calls = {"n": 0}

    def die_after_merge(state: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # the call right after the merge
            raise KeyboardInterrupt
        real(state)

    monkeypatch.setattr(w.sync, "reconcile", die_after_merge)
    with pytest.raises(KeyboardInterrupt):
        w.pass_()
    assert w.head() == target
    assert w.state_json()["journal"]["to"] == target
    monkeypatch.setattr(w.sync, "reconcile", real)
    w.pass_(after=45)
    assert w.restarts == 1
    assert "journal" not in w.state_json()


def test_ancestry_error_keeps_journal(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    state = {
        "journal": {"from": w.head(), "to": target, "started_at": sync_mod.iso(T0), "deps_changed": None, "commits": ""}
    }
    w.sync.write_state(state)
    real_git = w.sync.git

    def broken(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if "--is-ancestor" in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
        return real_git(*args, **kw)

    monkeypatch.setattr(w.sync, "git", broken)
    w.pass_()
    assert w.state_json()["journal"]["to"] == target
    assert w.ids()[0].startswith("crash:")


# ------------------------------------------------------------------ outbox


def test_undelivered_report_is_resent_unchanged(w: World) -> None:
    (w.live / "apps/b.py").write_text("B = local\n")
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.event_webhook_up = False
    w.pass_()
    frozen = w.state_json()["outbox"]
    assert len(frozen) == 1
    w.pass_(after=45)
    w.event_webhook_up = True
    w.pass_(after=45)
    assert w.sent == frozen


def test_recovery_waits_behind_an_undelivered_outage(w: World) -> None:
    (w.live / "apps/b.py").write_text("B = local\n")
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    real = w.publish
    w.sync.publish = lambda r: False if r["event_id"].startswith("domovoy_app_sync:dirty:") else real(r)
    w.pass_()
    run("git", "checkout", "-q", "--", "apps/b.py", cwd=w.live)
    w.pass_(after=45)
    assert w.sent == []  # the recovery is queued behind the outage, not sent first
    assert [r["event_id"].split(":")[1] for r in w.state_json()["outbox"]] == ["dirty", "recovered"]
    w.sync.publish = real
    w.pass_(after=45)
    assert [i.split(":")[0] for i in w.ids()] == ["dirty", "recovered"]


# ------------------------------------------------------------- findings (round 2)


def test_remote_advancing_while_dirty_is_not_a_recovery(w: World) -> None:
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    (w.live / "apps/b.py").write_text("B = local\n")
    w.pass_()
    commit(w.work, {"apps/a.py": "A = 3\n"}, "a3")
    w.pass_(after=45)
    w.pass_(after=45)
    assert [i.split(":")[0] for i in w.ids()] == ["dirty"]


def test_requirement_includes_resolve_beside_their_file(w: World) -> None:
    target = commit(
        w.work,
        {"apps/weather/requirements.txt": "-r extras.txt\n-c constraints.txt\n", "apps/weather/extras.txt": "httpx\n",
         "apps/weather/constraints.txt": "httpx<1\n"},
        "weather deps",
    )  # fmt: skip
    w.pass_()
    assert w.head() == target
    assert w.installs[0][1] == ["-r extras.txt\n-c constraints.txt\n"]
    assert w.sent == []


def test_graphql_sends_the_engine_api_token(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    token = w.state / "api_token"
    token.write_text("s3cret\n")
    seen: list[dict[str, str]] = []
    w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "api_token_file": token})
    monkeypatch.setattr(
        w.sync, "_post_json", lambda _url, _body, headers, _timeout: seen.append(headers) or {"data": {}}
    )
    w.sync._graphql("query { x }", {})
    token.write_text("rotated\n")
    w.sync._graphql("query { x }", {})
    assert [h["Authorization"] for h in seen] == ["Bearer s3cret", "Bearer rotated"]


def test_install_opt_out_skips_install_and_restart(w: World) -> None:
    (w.live / "config.yml").write_text("app_suffix: _apps\ninstall_pip_dependencies: false\n")
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.pass_()
    assert w.head() == target
    assert w.installs == []
    assert w.restarts == 0
    assert w.ids() == [f"packages-not-installed:{target}"]
    assert "restart" not in w.state_json()


def test_same_failure_in_a_later_stage_alerts_once(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_state: dict[str, Any]) -> None:
        raise RuntimeError("history broke")

    monkeypatch.setattr(w.sync, "verify", boom)
    for _ in range(4):
        w.pass_(after=45)
    assert [i.split(":")[0] for i in w.ids()] == ["crash"]


def test_branch_switched_during_install_is_not_advanced(w: World) -> None:
    before = w.head()
    commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.install_hook = lambda: run("git", "checkout", "-q", "-b", "experiment", cwd=w.live)
    w.pass_()
    assert run("git", "rev-parse", "experiment", cwd=w.live) == before
    assert run("git", "rev-parse", "master", cwd=w.live) == before
    assert "journal" not in w.state_json()


def test_noop_reload_is_not_verification(w: World) -> None:
    target = commit(w.work, {"apps/helpers.py": "H = 2\n"}, "helper")
    w.pass_()
    w.advance(2)
    w.engine.reload("apps/helpers.py", outcome="noop")
    w.pass_(after=30)
    state = w.state_json()
    assert state.get("last_verified") != target
    assert state["last_not_loaded"] == {"to": target, "files": ["apps/helpers.py"]}


def test_module_failing_before_registration_is_not_vouched_for_by_its_neighbour(w: World) -> None:
    commit(w.work, {"apps/good_apps.py": "G = 1\n", "apps/broken_apps.py": "B = 1\n"}, "two apps")
    w.pass_()
    w.engine.reload("apps/good_apps.py", "apps/broken_apps.py")
    w.pass_(after=30)
    target = commit(
        w.work,
        {"apps/requirements.txt": "rich\n", "apps/good_apps.py": "G = 2\n", "apps/broken_apps.py": "raise X\n"},
        "dep + two apps",
    )
    w.pass_()
    w.advance(5)
    # Cold start: good_apps registers and runs; broken_apps raised before register_app().
    w.engine.started_at = w.now
    w.engine.apps = [{"appName": "good", "status": "running", "filepath": f"{w.live}/apps/good_apps.py"}]
    w.pass_(after=35)
    w.pass_(after=600)
    state = w.state_json()
    assert state.get("last_verified") != target
    assert state["last_failed"] == target
    restart_failed = [r for r in w.sent if r["event_id"].split(":")[1] == "restart-failed"]
    assert len(restart_failed) == 1
    assert "apps/broken_apps.py" in restart_failed[0]["message"]
    assert "apps/good_apps.py" not in restart_failed[0]["message"]


def test_waiting_modules_expire_while_new_modules_keep_arriving(w: World) -> None:
    commit(w.work, {"apps/a.py": "A = 2\n"}, "a2")
    w.pass_()
    for n in range(14):  # a new module every 45 s, each still inside its settle time
        commit(w.work, {f"apps/m{n}.py": "M = 1\n"}, f"m{n}")
        w.pass_(after=45)
    assert any(r["event_id"].split(":")[1] == "unverified" and "apps/a.py" in r["message"] for r in w.sent)


def test_event_webhook_redirect_is_refused_without_forwarding_the_token(w: World) -> None:
    import http.server  # noqa: PLC0415
    import threading  # noqa: PLC0415

    hits: list[tuple[str, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self) -> None:
            self.do_POST()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - base signature
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (w.state / "token").write_text("tok\n")
        url = f"http://127.0.0.1:{server.server_address[1]}"
        w.sync.config = AppSyncConfig(**{**w.sync.config.__dict__, "event_webhook_url": url})
        report = sync_mod.make_report("domovoy_app_sync:x", "t", "m", priority=2)
        assert sync_mod.AppSync._publish(w.sync, report) is False
        assert hits == [("/v1/events", "Bearer tok")]  # one request; the redirect target never saw it
    finally:
        server.shutdown()


# ------------------------------------------------------------- findings (round 3)


def _site_version(w: World) -> str:
    return (w.site / "requests.py").read_text()


def test_install_then_refused_merge_leaves_the_old_environment_intact(w: World) -> None:
    # An ignored live file blocks the fast-forward after the packages are installed.
    (w.work / ".gitignore").write_text("storage/\n")  # upstream starts tracking config.yml
    target = commit(
        w.work, {"apps/requirements.txt": "rich\n", "config.yml": "upstream: 1\n", ".gitignore": "storage/\n"}, "dep"
    )
    w.pass_()
    assert w.installs  # the install ran ...
    assert w.ids()[0].startswith("merge-failed:")
    assert w.head() != target  # ... the merge was refused ...
    assert not w.site.is_symlink()  # ... and the engine's environment is untouched
    assert _site_version(w) == "VERSION = 'old'\n"
    assert (w.live / "config.yml").read_text() == LIVE_CONFIG
    assert w.restarts == 0
    assert "journal" not in w.state_json()


def test_install_then_deferred_merge_keeps_the_old_environment_then_activates(w: World) -> None:
    before = w.head()
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.install_hook = lambda: run("git", "checkout", "-q", "-b", "experiment", cwd=w.live)
    w.pass_()
    assert run("git", "rev-parse", "master", cwd=w.live) == before
    assert _site_version(w) == "VERSION = 'old'\n"
    assert not w.site.is_symlink()
    # The person goes back to master: the staged environment is reused and
    # swapped in together with the merge.
    w.install_hook = None
    run("git", "checkout", "-q", "master", cwd=w.live)
    w.pass_(after=45)
    assert w.head() == target
    assert len(w.installs) == 1
    assert w.site.is_symlink()
    assert _site_version(w) == "VERSION = 'new'\n"
    assert w.restarts == 1


def test_hot_reload_before_restart_is_rechecked_in_the_new_process(w: World) -> None:
    commit(w.work, {"apps/x_apps.py": "X = 1\n"}, "x")
    w.pass_()
    w.engine.reload("apps/x_apps.py")
    w.pass_(after=30)
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "import rich\n"}, "dep + x")
    w.pass_()
    assert w.restarts == 1
    # The old engine hot-reloads x_apps.py cleanly before it restarts ...
    w.advance(1)
    w.engine.reload("apps/x_apps.py")
    w.pass_(after=30)
    assert w.state_json()["verify"]["files"]["apps/x_apps.py"]["status"] == "ok"
    # ... but in the new process it raises before registering: only lights runs.
    w.engine.started_at = w.now
    w.pass_(after=35)
    state = w.state_json()
    assert state["last_failed"] == target
    assert state.get("last_verified") != target
    failed = [r for r in w.sent if r["event_id"].split(":")[1] == "restart-failed"]
    assert len(failed) == 1
    assert "apps/x_apps.py" in failed[0]["message"]


def test_hot_reload_before_a_manual_restart_is_rechecked_too(w: World) -> None:
    w.supervised = False
    w.sync = w.make()
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "X = 1\n"}, "dep + x")
    w.pass_()
    w.advance(1)
    w.engine.reload("apps/x_apps.py")
    w.pass_(after=30)
    assert w.state_json()["verify"]["files"]["apps/x_apps.py"]["status"] == "ok"
    assert "verify" in w.state_json()  # the pending restart keeps it open
    w.engine.started_at = w.now
    w.pass_(after=35)
    assert w.state_json()["last_failed"] == target


def test_include_only_change_counts_as_a_dependency_change(w: World) -> None:
    commit(w.work, {"apps/requirements.txt": "-c constraints.txt\nrich\n", "apps/constraints.txt": "rich<13\n"}, "deps")
    w.pass_()
    assert len(w.installs) == 1
    w.engine.started_at = w.now
    w.pass_(after=35)
    restarts = w.restarts
    target = commit(w.work, {"apps/constraints.txt": "rich<14\n"}, "bump pin only")
    w.pass_()
    assert w.head() == target
    assert len(w.installs) == 2
    assert w.restarts == restarts + 1
    assert "include:apps/constraints.txt: changed" in w.state_json()["restart"]["deps_changed"]


def test_repo_root_constraints_are_staged(w: World) -> None:
    target = commit(
        w.work, {"apps/requirements.txt": "-c ../constraints.txt\nrich\n", "constraints.txt": "rich<14\n"}, "root pin"
    )
    w.pass_()  # the fake installer asserts ../constraints.txt resolves
    assert w.head() == target
    assert len(w.installs) == 1
    assert not any(r["event_id"].split(":")[1] == "install-failed" for r in w.sent)


# ------------------------------------------------------------- findings (round 4)


def _killed_pass(w: World, monkeypatch: pytest.MonkeyPatch, step: Any) -> None:
    """Run one pass in a child that runs step() instead of git merge, then dies (no cleanup)."""
    real_git = w.sync.git

    def dying(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if "merge" in args and "--ff-only" in args:
            step()
            os._exit(9)
        return real_git(*args, **kw)

    pid = os.fork()
    if pid == 0:  # pragma: no cover - child
        monkeypatch.setattr(w.sync, "git", dying)
        try:
            w.sync.run_once()
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 9


def test_kill_right_after_update_ref_does_not_restart_until_the_checkout_matches(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill between update-ref and checkout: the ref moved, the files and index did not."""
    before = w.head()
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "X = 1\n"}, "dep + x")

    def move_ref_only() -> None:
        (w.live / ".git" / "index.lock").write_text("")
        run("git", "update-ref", "refs/heads/master", target, before, cwd=w.live)

    _killed_pass(w, monkeypatch, move_ref_only)
    assert w.head() == target
    assert not (w.live / "apps" / "x_apps.py").exists()
    w.pass_(after=45)
    assert w.restarts == 0
    assert not w.site.is_symlink()
    assert [i.split(":")[0] for i in w.ids()] == ["update-unfinished"]
    assert w.state_json()["journal"]["to"] == target
    # Removing only the lock is not enough: the files and index still lag.
    (w.live / ".git" / "index.lock").unlink()
    w.pass_(after=45)
    assert w.restarts == 0
    assert not w.site.is_symlink()
    # A person brings the checkout in line; now it activates and restarts.
    run("git", "checkout", "-q", "-f", cwd=w.live)
    w.pass_(after=45)
    assert w.site.is_symlink()
    assert w.restarts == 1
    assert "journal" not in w.state_json()
    assert w.state_json()["last_deployed"] == target
    assert any(i.startswith("recovered:update-unfinished") for i in w.ids())


def test_kill_during_git_merge_redeploys_cleanly(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Git merge writes the files and index first and moves the branch last."""
    before = w.head()
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "X = 1\n"}, "dep + x")

    def files_only() -> None:
        run("git", "read-tree", "-m", "-u", before, target, cwd=w.live)

    _killed_pass(w, monkeypatch, files_only)
    assert w.head() == before
    w.pass_(after=45)
    assert w.restarts == 0  # not applied as far as git is concerned: nothing activated
    assert not w.site.is_symlink()
    assert "journal" not in w.state_json()


def _active_revision(w: World) -> str | None:
    return w.site.readlink().name if w.site.is_symlink() else None


def test_branch_switch_during_the_journal_write_is_reported_and_activates_what_runs(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented same-commit race: never silent, never the wrong packages."""
    before = w.head()
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "X = 1\n"}, "dep + x")
    real_write = w.sync.write_state
    switched: list[bool] = []

    def write_state(state: dict[str, Any]) -> None:
        real_write(state)
        if state.get("journal") and not switched:
            switched.append(True)
            run("git", "checkout", "-q", "-b", "editor", cwd=w.live)

    monkeypatch.setattr(w.sync, "write_state", write_state)
    w.pass_()
    # Branch refs: git merge advanced the branch that was checked out.
    assert run("git", "rev-parse", "master", cwd=w.live) == before
    assert run("git", "rev-parse", "editor", cwd=w.live) == target
    # Active packages: those for the revision the engine actually runs.
    assert _active_revision(w) == target
    assert w.restarts == 1
    report = next(r for r in w.sent if r["event_id"].split(":")[1] == "wrong-branch")
    assert "editor" in report["title"]
    # Verification record: the deployed range and its module, still to be checked.
    verify = w.state_json()["verify"]
    assert (verify["from"], verify["to"]) == (before, target)
    assert verify["files"]["apps/x_apps.py"]["status"] is None


def test_head_advanced_before_reconcile_activates_packages_for_the_actual_head(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """is-ancestor accepts a later commit; its packages must be the ones activated."""
    before = w.head()
    target = commit(w.work, {"apps/requirements.txt": "rich\n", "apps/x_apps.py": "X = 1\n"}, "dep + x")
    monkeypatch.setattr(w.sync, "reconcile", lambda _state: None)  # the pass dies right after the merge
    w.pass_()
    monkeypatch.undo()
    assert w.head() == target
    assert w.state_json()["journal"]["to"] == target
    # Someone commits a dependency change on top before the next pass.
    (w.live / "apps" / "requirements.txt").write_text("rich\nsix\n")
    run("git", "commit", "-q", "-am", "local dep", cwd=w.live)
    local = w.head()
    w.pass_(after=45)
    assert run("git", "rev-parse", "master", cwd=w.live) == local  # their work is untouched
    assert _active_revision(w) == local
    assert w.installs[-1][1] == ["rich\nsix\n"]
    assert w.restarts == 1
    state = w.state_json()
    assert "journal" not in state
    assert state["last_deployed"] == target
    assert (state["verify"]["from"], state["verify"]["to"]) == (before, target)
    assert not any(r["event_id"].split(":")[1] == "wrong-branch" for r in w.sent)


def test_commit_during_the_replacement_install_never_activates_the_superseded_commit(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    monkeypatch.setattr(w.sync, "reconcile", lambda _state: None)  # the pass dies right after the merge
    w.pass_()
    monkeypatch.undo()
    assert w.head() == target
    # First local commit, before reconciliation.
    (w.live / "apps" / "requirements.txt").write_text("rich\nsix\n")
    run("git", "commit", "-q", "-am", "local dep 1", cwd=w.live)
    first = w.head()
    second: list[str] = []

    def commit_again() -> None:  # second local commit, while the replacement install runs
        if not second:
            (w.live / "apps" / "requirements.txt").write_text("rich\nsix\nattrs\n")
            run("git", "commit", "-q", "-am", "local dep 2", cwd=w.live)
            second.append(w.head())

    w.install_hook = commit_again
    w.pass_(after=45)
    assert _active_revision(w) is None  # nothing activated: neither the target nor the superseded first commit
    assert w.restarts == 0
    assert w.state_json()["journal"]["to"] == target
    w.install_hook = None
    w.pass_(after=45)
    assert _active_revision(w) == second[0] != first
    assert w.installs[-1][1] == ["rich\nsix\nattrs\n"]
    assert w.restarts == 1
    assert "journal" not in w.state_json()


def test_uncommitted_edit_during_the_replacement_install_holds_until_the_tree_is_clean(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    monkeypatch.setattr(w.sync, "reconcile", lambda _state: None)  # the pass dies right after the merge
    w.pass_()
    monkeypatch.undo()
    (w.live / "apps" / "requirements.txt").write_text("rich\nsix\n")
    run("git", "commit", "-q", "-am", "local dep", cwd=w.live)
    local = w.head()
    req = w.live / "apps" / "requirements.txt"
    w.install_hook = lambda: req.write_text("rich\nsix\nattrs\n")  # edited, not committed, mid-install
    w.pass_(after=45)
    assert _active_revision(w) is None
    assert w.restarts == 0
    assert w.state_json()["journal"]["to"] == target
    w.install_hook = None
    w.pass_(after=45)  # still dirty: reported, still held
    assert _active_revision(w) is None
    assert w.restarts == 0
    assert w.state_json()["journal"]["to"] == target
    assert [i.split(":")[0] for i in w.ids()] == ["update-unfinished"]
    run("git", "checkout", "-q", "--", "apps/requirements.txt", cwd=w.live)
    w.pass_(after=45)
    assert _active_revision(w) == local
    assert w.restarts == 1
    assert "journal" not in w.state_json()
    assert any(i.startswith("recovered:update-unfinished") for i in w.ids())


def test_git_lock_during_the_replacement_install_holds_activation(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    monkeypatch.setattr(w.sync, "reconcile", lambda _state: None)  # the pass dies right after the merge
    w.pass_()
    monkeypatch.undo()
    (w.live / "apps" / "requirements.txt").write_text("rich\nsix\n")
    run("git", "commit", "-q", "-am", "local dep", cwd=w.live)
    local = w.head()
    lock = w.live / ".git" / "index.lock"
    w.install_hook = lambda: lock.write_text("")  # a person's git command starts mid-install
    w.pass_(after=45)
    assert _active_revision(w) is None
    assert w.restarts == 0
    assert w.state_json()["journal"]["to"] == target
    w.install_hook = None
    lock.unlink()
    w.pass_(after=45)
    assert _active_revision(w) == local
    assert w.restarts == 1
    assert "journal" not in w.state_json()


def test_code_only_deploy_onto_a_switched_branch_is_reported(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    before = w.head()
    target = commit(w.work, {"apps/a.py": "A = 2\n"}, "code only")
    real_write = w.sync.write_state

    def write_state(state: dict[str, Any]) -> None:
        real_write(state)
        if state.get("journal") and run("git", "branch", "--list", "editor", cwd=w.live) == "":
            run("git", "checkout", "-q", "-b", "editor", cwd=w.live)

    monkeypatch.setattr(w.sync, "write_state", write_state)
    w.pass_()
    assert run("git", "rev-parse", "master", cwd=w.live) == before
    assert _active_revision(w) is None
    assert w.restarts == 0
    report = next(r for r in w.sent if r["event_id"].split(":")[1] == "wrong-branch")
    assert "editor" in report["title"]
    assert w.state_json()["verify"]["files"]["apps/a.py"]["status"] is None
    # Known limit: git merge advanced the editor branch.
    assert run("git", "rev-parse", "editor", cwd=w.live) == target


@pytest.mark.xfail(
    strict=True,
    reason="known limit: the branch check and git merge are separate operations; closing it needs a "
    "deploy-owned checkout",
)
def test_an_editor_ref_never_moves_on_a_code_only_deploy(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    before = w.head()
    commit(w.work, {"apps/a.py": "A = 2\n"}, "code only")
    real_write = w.sync.write_state

    def write_state(state: dict[str, Any]) -> None:
        real_write(state)
        if state.get("journal") and run("git", "branch", "--list", "editor", cwd=w.live) == "":
            run("git", "checkout", "-q", "-b", "editor", cwd=w.live)

    monkeypatch.setattr(w.sync, "write_state", write_state)
    w.pass_()
    assert run("git", "rev-parse", "editor", cwd=w.live) == before


def test_non_ascii_sibling_requirements_count_as_a_dependency_change(w: World) -> None:
    target = commit(w.work, {"apps/café/requirements.txt": "rich\n"}, "café deps")
    w.pass_()
    assert w.head() == target
    assert [files for _, files in w.installs] == [["rich\n"]]
    assert _active_revision(w) == target
    assert w.restarts == 1


def test_non_ascii_module_is_checked_not_verified_blind(w: World) -> None:
    target = commit(w.work, {"apps/café_apps.py": "raise SyntaxError\n"}, "café app")
    w.pass_()
    files = w.state_json()["verify"]["files"]
    assert set(files) == {"apps/café_apps.py"}
    w.engine.reload("apps/café_apps.py", outcome="aborted")
    w.pass_(after=35)
    state = w.state_json()
    assert state.get("last_verified") != target
    assert state["last_failed"] == target
    assert any("apps/café_apps.py" in r["message"] for r in w.sent)


def test_ignored_non_ascii_file_survives_byte_for_byte(w: World) -> None:
    raw = "storage/café.txt".encode()
    local = b"local \xff\xfe contents\n"
    (w.live / "storage").mkdir()
    (w.live / os.fsdecode(raw)).write_bytes(local)
    before = w.head()
    (w.work / "storage").mkdir()
    (w.work / "storage" / "café.txt").write_text("upstream\n")
    run("git", "add", "-f", "storage/café.txt", cwd=w.work)
    run("git", "commit", "-q", "-m", "track café", cwd=w.work)
    run("git", "push", "-q", "origin", "HEAD:master", cwd=w.work)
    w.pass_()
    assert (w.live / os.fsdecode(raw)).read_bytes() == local
    assert w.head() == before
    assert w.ids()[0].startswith("merge-failed")
    assert "café" in w.sent[0]["message"]


def test_tracked_file_replaced_by_a_directory_deploys(w: World) -> None:
    commit(w.work, {"apps/layout": "flat\n"}, "layout file")
    w.pass_()
    target = commit(w.work, {"apps/layout": None, "apps/layout/main.py": "M = 1\n"}, "layout dir")
    w.pass_(after=45)
    assert w.head() == target
    assert (w.live / "apps" / "layout" / "main.py").read_text() == "M = 1\n"
    assert not any(i.startswith("merge-failed") for i in w.ids())


def test_removing_the_last_dependency_deploys_an_empty_environment(w: World) -> None:
    target = commit(
        w.work, {"pyproject.toml": '[project]\nname = "apps"\nversion = "1"\ndependencies = []\n'}, "no deps"
    )
    w.pass_()
    assert w.head() == target
    assert w.installs == []  # uv refuses an empty install; nothing to run
    assert w.site.is_symlink()
    assert list(w.site.iterdir()) == [w.site / ".complete"]
    assert w.restarts == 1


def test_staged_environments_are_per_interpreter_and_bounded(w: World) -> None:
    root = w.site.parent / "app-sync-envs" / w.site.name
    root.mkdir(parents=True)
    (root / ".partial-deadbeef-1234").mkdir()  # a killed install
    for i in range(4):
        old = root / f"{i:040x}"
        old.mkdir()
        (old / ".complete").write_text("x\n")
        os.utime(old, (1000 + i, 1000 + i))
    other = w.site.parent / "app-sync-envs" / "py3.13" / ("a" * 40)
    other.mkdir(parents=True)
    target = commit(w.work, {"apps/requirements.txt": "rich\n"}, "dep")
    w.pass_()
    assert w.site.readlink() == root / target
    left = sorted(p.name for p in root.iterdir())
    assert ".partial-deadbeef-1234" not in left
    assert set(left) - {target, "initial"} == {f"{3:040x}"}  # newest one other kept
    assert other.is_dir()  # another interpreter's environments are not touched


# ------------------------------------------------------------------ config


def test_config_names_every_missing_variable() -> None:
    with pytest.raises(AppSyncConfigError) as err:
        load_config({"DOMOVOY_SYNC_REMOTE": "x"})
    for key in ("BRANCH", "SSH_KEY", "KNOWN_HOSTS", "STATE_DIR", "EVENT_WEBHOOK_URL", "EVENT_WEBHOOK_TOKEN_FILE"):
        assert f"DOMOVOY_SYNC_{key}" in str(err.value)
    assert "DOMOVOY_SYNC_REMOTE" not in str(err.value)


def test_config_checks_files_and_directories(tmp_path: Path) -> None:
    env = {
        "DOMOVOY_SYNC_REMOTE": "ssh://git@example/x.git",
        "DOMOVOY_SYNC_BRANCH": "master",
        "DOMOVOY_SYNC_SSH_KEY": str(tmp_path / "missing-key"),
        "DOMOVOY_SYNC_KNOWN_HOSTS": str(tmp_path / "missing-hosts"),
        "DOMOVOY_SYNC_STATE_DIR": str(tmp_path / "no-state"),
        "DOMOVOY_SYNC_EVENT_WEBHOOK_URL": "http://h",
        "DOMOVOY_SYNC_EVENT_WEBHOOK_TOKEN_FILE": str(tmp_path / "missing-token"),
        "DOMOVOY_SYNC_REPO": str(tmp_path),
    }
    with pytest.raises(AppSyncConfigError) as err:
        load_config(env)
    text = str(err.value)
    for part in ("SSH_KEY", "KNOWN_HOSTS", "EVENT_WEBHOOK_TOKEN_FILE", "not a Git checkout", "STATE_DIR"):
        assert part in text


# -------------------------------------------------------------- supervisor


def _sleeper(tmp: Path, name: str) -> list[str]:
    script = tmp / f"{name}.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import os, signal, sys, time
            open({str(tmp / (name + ".starts"))!r}, "a").write(f"{{os.getpid()}}\\n")
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            while True:
                time.sleep(0.05)
            """
        )
    )
    return [sys.executable, str(script)]


def _wait(predicate: Any, timeout: float = 10) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not reached")


def _starts(tmp: Path, name: str) -> int:
    path = tmp / f"{name}.starts"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_supervisor_restarts_only_the_engine_on_sigusr1(tmp_path: Path) -> None:
    sup = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from domovoy.appsync.supervisor import Supervisor; "
            f"sys.exit(Supervisor({_sleeper(tmp_path, 'engine')!r}, {_sleeper(tmp_path, 'sync')!r}, poll_seconds=0.05).run())",
        ]
    )
    try:
        _wait(lambda: _starts(tmp_path, "engine") == 1 and _starts(tmp_path, "sync") == 1)
        os.kill(sup.pid, signal.SIGUSR1)
        _wait(lambda: _starts(tmp_path, "engine") == 2)
        time.sleep(0.3)
        assert _starts(tmp_path, "sync") == 1
        os.kill(sup.pid, signal.SIGTERM)
        assert sup.wait(timeout=10) == 0
    finally:
        if sup.poll() is None:
            sup.kill()


def test_supervisor_reports_a_killed_engine_as_128_plus_signal(tmp_path: Path) -> None:
    engine = tmp_path / "engine.py"
    engine.write_text("import os, signal, time\ntime.sleep(0.3)\nos.kill(os.getpid(), signal.SIGKILL)\n")
    sup = Supervisor([sys.executable, str(engine)], _sleeper(tmp_path, "sync"), poll_seconds=0.05)
    assert sup.run() == 137


def test_supervisor_exits_with_the_engine_and_restarts_dead_sync(tmp_path: Path) -> None:
    engine = tmp_path / "engine.py"
    engine.write_text("import time, sys\ntime.sleep(1.5)\nsys.exit(3)\n")
    sync_script = tmp_path / "sync.py"
    sync_script.write_text(f"open({str(tmp_path / 'sync.starts')!r}, 'a').write('x\\n')\n")
    sup = Supervisor([sys.executable, str(engine)], [sys.executable, str(sync_script)], poll_seconds=0.05)
    sup_backoff = sup  # first restart waits SYNC_BACKOFF_SECONDS[0]
    assert sup_backoff.run() == 3
    assert _starts(tmp_path, "sync") == 1  # died once, backoff (5 s) outlasts the engine

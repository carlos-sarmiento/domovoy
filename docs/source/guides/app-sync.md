# App Sync

App sync keeps a live app checkout on one branch of its Git repository. It runs
as a second process beside the engine, under `domovoy supervise`, in the same
container: same uid, same `/config`, and the engine's web API on localhost.

Use it when the apps directory is a Git checkout that is also
edited in place, and merged changes should go live within a minute without
anyone logging in.

## What it does

Every pass (default every 45 s), app sync:

1. Fetches the branch with a read-only deploy key.

2. Fast-forwards the checkout with `git merge --ff-only --no-overwrite-ignore`.
   It never resets, cleans, stashes, or forces. It skips the deploy and sends
   one alert when:
   - the checkout has uncommitted changes to tracked files,
   - the checkout is on another branch or a detached HEAD,
   - HEAD is not an ancestor of the branch (local commits the branch lacks),
   - the branch starts tracking a path that holds an ignored live file
     (for example `config.yml`); the merge aborts and the file is untouched.

   Untracked and ignored files (`config.yml`, secrets, storage, backups)
   always survive. A checkout that is *ahead* of the branch is left alone.

   Right before merging it checks again that the checkout is still on the
   branch, at the same commit and clean, and otherwise waits for the next
   pass. Known limit: a person switching to another branch *at the same
   commit* in the moment between that check and the merge would have that
   branch fast-forwarded instead; app sync then sends a "deployed onto
   another branch" report. `git merge` writes the files and index
   first and moves the branch last, so a killed pass never looks like a
   finished deploy; and before activating packages or restarting, app sync
   also requires no `.git/index.lock` and a clean `git status`, otherwise it
   sends one "not finished" alert and waits.

3. When the range changes what the engine installs at startup
   (`[project].dependencies`, `apps/**/requirements*.txt`, and every file
   those pull in with `-r`/`-c`), installs the target's packages **first**,
   with the same `uv pip install` command the engine uses, into a new
   directory beside the engine's runtime site (`app-sync-envs/pyX.Y/<commit>`,
   per interpreter like the runtime site itself). The
   running engine does not import from it. Requirement files are installed
   from an export of the whole target commit at their own paths, so includes
   resolve anywhere in the repo. A failed install holds the deploy (retried
   every 10 minutes) and sends one alert. Only after the merge succeeds is the
   runtime site switched to the new directory (a symlink swapped with one
   rename) and the engine restarted. Activation is for the exact revision
   checked out: if a person committed on top or switched branch before it
   ran, app sync stages and activates the packages for that HEAD instead,
   and only if the checkout has not moved again while it installed.
   A merge that is refused or deferred leaves the live environment exactly
   as it was. The engine's original
   directory is kept as `initial`, plus one other environment, for a
   manual rollback; older ones (including those staged for refused deploys)
   and installs left half-done by a killed pass are removed. A deploy that
   removes the last package activates an empty environment.

   With `install_pip_dependencies: false` in the engine's `config.yml`, app sync
   installs nothing and does not restart; it deploys and sends one "packages
   not installed" notice.

4. Checks the result. It never counts a change as verified without positive
   evidence that the new code loaded:
   - Each changed app module (`apps/**/*.py`) needs a reload in the engine's
     reload history (GraphQL `recentReloads`) recorded after the deploy that
     last changed it. Aborted reloads and apps left FAILED are reported at once.
     A `noop` reload (the engine loaded nothing for it, because no app
     imports it) is not verification: the deploy is recorded in
     `last_not_loaded`, not `last_verified`.
   - After a restart, no app may be FAILED, and every changed app file
     (`*_apps.py`) the restart covers must have registered at least one app
     in the new process, even if it hot-reloaded cleanly in the old one. A file
     that raises before `register_app()` has no apps at all, so a healthy
     neighbour never vouches for it.
   - Each module has its own 10-minute deadline from its own deploy; a stream
     of later deploys does not postpone it. Anything not confirmed by then is
     reported as **unverified**. An unreadable answer is never a pass.
   - Without a supervisor, a dependency deploy stays unverified until the
     engine is seen starting after it (someone restarts it); there is no
     deadline for that.

5. Sends reports to the event hub, in order, stopping at the first one the hub does
   not accept, so a "recovered" notice never arrives before its outage. Each
   report is frozen in `state.json` and resent unchanged until accepted.
   Redirects are refused, so the token never goes to another host. Every
   condition alerts once and sends a "recovered" notice only when the blocker
   itself clears (the branch moving on while the tree is still dirty is the
   same condition). Fetch failures alert after 3 in a row. A pass that fails
   unexpectedly alerts once per distinct error, whichever stage failed.

## Supervisor

`domovoy supervise -- <engine command>` starts the engine command and app
sync. It is meant to run under tini (the image's entrypoint).

- When app sync asks for a restart (SIGUSR1), the supervisor stops only the
  engine (SIGTERM, 60 s grace, then SIGKILL) and starts it again. The
  container keeps running.
- When the engine exits on its own, the supervisor stops app sync and exits
  with the engine's code, so the container's restart policy applies as before.
  An engine killed by a signal exits as 128 + the signal (137 for SIGKILL), as
  a shell or tini would report it.
- When app sync dies, it is restarted with a backoff (5 s up to 5 min). It
  never takes the engine down.
- A missing or invalid `DOMOVOY_SYNC_*` setting stops the supervisor before
  it starts anything.

Started any other way, app sync cannot restart the engine; a deploy that
changes dependencies then installs them and sends a "restart needed" alert.

## Configuration

All settings are environment variables.

| Variable                                | Required | Default                 | Meaning                                          |
| --------------------------------------- | -------- | ----------------------- | ------------------------------------------------ |
| `DOMOVOY_SYNC_REMOTE`                   | yes      |                         | Git URL to fetch                                 |
| `DOMOVOY_SYNC_BRANCH`                   | yes      |                         | Branch to follow                                 |
| `DOMOVOY_SYNC_SSH_KEY`                  | yes      |                         | Read-only deploy key file                        |
| `DOMOVOY_SYNC_KNOWN_HOSTS`              | yes      |                         | Pinned host keys for the remote                  |
| `DOMOVOY_SYNC_STATE_DIR`                | yes      |                         | Writable directory for `state.json`              |
| `DOMOVOY_SYNC_EVENT_WEBHOOK_URL`        | yes      |                         | Event hub base URL                               |
| `DOMOVOY_SYNC_EVENT_WEBHOOK_TOKEN_FILE` | yes      |                         | File holding the event hub bearer token          |
| `DOMOVOY_SYNC_REPO`                     | no       | `/config`               | The live checkout                                |
| `DOMOVOY_SYNC_APP_DIR`                  | no       | `apps`                  | App directory inside the checkout                |
| `DOMOVOY_SYNC_API_URL`                  | no       | `http://127.0.0.1:8081` | Engine web API                                   |
| `DOMOVOY_SYNC_API_TOKEN_FILE`           | no       |                         | Engine API bearer token, when GraphQL needs auth |
| `DOMOVOY_SYNC_ENGINE_CONFIG`            | no       | `<repo>/config.yml`     | Engine config (install opt-out, app suffix)      |
| `DOMOVOY_SYNC_INTERVAL`                 | no       | `45`                    | Seconds between passes                           |

The engine's web API must have `graphql.enabled: true`. With
`graphql.auth_required: true`, mount the engine's `auth_token` as a file and
point `DOMOVOY_SYNC_API_TOKEN_FILE` at it; it is read on every request, so
a rotated token applies on the next pass. Token files are read the same way.

## Container example

```yaml
command: ["domovoy", "supervise", "--", "domovoy", "run", "--config", "/config/config.yml"]
environment:
  DOMOVOY_SYNC_REMOTE: ssh://git@git.example.com/me/apps.git
  DOMOVOY_SYNC_BRANCH: master
  DOMOVOY_SYNC_SSH_KEY: /run/app-sync/deploy_key
  DOMOVOY_SYNC_KNOWN_HOSTS: /run/app-sync/known_hosts
  DOMOVOY_SYNC_STATE_DIR: /var/lib/domovoy/app-sync
  DOMOVOY_SYNC_EVENT_WEBHOOK_URL: https://events.example.com
  DOMOVOY_SYNC_EVENT_WEBHOOK_TOKEN_FILE: /run/app-sync/event_webhook_token
volumes:
  - /srv/domovoy:/config
  - /srv/domovoy-app-sync/deploy_key:/run/app-sync/deploy_key:ro
  - /srv/domovoy-app-sync/known_hosts:/run/app-sync/known_hosts:ro
  - /srv/domovoy-app-sync/event_webhook_token:/run/app-sync/event_webhook_token:ro
  - /srv/domovoy-app-sync/state:/var/lib/domovoy/app-sync
```

The image runs as any uid. ssh needs a passwd entry, so when the uid has none,
app sync writes one under the state directory and gives it to git and ssh
through nss_wrapper; the engine is not affected.

Packages installed by app sync go to the runtime site directory
(`/var/lib/domovoy/runtime-site`). Mount a volume there if they should
survive container recreation; otherwise the engine reinstalls them at start.

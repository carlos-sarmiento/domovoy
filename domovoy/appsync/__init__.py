"""Follow a Git branch of the apps from inside the container.

``domovoy supervise`` runs the engine and the app-sync process side by side.
App-sync fast-forwards the live checkout mounted at /config, checks that the
engine hot-reloaded what changed, installs new packages before a deploy that
changes startup dependencies, and then asks the supervisor to restart the
engine process. See docs/source/guides/app-sync.md.
"""

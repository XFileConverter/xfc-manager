# xfc-manager design (phase 2)

Status: **accepted** (2026-12-11). All recommendations in §0, and the smaller choices, were accepted. The approved architecture is in
[xfc-docs/architecture.md](https://xfileconverter.github.io/xfc-docs/architecture/) (§4–§10 there
are about the manager). This document turns them into a concrete package design. Core's
design, which this one builds on, is in `xfc-core/DESIGN.md`.

Everything in the manager is **standard library only** and targets **Python 3.13+**. It uses
core's modules (`versions`, `manifest`, `root`, `state`, `host`) and never the reverse.

---

## 0. Decisions (accepted)

| # | Topic | Problem | Recommendation |
|---|---|---|---|
| M1 | How an entry point gets the manager | Core's boot puts only `fmt.*` / `lib.*` requirements on `sys.path` and skips `xfc.manager` on purpose. So `xfc modules install` in the CLI can't import the manager today. | An entry point declares `requires = { "xfc.manager" = ">=0.1,<1" }`. Boot puts the manager's `src` on the path, exactly like a format module: one copy, no venv, the version taken from the process snapshot. **Core change** (core 0.2.0). |
| M2 | Starting XFC from a real root before the launcher exists | `xfcdev.py run` only works in a dev root (linked checkouts). A root that the manager filled has no way to start the CLI until phase 3. Creating a root also has a chicken-and-egg problem: something has to install the manager itself. | The manager gets two small commands, `python -m xfc_manager init ROOT` and `… run ENTRY -- ARGS`. `init` creates the layout, copies `uv` in, installs the Python runtime and then `xfc.core`, `xfc.manager` and every `default = true` module from the index, and writes plain script launchers (`xfc-cli` for sh, `xfc-cli.cmd` for Windows). Those scripts call `xfc_manager.launch`, which in phase 2 only finds the root and starts the entry point. Phase 3 adds the restart loop, activation at start, relocation repair and the native stub. The user-facing commands stay in the CLI (`xfc modules …`). |
| M3 | Python runtime layout | uv installs Python as `runtime/cpython-3.13.18-linux-x86_64-gnu/`, adds a symlink with an **absolute** path (breaks when the root moves), and by default also writes `python3.13` into `~/.local/bin` (outside the root). Core looks for `runtime/python-*` and picks the newest by **text** order, so `3.13.9` beats `3.13.10`. | The manager runs `uv python install --no-bin --install-dir <tmp>` and moves the result to `runtime/python-3.13.18/` (checked: the interpreter is relocatable). `installed.json` gets a pointer, `"runtime": {"python": "3.13.18"}`, which core reads instead of globbing (**core change**). Phase 2 installs one runtime, minor version 3.13. Patch upgrades (new dir + pointer switch) come with the launcher in phase 3. A minor upgrade (3.13 → 3.14) means rebuilding every venv, so it waits until it's needed. |
| M4 | Knowing which instances are running | `gc` must never delete a version a running process uses, and core/manager/entry updates may only activate when no other instance runs. Today the engine writes `state/instances/<pid>-<token>.snapshot.json` only while it converts, and deletes it after. Checking "is this pid alive" is wrong after pid reuse or a crash. | **Core change:** boot registers every entry process at start: `state/instances/<pid>-<token>.json` holds its snapshot, and the process keeps an OS lock on that file (`fcntl.flock` / `msvcrt.locking`) for its whole life. An instance is alive exactly when its file is locked. The OS releases the lock when a process dies, so crashes and pid reuse can't fool it. Workers use their host's file. |
| M5 | Where custom sources live | The plan puts `[[registry]]` and `[[module]]` lists into `config/xfc.manager.toml`. Core's config schema only has flat scalar fields, so `xfc config set` couldn't edit them and core's validation would reject them as unknown keys. | Split it. `config/xfc.manager.toml` stays a normal module config with flat fields: `channel`, `check_interval_hours`, `github_token`, `verify_attestations`. Sources go into `config/sources.toml` in exactly the format the plan shows, edited with `xfc modules source add / remove / list` or by hand. Secrets go into `config/secrets.toml` (mode `0600`). No core schema change is needed. |
| M6 | Custom sources and tokens: phase 2 or phase 4 | The roadmap puts custom sources and tokens in phase 4. The manager's acceptance tests (in the architecture) already include "duplicate id overrides" and "private repo works with a token". Most of phase 4 (index builder, viewer, issue form) is already done. | Do them **in phase 2**. The resolver, `installed.json`'s `source` field and the HTTP client are designed around them anyway, so adding them later would mean reworking all three. Tokens: `env:NAME`, `file:path`, `keyring:name` (only when the optional `keyring` package is importable, never a dependency). Phase 4 keeps only auto-discovery of `xfc-module` repos. |
| M7 | How downloads are verified | The plan says "sha256 (and attestation)". Checking a Sigstore attestation needs crypto that isn't in the standard library. sha256 alone only proves the file is the one the index lists. It doesn't help if the release itself was replaced by someone with write access to the repo. | Always check sha256 and also that the zip's manifest has the expected id, kind and version. Attestations are checked only if `verify_attestations = true` **and** `gh` is on the PATH (`gh attestation verify <zip> --repo <owner/name>`; gh refuses `--owner` together with `--repo`). The default is off. The docs say plainly what sha256 does and doesn't protect against. |
| M8 | Rolling back after a config migration | Core migrates a module's config the first time a new version loads it (accepted in core's §4), and it refuses a file written by a *newer* schema. So after rolling back to the old version, the module can't read its own config. | Before activating a version with a higher `config.schema-version`, the manager saves the current file as `state/config-backup/<id>@<old version>.toml`. `rollback` puts it back. |
| M9 | Reusing a venv when the lock didn't change | The plan says a new version with the same lock hash reuses (hardlinks) the old venv. Copying a venv by hardlinks has to rewrite absolute paths in `pyvenv.cfg`, scripts and `RECORD` files. | Drop it. Every version gets its own venv from `uv pip sync`. Every file already comes from uv's cache as a hardlink, so it takes well under a second and needs no network (checked: two Pillow venvs share one inode per file). |
| M10 | What `xfc modules update` does in the CLI | Entry points decide the update flow (§10 of the plan). The CLI needs a concrete policy. | `xfc modules check` lists updates. `xfc modules update [ID…]` stages them, activates the converters, formats and libraries immediately (`live_ok`), and activates core, manager and the CLI itself only if no other instance runs. Otherwise they stay staged and the next start activates them (phase 3). At most once every `check_interval_hours` (default 24, `0` = never), any CLI command checks in the background and prints one line to stderr: "2 updates available: xfc modules update". It never installs anything on its own. |

Smaller choices made without asking (say if you disagree):
- Only one manager operation runs at a time: a lock on `state/manager.lock`. A second one waits up to 10 s, then fails with "another operation is running (pid …)". Core keeps reading `installed.json` without a lock (it is written atomically).
- A new version is unpacked straight into its final dir `modules/<kind>/<name>/<ver>/` with a marker file `.xfc-incomplete`. The marker is removed only after the venv is built and the probe passed. `repair` and `gc` delete dirs that still have the marker. Core never sees them, because `installed.json` doesn't point at them.
- Zip extraction rejects absolute paths, `..`, links and anything outside the target dir.
- A module installed only because another one requires it is marked `requested: false`. `uninstall` removes such modules when nothing needs them any more. `uninstall` refuses a module that other modules require (it lists them; `--force` overrides), and never removes `xfc.core` or `xfc.manager`.
- `link PATH` and `unlink ID` add and remove `path` sources (like the dev root). The manager never updates a linked module.
- Downloads are cached as `cache/downloads/<sha256>.zip`. `gc` removes the ones no installed version uses.
- Private assets: the manager follows GitHub's redirect to the storage host by hand and drops the `Authorization` header there. urllib would send the token on, and the storage host then rejects the request.
- TLS uses the runtime's default certificates. Checked on Linux: the uv-managed Python finds the system store. CI checks macOS and Windows. `SSL_CERT_FILE` works as an override.

---

## 1. Package layout

```
src/xfc_manager/
├─ __init__.py        __version__; the public API re-exported (Manager, Update, …)
├─ __main__.py        python -m xfc_manager init | run | <admin commands>  (M2)
├─ errors.py          ManagerError hierarchy (NetworkError, IntegrityError, ResolveError, …)
├─ lock.py            cross-platform file lock (manager.lock, instance files)
├─ http.py            urllib client: ETag cache, tokens, redirects without auth, retries
├─ sources.py         sources.toml + secrets: Source, token references, merge rule (M5, M6)
├─ index.py           registry index and GitHub-releases readers → Candidate releases
├─ state.py           read-modify-write of installed.json under the lock
├─ resolver.py        choose versions: requires, platform, channel, pins, dependants
├─ fetch.py           download, sha256, zip check + safe extraction, attestation (M7)
├─ envs.py            uv: runtime install (M3), venv build from pylock.toml
├─ instances.py       live instances and the versions they use (M4)
├─ manager.py         Manager: check_updates / stage / activate / rollback / install / …
├─ launch.py          minimal root launcher (M2); phase 3 grows it
└─ init.py            create a root
```

The public API is `xfc_manager.Manager` and the dataclasses it returns. Everything else may
change in minor releases until 1.0.0.

## 2. Public API

```python
m = Manager(root)                         # reads sources + config; no network yet

m.check_updates(ids=None) -> list[Update]           # ETag-cached; safe from a thread
m.search(text) -> list[ModuleInfo]                  # from the merged index
m.info(id) -> ModuleInfo                            # versions, installed state, formats

plan = m.plan_install(ids)      -> Plan             # what install would do (for a prompt)
plan = m.plan_update(ids=None)  -> Plan
result = m.stage(plan, progress=None) -> StageResult
m.activate(ids | "all", live_ok=False) -> ActivateResult    # activated vs deferred
m.install(ids, progress=None)   # = plan_install + stage + activate
m.uninstall(ids, purge=False, force=False)
m.rollback(id)
m.pin(id, version=None) / m.unpin(id)  # pins the active version; another version is refused
m.link(path) / m.unlink(id)
m.verify() -> list[Problem]     # sha256 of installed zips, venv present, manifests load
m.repair()                      # incomplete dirs, stale root path, missing venvs
m.gc()                          # versions nothing uses, old downloads, uv cache prune
```

```python
@dataclass(frozen=True)
class Update:
    id: str
    current: Version
    target: Version
    source: str  # "registry:official", "registry:<name>", "repo:<owner/name>"
    changelog_url: str
    live_ok: bool  # converters, formats, libraries: no restart needed
    with_dependants: list[str]  # modules updated together so their requires stay valid


@dataclass(frozen=True)
class Plan:
    install: list[Candidate]  # in dependency order
    held_back: dict[str, str]  # id → reason ("conv.x requires fmt.raster <1")
```

`progress` is a callback `(module_id, stage, fraction | None)`, with `stage` one of
`download`, `verify`, `extract`, `venv`, `probe`.

## 3. Sources and the merged index (`sources.py`, `index.py`)

`config/sources.toml` (M5), the format from the plan's §6:

```toml
[[registry]]                      # the official registry is implicit, priority 0
name = "company"
index = "https://raw.githubusercontent.com/acme/xfc-registry/main/index.json"
priority = 10
token = "env:ACME_GH_TOKEN"

[[module]]                        # a single repo, no index needed
id = "conv.pillow"
repo = "me/xfc-conv-pillow-fork"
channel = "beta"
token = "keyring:github-me"
```

- **Merge:** registries in ascending priority, then the `[[module]]` entries. A duplicate id
  replaces the whole entry, a new id is added. Overriding `xfc.core`, `xfc.manager` or an
  entrypoint needs `confirm_core_override = true` on that entry. Without it, the entry is
  ignored with a warning.
- **Registry indexes** are read in the existing `index.json` schema 1. Releases without all
  assets were already filtered out by the registry.
- **`[[module]]` repos** are read with `GET /repos/{o}/{r}/releases?per_page=10`. Each release
  needs `module.zip` and `xfc-manifest.json` (a `SHA256SUMS` asset isn't read). The checksum of
  `module.zip` is the API's asset `digest`, cross-checked with the manifest's
  `assets["module.zip"].sha256`; without a digest, the manifest's record alone. The manifest
  asset of a release is fetched only when the resolver looks at that release.
- **HTTP cache:** `state/index-cache/<sha256 of URL>.{json,meta}`, conditional requests with
  `If-None-Match`. A `304` costs no rate limit. When the network is down, the cached copy is used
  and the result is marked stale ("offline: using the index from 3 h ago").
- **Token for a request:** the entry's own token, else `[github] token` from the manager config,
  else none. `env:` is read from the environment, `file:` from a file relative to the root,
  `keyring:` from the OS keyring. A token is never logged and never written to `installed.json`.

## 4. `installed.json` schema (written only by the manager)

Core's reader (§7.2 of core's design) stays as it is and keeps reading only `active`. The schema
number stays 1, because the change only adds fields.

```json
{
  "schema": 1,
  "root": "/last/seen/root",
  "runtime": {"python": "3.13.18"},
  "modules": {
    "conv.pillow": {
      "active":   {"version": "0.2.0", "source": "registry:official",
                   "repo": "XFileConverter/xfc-conv-pillow", "tag": "v0.2.0",
                   "sha256": "…", "lock": "<sha256 of pylock.toml>",
                   "installed_at": "2026-12-11T10:00:00Z"},
      "staged":   null,
      "previous": {"version": "0.1.0", "…": "…"},
      "pinned": null,
      "channel": "stable",
      "requested": true
    }
  }
}
```

- `pinned`: `null`, or the version string the module is held at (always its active version).
- `channel`: `stable`, or `beta` (pre-releases allowed).
- Every write is read-modify-write under `state/manager.lock`, then `atomic_write`.

## 5. Resolver (`resolver.py`)

The input is the set of modules to change, the installed state and the merged candidates. The
output is a `Plan`.

1. **Candidates per module:** releases from its source that match the platform, the runtime's
   Python (`requires_python`), the channel (pre-releases only on `beta`) and the pin, newest
   first.
2. **Constraints:** the `requires` of every module that will be active afterwards, both the
   changed and the unchanged ones. Because formats, libraries, core and the manager exist in only
   **one** active version per root, two modules that need incompatible versions of `fmt.raster`
   really do conflict.
3. **Search:** depth-first and newest first, with backtracking. A module that's missing but
   required is added (`requested: false`). The graph is small (tens of modules), so a simple
   search is enough.
4. **Dependants:** if an update of X breaks the `requires` of an installed Y, the resolver first
   tries a newer Y that accepts the new X (it's added to `with_dependants`). If no such Y
   exists, it holds X back at the newest version that keeps Y working, and says why in
   `held_back`.
5. Linked (`path`) and pinned modules never change. They only contribute constraints.

## 6. Staging (`fetch.py`, `envs.py`)

Per module, in dependency order. **Nothing that's active is touched:**

1. Download `module.zip` to `cache/downloads/` (resumable through a `.part` file). Check its
   size and sha256 against the index. On a mismatch, stop and change nothing.
2. Optionally verify the attestation (M7).
3. Check the zip: safe paths, `pyproject.toml` present, manifest id / kind / version as expected.
4. Unpack to `modules/<kind>/<name>/<ver>/` with the `.xfc-incomplete` marker.
5. Venv, only if `project.dependencies` isn't empty:
   `uv venv --python <runtime python> <dir>/.venv` and then
   `uv pip sync --python <dir>/.venv <dir>/pylock.toml`. If there's no `pylock.toml`, use
   `uv pip install` with the dependencies. Environment: `UV_CACHE_DIR=<root>/cache/uv`,
   `UV_NO_CONFIG=1` (a user's uv config can't change what gets installed),
   `UV_PYTHON_DOWNLOADS=never`. uv's output goes to `logs/xfc.manager.log`.
6. Probe with a **trial snapshot**, which is the current snapshot with the staged versions
   swapped in. A converter gets a real worker and its `probe`. Other kinds get a new boot mode,
   `check` (**core change**): set up the paths and import the entry target or format API, then
   exit 0.
7. Remove the marker and record the version as `staged`.

If any step fails, the version dir is deleted and the module's state doesn't change. Other
modules in the same plan that don't depend on it carry on.

## 7. Activation, rollback, gc

- **activate:** `staged` → `active` and the old active → `previous`, in one atomic write.
  Modules that aren't `live_ok` (core, manager, entrypoints) are activated only when no instance
  other than the caller is alive (M4). Otherwise they stay staged and `ActivateResult.deferred`
  lists them. Before activating, the config backup is written (M8).
- **rollback(id):** `previous` → `active` (the version dir is still there), the config backup
  is restored, and the rolled-back version becomes `pinned` so the next update doesn't bring it
  straight back (`unpin` undoes that). A staged version of the module is dropped, and `activate`
  never activates a staged version of a pinned module that differs from the pin. A rollback is
  refused when a requirement would no longer hold (it names the dependants), like `activate`.
- **gc:** deletes version dirs that aren't active, staged or previous for any module and that no
  live instance uses. Also deletes incomplete dirs, downloads no installed version uses, and runs
  `uv cache prune`. On Windows a dir that's still in use is skipped and retried next time.

## 8. Root creation and the minimal launcher (M2, M3)

```
python -m xfc_manager init ROOT [--registry URL] [--modules ID…] [--no-defaults]
```

1. Create the layout. Copy `uv` from `$XFC_UV` or the `PATH` into `runtime/` (downloading uv
   is the distribution's job, phase 5).
2. Install the runtime Python (M3).
3. Install `xfc.core` and `xfc.manager` from the index, then the `default = true` modules for
   this platform, via the normal resolver and staging, then activate everything.
4. Write the launchers for every installed entry point: `<launcher>` (sh, `chmod +x`) and
   `<launcher>.cmd`. Each one is two lines that call
   `runtime/python-X/… -I -c "<launch shim>" <core src> <manager src> <entry id> -- "$@"`
   with paths relative to the script's own location. The launch shim is the boot shim's twin:
   it puts both `src` paths on `sys.path` and calls `xfc_manager.launch.main()`. The scripts
   are regenerated after every activation, because the core and manager versions in them change.

`launch` in phase 2: find the root from `XFC_ROOT` or the script's location, build the snapshot,
and run the entry the way boot does. Its exit code is passed through.

## 9. Changes in other repos

| Repo | Change |
|---|---|
| `xfc-core` → 0.2.0 | Boot adds the `xfc.manager` src for modules that require it (M1). The runtime pointer from `installed.json` (M3). The instance registry with OS locks (M4), with `instances.py` in core so the manager and the launcher share it. Boot mode `check` (§6). `Root` gets `index_cache_dir`, `downloads_dir`, `uv_cache_dir`, `sources_file`, `secrets_file`. |
| `xfc-cli` → 0.2.0 | Requires `xfc.manager`. `xfc modules list / search / info / check / install / update / uninstall / rollback / pin / unpin / link / unlink / verify / repair / gc / source …`. The background update notice (M10). On `NoRouteError`, the CLI looks up the index catalog: "install conv.foo to convert HEIC → JPG". |
| `xfc-dev` | `dev-root` also links `xfc-manager`. `new-module`: no change. |
| `xfc-registry` | `modules/xfc.manager.toml` (`default = true`) after the first release. |
| `xfc-docs` | The architecture gets the M-decisions. New page "Managing modules" (users) and a section on custom sources and tokens. |
| `.github` | Nothing, unless core 0.2.0 changes the manifest rules. Then bump `ci/core-ref` and move `v1`. |
| GitHub | Create the `xfc-manager` repo (push and apply the settings). **Only with your go-ahead.** |

## 10. Tests

All tests run offline against a **local HTTP fixture** (`http.server` in a thread). It serves a
fake `index.json`, a fake GitHub releases API, module zips built by the tests, and a tiny
pure-Python wheel built with `zipfile`. The fake modules' `pylock.toml` points at that wheel. The
tests need the real `uv`, which CI already installs.

Acceptance tests (from the architecture's "Manager" milestone):
- Staging while a fake instance holds its lock leaves its version dir untouched, and
  activation of core is deferred.
- A sha256 mismatch aborts without any change to the disk or `installed.json`.
- Two modules that need different versions of the same Python package both work.
- The same package in two venvs is one inode (`os.stat(...).st_ino`, skipped where hardlinks
  aren't possible).
- A `[[module]]` source with a duplicate id overrides the registry entry, and its updates keep
  coming from the override.
- A private repo with a token works, and the token isn't sent to the storage host after the
  redirect.
- Killing the process during staging leaves the active version intact, and `repair` cleans up.
- Resolver: a conflicting format version is held back with a reason, dependants are updated
  together, pins and links are respected, and pre-releases appear only on `beta`.

Plus one **online** smoke test, run manually and in CI on a schedule: `init` a temp root from the
real registry, then run `xfc-cli convert x.png -t webp` through the generated launcher.

## 11. Implementation order

Each step is a commit with its tests.

1. Core 0.2.0 changes (§9) in `xfc-core`, released first, because the manager requires it.
2. `errors`, `lock`, `http` (against the fixture: ETag, 304, offline cache, auth redirect).
3. `sources`, `index` (merge rule, tokens, GitHub releases reader).
4. `state`, `resolver` (pure logic, the largest test set).
5. `fetch`, `envs` (zip safety, sha256, uv venvs, runtime install).
6. `instances`, `manager` (stage / activate / rollback / uninstall / gc / verify / repair).
7. `init`, `launch`, `__main__`. Then the online smoke test.
8. `xfc-cli` 0.2.0 commands. Then the docs, the registry entry and the releases.

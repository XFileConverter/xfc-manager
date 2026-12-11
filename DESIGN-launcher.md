# Root launcher design (phase 3)

Status: **draft, for review** (2026-12-11). It builds on the manager design (`DESIGN.md`, phase 2)
and on §10 of the [architecture](https://xfileconverter.github.io/xfc-docs/architecture/). The
roadmap's phase 3 is: root discovery, instance tracking, restart (exit code 75), activation at
start, and self-update via re-exec.

What exists after phase 2: `init` writes two scripts per entry point (`xfc-cli`, `xfc-cli.cmd`).
They call `xfc_manager.launch.main()`, which finds the root and runs the entry point as a child
process. Staged core, manager and entry versions are activated only by `xfc modules update` when
nothing else runs. Nothing activates them later, nothing restarts, and nothing notices a moved root.

---

## 0. Decisions (to review)

| # | Topic | Problem | Recommendation |
|---|---|---|---|
| L1 | One process or two | Restart (exit 75) needs a parent that waits for the entry point. A second Python process costs startup time on every command. | **The launcher always stays as the parent.** A detached relaunch would lose the terminal (the shell prompt comes back while the program still runs), so it's not an option for the CLI. To keep startup fast, the launcher's normal path imports only core's `root`, `state` and `instances`. It imports `Manager` only when there's work to do (staged versions, a moved root, a restart). Target: under 50 ms more than starting the entry point directly; measured in a test. |
| L2 | Launcher files that never change | The phase-2 scripts contain the runtime, core and manager versions, so they're rewritten after every activation. **This is a bug on Windows:** `cmd.exe` reads a `.cmd` file line by line by byte offset while it runs. `xfc modules update` runs *inside* `xfc-cli.cmd`, rewrites it, and when Python exits, cmd goes on reading the new file at the old offset. The native stub (phase 5) needs the same information without being rebuilt. | **The launcher files become fixed text**, and the versions move into a pointer file, `state/launch.txt`: three lines, each a path relative to the root (python, core `src`, manager `src`). The manager writes it atomically at every activation. The sh script reads it with `read`, the `.cmd` with `set /p`, and the phase-5 stub reads the same file. Launcher files are then only written by `init` and when their template changes. The `.cmd` is one parenthesised block, so cmd parses all of it before it runs anything. That also makes the one-time migration of phase-2 roots safe. |
| L3 | The launcher and its child are both instances | `others_running()` would count the CLI's own launcher parent as "another instance". Then `xfc modules update` could never activate core again. Without registering the parent, though, `gc` could delete the manager version the waiting launcher runs from. | **The launcher registers as an instance** (`module = "launcher"`, its snapshot is core + manager) and passes its token to the child in `XFC_LAUNCHER`. The child's instance file records it as `parent`. **Core change:** `others_running()` leaves out the caller's own launcher. Before a re-exec (L5), the old launcher unregisters itself. |
| L4 | Activation at start | Two launchers that start together could both see "no one else is running" and activate while the other one is already starting. Waiting for `manager.lock` would delay a start behind a long staging run. | Order: **register first, then look for others.** Then at least one of two simultaneous starts sees the other one and defers, which is safe. Activation runs only if the manager lock is free right now (no waiting); otherwise it's tried at the next start. After something was activated, `gc(prune_uv_cache=False)` removes versions nothing uses. `uv cache prune` stays in `xfc modules gc`, because it can be slow. |
| L5 | Self-update via re-exec | When the launcher activates core or the manager, it's still running the old code. | After such an activation the launcher starts itself again with the new paths from `state/launch.txt`, with `XFC_LAUNCH_REEXEC=1` so the new one doesn't activate again. POSIX: `os.execv` (same pid, same terminal). Windows has no real exec: the old launcher unregisters, starts the new one, waits, and passes its exit code on. |
| L6 | Restart protocol | The plan has one `state/restart.json`, so two instances restarting at once would overwrite each other. An entry point (or a library it uses) might exit with 75 for its own reasons, and that would loop. | `xfc_manager.restart(argv=None, resume_state=None)` writes `state/restart/<launcher token>.json` (argv + resume state) and exits 75. **The launcher restarts only on 75 *and* its own restart file**; a bare 75 is passed through. The relaunched entry gets `XFC_RESUME=<file>` and reads it with `xfc_manager.resume_state()`. At most 5 restarts per minute, then it stops with an error. Without a launcher parent (`XFC_LAUNCHER` unset, e.g. a dev run), `restart()` starts the root launcher detached and exits; for a console entry point it prints that it did. |
| L7 | Crash right after an update | The plan says "offer a rollback when an updated entry point crashes within N seconds". For a CLI, a normal error exit (file not found → 1) isn't a crash, and a broken CLI can't run `xfc modules rollback`. | **Core change:** boot exits with **70** (`EX_SOFTWARE`) when the entry target raises an uncaught exception or can't be imported, and writes the traceback to the log. If the entry exits with 70 and core, the manager or that entry point was activated in the last 24 h (new field `activated_at`) with a `previous` version, the launcher says so. On a terminal it asks "Roll back entry.cli 0.3.0 → 0.2.0? [y/N]"; otherwise it prints the command. **Launcher-only commands** work even when the entry point is broken: `xfc-cli --xfc-launcher status / rollback ID / activate / repair`. Only that exact first argument is reserved; everything else goes to the entry point unchanged. |
| L8 | Relocation at start | `repair()` already updates the stored root, but nothing calls it on its own. | When `installed.json`'s `root` differs from the current root, the launcher runs `repair()` before the entry point starts and logs "the root moved from …". Nothing else depends on the old path: venvs are never executed, the runtime is relocatable, every stored path is relative. A linked (`path`) module whose checkout didn't move along is reported, not fixed. |
| L9 | Python runtime patch upgrades | Decision M3 deferred them to phase 3. But which patch versions exist depends on the version of the root's own `uv`, and `uv` can't be updated before phase 5. So in phase 3 there would almost never be a newer patch to install. | **Move them to phase 5, together with updating uv.** Phase 3 only makes the launcher ready: `state/launch.txt` already contains the interpreter path, and a runtime change re-execs like a core change (L5). Later, a runtime upgrade is a new `runtime/python-X/` dir plus one write of the pointer file. |
| L10 | Native stub | The plan lists the stub (`xfc-launcher-stub`, Rust) with the launcher, but the roadmap puts it in phase 5, and only the stub needs code signing. | **Keep it in phase 5.** Phase 3 fixes the contract the stub will use: find the root from its own path, read `state/launch.txt`, set `XFC_ROOT`, and exec `python -I -c <LAUNCH_SHIM> <core> <manager> -- <entry id> args`. The acceptance test "launcher self-replacement on Windows" becomes: **updating core and the manager while `xfc-cli.cmd` runs works on Windows CI.** Replacing a running `.exe` (rename to `.old`) is tested with the stub in phase 5. |

Smaller choices made without asking (say if you disagree):
- **Ctrl+C:** while the child runs, the launcher ignores SIGINT; the terminal sends it to the child too, and the child decides what to do. SIGTERM to the launcher is passed on to the child. The child's exit code (130 for Ctrl+C) is passed through.
- `activated_at` is added to the version records in `installed.json`. Older records don't have it and count as "not recent". The schema stays 1.
- The launcher logs to `logs/launcher.log` (activations, re-execs, restarts, moves). It never prints anything on the normal path.
- `xfcdev.py run` keeps starting the entry point directly (a dev root has no runtime and nothing staged). `restart()` falls back to the detached relaunch there (L6).
- The CLI itself needs no change: `xfc modules update` already activates core and the CLI when nothing else runs, and with L3 it now succeeds while running under its own launcher. Deferred updates now really take effect at the next start.

---

## 1. Start sequence (`xfc_manager.launch.main`)

```
xfc-cli args…  (script or stub: XFC_ROOT=<own dir>, python/core/manager from state/launch.txt)
│
├─ 1. first arg is --xfc-launcher → launcher command (L7), exit
├─ 2. register the launcher instance (L3)
├─ 3. read installed.json (no lock)
│     root moved?            → Manager.repair()                        (L8)
│     staged and no others,  → try manager.lock without waiting        (L4)
│     not a re-exec?            activate everything staged
│                               gc(prune_uv_cache=False)
│                               core/manager/runtime changed → re-exec (L5)
├─ 4. start the entry point: runtime python -I -c <boot shim> <core src> entry <id>@<ver> -- args
│     env: XFC_ROOT, XFC_LAUNCHER=<token>, XFC_RESUME (after a restart)
└─ 5. wait
      75 + state/restart/<token>.json → back to 3 with the stored argv  (L6)
      70 + recent activation           → offer the rollback             (L7)
      anything else                    → exit with that code
```

## 2. Files

| Path | Written by | Read by |
|---|---|---|
| `state/launch.txt` | manager, at every activation | launcher scripts, the phase-5 stub |
| `state/restart/<token>.json` | `xfc_manager.restart()` | its launcher; deleted after it's read |
| `state/instances/<pid>-<token>.instance.json` | core (now with `parent`) | manager, launcher |
| `logs/launcher.log` | launcher | people |
| `<launcher>`, `<launcher>.cmd` | `init`, and the manager when the template changed | the shell |

## 3. Changes per repo

| Repo | Change |
|---|---|
| `xfc-core` → 0.3.0 | Instance `parent` field from `XFC_LAUNCHER`, and `others_running()` leaves out the caller's own launcher (L3). Boot exits 70 on an uncaught exception in the entry target (L7). `Root.launch_file`, `Root.restart_dir`. |
| `xfc-manager` → 0.2.0 | `launch.py` rewritten (§1), with the restart loop, re-exec, relocation and launcher commands. `state/launch.txt` written at activation, fixed launcher scripts (L2), `activated_at`, `restart()` and `resume_state()` in the public API. Requires core `>=0.3,<1`. |
| `xfc-cli` | No code change. Released only if the manager's new requirement makes a new manifest necessary. |
| `xfc-docs` | Architecture §2 and §10–§11 updated (pointer file, restart file, exit codes 70/75, stub contract). "Managing modules" gets a short section on how updates take effect, and on `--xfc-launcher`. |
| `xfc-registry`, `.github`, `xfc-dev` | Nothing. |

## 4. Tests

The architecture's launcher acceptance tests, using a small **test entry point** built by the tests
that can call `restart()`, crash, or sleep:
- stage + `restart()` → the new version runs with the same args and gets its resume state;
- stage without a restart → the next start activates it;
- two instances running → activation is deferred, and the CLI under its own launcher is *not*
  counted as a second instance;
- core and manager staged → the launcher re-execs and the entry runs on the new core;
- killing the process during staging → the active version is intact (already covered in phase 2);
- moving the root folder → it still runs, and `installed.json` has the new root;
- a bare exit 75 isn't restarted, and a restart loop stops after 5;
- exit 70 after a recent activation → the rollback hint, and `--xfc-launcher rollback` works;
- Windows: activating core and the manager while `xfc-cli.cmd` is running finishes cleanly (CI);
- startup overhead of the launcher stays under the limit (L1).

Plus the online smoke test from phase 2, extended: `init`, update the CLI to a staged dummy
version, then start it again through the launcher.

## 5. Implementation order

1. `xfc-core` 0.3.0 changes and their tests; release (the manager requires it).
2. Manager: `state/launch.txt`, fixed scripts, migration of phase-2 roots.
3. Manager: launcher start sequence, launcher instance, activation at start, re-exec.
4. Manager: `restart()` / `resume_state()`, the restart loop, exit 70 handling, `--xfc-launcher`.
5. Docs, then releases (core 0.3.0, manager 0.2.0) and the smoke test on a real root.

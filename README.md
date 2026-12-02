# hermes-patch-queue

Keep your local fixes to [Hermes Agent](https://github.com/NousResearch/hermes-agent) alive across its native updates.

If you run Hermes from its git checkout, you probably carry a few fixes that upstream has not
merged yet. `hermes update` parks them in a stash or trips over them, and a fix you forgot about
quietly stops running. This tool keeps each fix as a *unit* (one patch file, plus the tests that
prove it) and turns the nightly update into a transaction:

1. take the units off the live tree;
2. run the native update, unchanged;
3. put each unit back and run its own tests;
4. set aside only the units that no longer apply or fail their tests, and keep all the others;
5. restart the gateway only when the code it serves differs from the tree.

Every run leaves a JSON report, and a daily check tells you, one line per problem, what needs a
look. Nothing fails silently: an unreadable queue, a missed night or a stuck run all show up.

It started as a personal tool. It runs every night on one machine with a dozen units and has a
test suite, but few users so far: reports of what breaks on yours are welcome.

## The four commands

| Command | What it does | Writes to |
|---|---|---|
| `bin/patch-queue-update` | the update transaction above, for a nightly schedule | the live tree, the queue (retired units), reports |
| `bin/patch-queue-check` | reads the last report, the native update receipts and the live tree; prints nothing when all is well | nothing |
| `bin/patch-queue-preflight` | applies the queue on upstream `main` before the next release and names the first upstream commit that broke a unit | its own cache |
| `bin/patch-queue-rehearse` | replays the transaction now, on a throwaway copy, under a near-empty environment | a temporary directory (its summary stays there) and a work clone in its cache |

## Requirements

- Hermes Agent installed from its git checkout, as the official installer does
  (`~/.hermes/hermes-agent`), following `main` or the stable channel (detached on a release tag).
  Tested with v0.23.6.
- macOS or Linux, Python 3.9 or newer (standard library only), git. The rehearsal needs bash.
- To run this repository's tests: pytest.

## Install

```bash
git clone https://github.com/enzo-adami/hermes-patch-queue.git ~/src/hermes-patch-queue
mkdir -p ~/.hermes/patch-queue/patches ~/.hermes/logs/patch-queue
[ -e ~/.hermes/patch-queue/queue.json ] || echo '{"schema": 1, "patches": []}' > ~/.hermes/patch-queue/queue.json
```

Nothing else to install: each script runs from where it is (`queue_store.py` stays next to
`patch-queue-update`). Then add your units and schedule the commands ([Scheduling](#scheduling)).
The queue, the reports and Hermes' receipts live under `HERMES_HOME` (default `~/.hermes`). The
preflight and the rehearsal keep a cache in `~/Library/Caches/hermes-patch-queue` on macOS,
`~/.cache/hermes-patch-queue` elsewhere.

## The queue

```
~/.hermes/patch-queue/
├── queue.json
└── patches/
    ├── 110-gateway-timeout.patch
    └── 111-cli-typo.patch
```

`queue.json` lists the units in the order they are applied
([a fuller example](examples/queue.example.json)):

```json
{
  "schema": 1,
  "patches": [
    {
      "id": "110-gateway-timeout",
      "file": "patches/110-gateway-timeout.patch",
      "status": "active",
      "effect": "gateway",
      "tests": ["tests/gateway/test_gateway_timeout_fix.py"]
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `id` | unique name of the unit |
| `file` | the patch: a path under `patches/`, holding a diff made from the checkout's root that `git apply` accepts |
| `status` | only `active` units are handled; any other value (`disabled`, `retired`) is ignored. A run sets `retired` itself when upstream absorbed the unit |
| `effect` | `gateway` (the default) when the running gateway loads this code: the run restarts the gateway when needed. Any other label (`cli`, `tests`, `build`) never triggers a restart |
| `tests` | test paths relative to the checkout, run once the unit is back. Without tests, a unit is trusted as soon as it applies |
| `alternatives` | optional: versions of the same fix ported ahead for the coming upstream (see [When a unit stops applying](#when-a-unit-stops-applying)) |

Other keys are kept as they are, so you can add notes (`"upstream": "issue #1234"`).

Convention: give each unit a leading number and reuse it in its id and in all its patch files
(`110-gateway-timeout`, `patches/110-gateway-timeout.patch`, `patches/110-gateway-timeout.v2.patch`).
Two units never share a number.

## Adding a unit

1. Write the fix in a scratch worktree of the installed commit, so that the patch holds your
   change and nothing else. If it touches lines that an earlier unit changes, commit the earlier
   units in that worktree first, in queue order (`git apply --index <patch>` for each, then
   `git commit -qm units`): the diff against `HEAD` then holds your change only.

   ```bash
   cd ~/.hermes/hermes-agent
   git worktree add --detach /tmp/fix-110 HEAD
   cd /tmp/fix-110
   # edit, and add a test that fails without the fix
   git add -N tests/gateway/test_gateway_timeout_fix.py   # new files only: makes them part of the diff
   git diff --binary HEAD > ~/.hermes/patch-queue/patches/110-gateway-timeout.patch
   cd ~/.hermes/hermes-agent && git worktree remove --force /tmp/fix-110
   ```

2. Add its entry to `queue.json` with `"status": "disabled"`.
3. Rehearse it: `~/src/hermes-patch-queue/bin/patch-queue-rehearse 110-gateway-timeout`. The unit
   is activated in the copy only. Exit 0 means it applies and its tests pass, run the way the
   scheduled update will run them.
4. Set `"status": "active"`. The next run applies it, tests it and restarts the gateway if needed.
   To have it now, apply it yourself and restart the gateway:
   `git -C ~/.hermes/hermes-agent apply ~/.hermes/patch-queue/patches/110-gateway-timeout.patch && hermes gateway restart`.

## What a run does

- Units come off in reverse order and go back in queue order. A unit already contained in HEAD is
  left alone; if that HEAD is also in `origin/main`, upstream absorbed the unit and it is retired
  from the queue (a notice, not an alert).
- Whatever is still modified once the units are off is work outside the queue. The native update
  stashes it (`--keep-stash`) and nothing reapplies it blindly; the report names the stash.
- The update itself is `hermes update --yes --keep-stash`, as is.
- A unit that applies runs its tests. If they fail, it comes back off the tree (`rejected_tests`);
  a unit that no longer applies is a `conflict`. Either way only that unit is set aside, and the
  others go on.
- When Hermes' test runner never gets to judge the tests (its test environment failed to start,
  say), the run tries once more, then reports the unit as applied but untested, not as failed.
- If the run fails, or gets SIGINT or SIGTERM, between taking the units off and putting them back,
  it puts back the units not settled yet before it exits. An interrupted run never restarts the
  gateway.
- macOS: the native update stops the Hermes desktop app when it swaps the bundle. If the app was
  open before the run, it is reopened afterwards.
- A run holds a lock (`patch-queue/.runner.lock`). A second run started meanwhile writes a
  `skipped` report and exits.

## Reading the results

`patch-queue-update` prints one line (`patch-queue-update <stamp>: <head before> -> <head after>, unit=state, …`), then its
alerts and notices, and exits 1 when there is at least one alert. Its report is
`~/.hermes/logs/patch-queue/run_<stamp>.json`, copied to `latest.json`; the update's own output is
in `run_<stamp>.log`, and the full output of a failed test run in `tests_<stamp>_<hash>.log`.

| State of a unit | Meaning |
|---|---|
| `applied` | put back on the new tree; its tests pass, or it has none |
| `already_applied` | the tree already holds it, or a HEAD not yet seen upstream does: kept as is |
| `absorbed` | contained in a HEAD that is in `origin/main`: retired from the queue |
| `conflict` | no longer applies: set aside |
| `rejected_tests` | applies, but its tests fail: taken back off and set aside |
| `rescue_failed` | could not be put back after a failed run: set aside |

`patch-queue-check` exits 0 and prints nothing (or only `note:` lines) when all is well, 1 when it
lists problems (one line each, then where the reports are), and 2 when the check itself failed,
in which case nothing is verified. It
reports a missing, stale or unreadable last report and that report's alerts; no successful native
update in the last 36 hours (`--max-age-hours`); a live tree on neither `main` nor a stable
release; changes outside the queue, which the next update would stash; local commits on `main`
outside the queue. While an update runs, it only checks that the run is not stuck.

`patch-queue-preflight` exits 0 when every active unit applies on an upstream `main` read less than
72 hours ago, and 1 when a unit no longer applies or when it cannot see upstream. Its last line is
the verdict; `--report` gives the detail per unit. `--offline` downloads nothing, `--force` fetches
now, `--base <sha>` tries the queue on a given commit without recording a verdict. It writes only to
its cache (`~/Library/Caches/hermes-patch-queue` on macOS, `~/.cache/hermes-patch-queue`
elsewhere), safe to delete. The live tree lends it its git objects read-only, so a fetch downloads
only the difference with upstream.

`patch-queue-rehearse [unit]` exits 0 when the rehearsed run ends without an alert, with the run's
code otherwise, and with 2 to 5 when the rehearsal itself could not be set up (missing
prerequisite, failed copy or worktree, a unit unknown or no longer applying on the live base). Its
summary and logs stay in `$TMPDIR/patch-queue-rehearsal.*/output`. It replaces `hermes update` with `true` and does not
restart the gateway: its verdict covers putting the units back and their tests. It needs a Python
with pytest and Hermes' test dependencies, found by default in Hermes' own test environment
(`~/.hermes/installs/*/test-environment`), or given in `PATCH_QUEUE_TEST_PYTHON`.

## When a unit stops applying

A unit set aside is off the tree: its fix no longer runs until you port it.

1. **Find what changed.** `patch-queue-preflight --report` names, for each unit that no longer
   applies on upstream `main`, the first upstream commit that broke it. For a unit a run already
   set aside, the report's `detail` holds git's refusal, and `tests_tail` the failing tests.
2. **Did upstream fix the same thing?** Read that commit. If it solves your problem, set the unit's
   `status` to `retired`, and you are done. A run retires a unit by itself only when upstream holds
   that exact patch.
3. **Otherwise, port it** on the new code, in a scratch worktree:

   ```bash
   cd ~/.hermes/hermes-agent && git fetch origin
   git worktree add --detach /tmp/port-110 origin/main     # or the new release tag
   cd /tmp/port-110
   git apply -3 ~/.hermes/patch-queue/patches/110-gateway-timeout.patch   # conflicts show as markers
   # resolve them, run the unit's tests
   git diff --binary HEAD > ~/.hermes/patch-queue/patches/110-gateway-timeout.v2.patch
   cd ~/.hermes/hermes-agent && git worktree remove --force /tmp/port-110
   ```

4. **Give the new version to the queue.**
   - Before the release (the preflight warned you): add it to the unit's `alternatives`. Runs keep
     the current patch while it fits. On the release that needs the new one, the run takes the
     first version that applies and passes the tests, makes it the unit's `file`, and keeps the
     former one in `alternatives`.
   - After the release (a run set the unit aside): put the new patch in `file`. The next run
     applies it.
5. **Check it before the run does.** `PATCH_QUEUE_REHEARSE_BASE=upstream patch-queue-rehearse`
   replays the run, tests included, on the upstream `main` the preflight last read.

## Scheduling

Run the update from the system scheduler, at night: it updates Hermes and restarts its gateway,
so it should not depend on them. Check its outcome once a day, later; run the preflight every few
hours (it downloads at most once every 6 hours).

- **macOS (launchd):** [`examples/launchd/`](examples/launchd/). Replace `/Users/YOU` and the
  clone's path, then:

  ```bash
  cp examples/launchd/local.hermes-patch-queue.update.plist ~/Library/LaunchAgents/
  launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.hermes-patch-queue.update.plist
  ```

- **Linux (systemd user units):** [`examples/systemd/`](examples/systemd/). Copy both files to
  `~/.config/systemd/user/`, then:

  ```bash
  systemctl --user daemon-reload
  systemctl --user enable --now hermes-patch-queue-update.timer
  loginctl enable-linger "$USER"    # so that the timer also runs while you are logged out
  ```

- **cron:** [`examples/crontab.txt`](examples/crontab.txt) has all three commands; cron mails any
  output to `MAILTO`.

### Hearing about problems

The check prints nothing when all is well, so its output is worth sending where you read. Hermes
can do it: its cron runs a script with no agent, delivers what the script prints, and stays silent
when the script prints nothing. Copy the two wrappers of
[`examples/hermes-cron/`](examples/hermes-cron/) to `~/.hermes/scripts/`, fix the path at their
top, then:

```bash
hermes cron create "0 9 * * *" --name patch-queue-check --script patch-queue-check.sh --no-agent --deliver telegram
hermes cron create "15 */6 * * *" --name patch-queue-preflight --script patch-queue-preflight.sh --no-agent --deliver telegram
```

`--deliver` takes any target your Hermes knows (telegram, discord, signal, …). The preflight
wrapper passes the verdict on only when a unit is about to break or upstream could not be read.

## Environment

All optional. The runner reads all of them; the other commands read the ones they need.

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_HOME` | `~/.hermes` | Hermes home |
| `PATCH_QUEUE_LIVE` | `$HERMES_HOME/hermes-agent` | the live checkout |
| `PATCH_QUEUE_DIR` | `$HERMES_HOME/patch-queue` | `queue.json` and `patches/` |
| `PATCH_QUEUE_REPORTS` | `$HERMES_HOME/logs/patch-queue` | run reports |
| `PATCH_QUEUE_RECEIPTS` | `$HERMES_HOME/logs/update_receipts` | Hermes' native update receipts |
| `PATCH_QUEUE_UPDATE_CMD` | `["hermes", "update", "--yes", "--keep-stash"]` | update command, as a JSON list |
| `PATCH_QUEUE_RESTART_CMD` | `["hermes", "gateway", "restart"]` | gateway restart, as a JSON list |
| `PATCH_QUEUE_TEST_PYTHON` | unset: `scripts/run_tests.sh` | run the units' tests with plain pytest under this interpreter |

`hermes` is the checkout's own launcher (`.hermes/bin/hermes`) when it exists, else the one on
`PATH`. The rehearsal also reads `PATCH_QUEUE_RUNNER`, `PATCH_QUEUE_CLONE`,
`PATCH_QUEUE_REHEARSE_BASE`, `PATCH_QUEUE_PREFLIGHT_CACHE` and `PATCH_QUEUE_REHEARSE_PATH`,
described at the top of [`bin/patch-queue-rehearse`](bin/patch-queue-rehearse). There,
`PATCH_QUEUE_TEST_PYTHON` names the interpreter handed to Hermes' test runner in the copy
(default: the newest of Hermes' test environments): the units' tests still go through
`scripts/run_tests.sh`, as in a real run. Give
`PATCH_QUEUE_REHEARSE_PATH` your scheduler's `PATH` if it differs from the examples': a unit's
tests may need tools found there.

## Limits

- A patch that applies is not a fix that works: the unit's tests decide. A unit without tests is
  trusted as soon as it applies.
- The preflight knows whether units apply, not whether their tests pass. To know that before the
  release, rehearse on the upstream base.
- Units live in the working tree, never in commits. Local commits on `main` are reported, not handled.
- When Hermes' control socket cannot tell which gateway process runs, the run restarts the
  gateway whenever a `gateway` unit is involved.
- Stable releases are recognised with Hermes' own pattern (`vX.Y.Z`, see
  `hermes_cli/update_channel.py`). If upstream changes it, update `STABLE_TAG_RE` in
  `patch-queue-update` and `patch-queue-check`.
- No Windows support: the scripts rely on `fcntl` and POSIX paths.

## Contributing

Issues and pull requests are welcome. What helps most is the report of a run that went wrong: its
`latest.json` and your Hermes version, after removing anything private from it.

```bash
python3 -m pip install pytest
python3 -m pytest -q tests
```

The runner has to keep working under the interpreter schedulers use, `/usr/bin/python3` (3.9 on
macOS). `PATCH_QUEUE_RUNNER_PYTHON=/usr/bin/python3 python3 -m pytest -q tests/test_end_to_end.py`
runs it there while pytest runs elsewhere. The scripts use the standard library only; please keep
it that way.

## License

[MIT](LICENSE)

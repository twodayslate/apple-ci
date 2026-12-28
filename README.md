# Apple CI

Shared GitHub Actions and a reusable workflow for Apple projects. Python 3.9+ and Bash are sufficient for local fixtures. Live builds require the appropriate Apple tools.

Pin every reference in a caller to the same full release commit, with a version comment. Group the GitHub Actions dependency updates for `twodayslate/apple-ci*` in Dependabot. Review the diff and validate one consumer before rolling out to the rest. Reverting the pins rolls back the tools.

## Entry points

| Path | Contract |
| --- | --- |
| `.github/workflows/validate.yml` | Call from a job with read-only contents permission. Lints the caller, checks consistent SHA pins and optionally parses export options with `check-export: true`. |
| `actions/setup-xcode` | Set `version` to a quoted version. Optional `developer-dir`, `platforms` (iOS and watchOS) and `metal`. Only affects this job. |
| `actions/setup` | After checkout, install the tools selected by `.github/apple-ci.json`. No credentials or network required. |
| `actions/build-number` | Returns `build_number` as UTC year and GitHub run number. Set `check-store: true` with authenticated `asc` and `APPSTORE_APP_ID` to reject stale or duplicate builds. The local CLI also supports `--amore` for integer-only releases. |
| `actions/testflight-notes` | Returns `notes` and writes complete and bounded text files under `results/testflight-release-notes`. Requires full checkout history and read access to actions and contents. |
| `actions/publish-testflight` | Submit an IPA on a default-branch push. Manual uploads require explicit `allow-dispatch`. Pass only the named App Store Connect inputs to this step. |

Keep triggers, machines, environment protection, app schemas, provisioning profiles, schemes and credentials in the calling repositories. Use a dedicated publishing job gated on a default-branch push or an intentionally enabled manual dispatch. PRs must never receive signing or upload credentials.

### Release history

Keep the caller workflow file, the job name `Publish to TestFlight` and the step name `Upload app to TestFlight` stable. The notes action compares the current revision to the most recently completed successful upload step, including retries. Later failures do not erase a successful upload. The release branch defaults to the repository's default branch. Enable `queued-uploads` to resolve historical dispatches from pinned queue titles and `require-changes` to reject repeat uploads. Git abbreviates commit IDs and the 4,000-character limit applies only to the tester text.

### Mac runners

An example local configuration for a simulator job follows.

```json
{
  "queue": true,
  "simulators": "standalone",
  "signing": "command",
  "archive": true
}
```

Use `.github/scripts/ci-heavy.sh --prepare-tools` to prepare Satellites 0.3.0 for controller tests. Run a heavy workload with `exec .github/scripts/ci-heavy.sh command args...` or add `--simulator-unit` for independent unit workloads. There is one slot per class per Mac account. The lock paths and descriptor 19 must stay compatible across versions. Signing acquires the signing lock inside the heavy slot. Native tests can run outside the simulator queues.

- `xcode` optionally verifies the toolchain inside the queue wrapper. `signing` supports `command`, `developer-id` and a caller-provided Python `testflight.build` callback via `python`.
- `simulators` selects `standalone` in .github/scripts, `heavy` for strict heavy-slot verification, or `guarded` for pools that require a workload lock and an absolute teardown guard. Set `guard_prefix` for the caller's guard environment variables.
- `recovery` needs a local Scripts/CI/recovery.json with a device_pattern capturing run and attempt, job, workflow and a runners array of id, name and label. Verify evidence on the hosted runner. Review a dry run on the original machine before applying its exact digest. Recovery holds both slots.
- `cloudkit` uses the caller's cloudkit_schema module, including USE_LIVE_BASELINE and optional DEPLOYMENT_ARTIFACT. `build_number` installs the local Python formatter. Add installed files to the caller's .gitignore.

For local work, check out the exact pinned apple-ci revision next to the caller and run `python3 -B ../apple-ci/install.py` from the caller root. The installer refuses symlinks and unrelated files. Run `python3 -B -m unittest discover -s tests -v` in this repository. Consumer integration fixtures exercise the generated tools with isolated homes and fake signing and simulator commands.

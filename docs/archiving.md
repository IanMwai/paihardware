# Archive and retrieve runs

Acquisition saves locally first. A normal run automatically submits a Globus transfer after clean completion when archiving is configured. Test runs stay local. A submitted transfer is not yet a verified archive.

## Configure Globus once per recording account

Install Globus Connect Personal on the Windows lab PC, sign in, and create its collection. Allow access to the output folder in its settings. Copy that collection's UUID from its collection details into `PAI_GLOBUS_LOCAL_ENDPOINT_ID` in `.env`.

Install the archive extra and sign in to the CLI from the same Windows account used for recording:

```powershell
python -m pip install -e '.[archive]'
globus login
globus session update globus.rc.fas.harvard.edu
```

The login lasts. The FASRC session expires every few weeks, and renewing it (`globus session update globus.rc.fas.harvard.edu`) is almost always the fix when pushes start failing. Push errors name the command for the case Globus reports: session renewal, consent, or a real login.

To archive without remembering, register a scheduled task that runs `pai archive push-ready` every 30 minutes as you (once per Windows account, in your own PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\register-push-task.ps1
```

`push-ready` pushes every run that is ready, refreshes pending transfers, stops after the first authentication failure, and records the result. While it is failing, `pai runs list` and `pai status` start with the reason and the fix. Its output goes to `output\.push-ready.log`.

The local collection identifies the recording PC. The remote collection identifies the FASRC storage system. They are different IDs. The configured destination path must belong to the remote collection and be writable by your FASRC identity.

The repository retains the lab's existing Holyoke collection and `/n/holylabs/lexie_lab/Lab/gpu_power_logs` default. Confirm the current destination with the lab before using it. FASRC storage migrations may change both the path and collection; a different location needs matching `PAI_ARCHIVE_ROOT` and `PAI_GLOBUS_REMOTE_ENDPOINT_ID` settings. Follow the official [FASRC Globus guide](https://docs.rc.fas.harvard.edu/kb/globus-file-transfer/) and [storage migration information](https://docs.rc.fas.harvard.edu/kb/storage-modernization-initiative-faqs/).

## Check or retry a transfer

```powershell
pai archive status RUN_ID
pai archive push RUN_ID
```

`transfer pending` means Globus has a task to finish. It may be transferring, queued, or waiting for access. Status refreshes the task and can show a waiting reason. `archived_verified` means the archive checks passed. `ready_to_archive` means the data is still waiting for submission. A failed push does not erase the local recording.

If Globus requests consent or authentication, run the command the error prints (usually `globus session update globus.rc.fas.harvard.edu`) as the recording account, then retry. FASRC access can require a separate institutional authentication step beyond the initial Globus login. Keep Connect Personal running and the local output path accessible.

For a destination mounted directly on the recording machine, `pai archive copy RUN_ID --archive-root PATH` copies and verifies files. `pai archive verify RUN_ID --archived-run-dir PATH` verifies a locally accessible archive copy. `mark-archived` records a manual assertion; it does not independently verify a transfer, so it should not be used to dismiss an unresolved transfer failure.

## Keep or remove local data

The default retention period is 14 days from the run end, with verified archiving required. Preview eligibility first:

```powershell
pai archive cleanup RUN_ID
```

Only add `--delete` when you intend to remove the eligible local copy.

Errored runs are triaged by `pai archive push-ready`. A run with at least 5 minutes of data (and 5% of its planned length) becomes `run_kind: partial`, with `valid_until` and the error in its manifest, and is archived like any other run; `pai runs list` shows it as `partial`. A run with less is left local, and `pai runs clean` lists it, together with test runs older than 14 days, deleting them only with `--yes`:

```powershell
pai runs clean
pai runs clean --tests --older-than 30 --yes
```

`pai runs promote RUN_ID` makes a test run eligible for the archive workflow; `pai runs demote RUN_ID` makes a run local-only. Promotion is not a transfer. `pai runs delete RUN_ID` deletes a test run and is intended for disposable checks.

Retrieve archived data through Globus using an account with access to the lab folder. Keep the manifest, diagnostics, and telemetry with the chunks. Extract gzip files when needed for analysis; plain CSV needs no extraction.

[Back to the workflow](../README.md)

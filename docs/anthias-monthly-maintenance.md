# Anthias maintenance on GitHub Actions

The **Monthly Anthias maintenance** workflow checks the calendar every Friday at 06:00 America/New_York. Only the first Friday starts maintenance. It runs on GitHub's Ubuntu runners. GitHub can delay a scheduled run. A late start outside the 06:00 hour stops, and a rerun cannot launch a second scheduled rollout.

Use **Actions → Monthly Anthias maintenance → Run workflow** on master to test connectivity and inventory without changing releases. Edits to the monthly workflow and its support files run that same check. The separate **Deploy Fork to Balena** workflow is a production deployment, not a test. Avoid manual deployments while a maintenance run is pending.

The most recent stable Screenly/Anthias monthly milestone newer than the fork is eligible. Patches and prereleases are excluded. The workflow retains local deployment files, the icon and recovery hook. It stops on merge conflicts, changes to deployment templates, a different device roster, existing device pins, access failures or failed backup checks. It does not upgrade balenaOS or Supervisor.

The existing BALENA_TOKEN secret must be able to read and manage both fleets and register temporary SSH keys. A short-lived in-memory key is registered for verification and backup, then removed. GitHub's job token needs repository contents write permission to publish the merge. No Windows scheduler, personal GitHub token or always-on workstation is required.

## Recovery

Before either display changes, verified copies are made on each device under the data volume in a versioned .monthly-YYYY.MM.0 directory. The run uploads encrypted tar archives as an Actions artifact with a requested retention of 45 days. Screen 0 is the Break Room and screen 1 is the Lobby. The public key is in .balena/monthly/recovery.pem. Store the matching private key securely outside GitHub. Do not publish it or plaintext archives.

On a trusted machine with Python and cryptography installed, download and unzip the artifact, then run:

```
python .balena/monthly/seal.py restore screen-0.tar.encrypted /secure/path/monthly-recovery.key
```

The result is a local tar archive containing the configuration, SQLite database and media. This command never writes to a player. Check the archive before any recovery. Review free space on the players periodically. Local snapshots are not automatically deleted.

## If a rollout stops

Inspect the failed Actions step, fleet targets, running versions, device pins and backups. Resolve the cause before continuing. Never unpin a held display into an unverified release. A failed run after the merge can leave master ahead of one or both displays. Finish or recover that rollout before the next milestone. Use the release notes and workflow summary for the Monday update. Keep repository activity and the Actions schedule enabled.

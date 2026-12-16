# Debian 12 Incus deployment checklist — re.collect

Use the checklist shipped with your source tree. The paths below apply to the
`re-collect` layout. Moving from v0.1.0 requires a clean reinstall.
Review [upgrade limits and data preservation](docs/USER_GUIDE.md#upgrades-and-uninstallation)
before removing anything. The example uses an existing `www-data` account.
Choose an account with exclusive write access to private state and processing
directories. Substitute your own account, group and paths throughout.

**All boxes require target verification.** The offline test suite does not certify
Incus mappings, storage durability, real hooks, systemd dispatch or alert delivery.
Keep production timers disabled until the final activation step. Use a disposable
clone for crash, missing-storage, service-failure and cgroup tests.

1. [ ] **Preserve a rollback point.** Pause uploads and writers. Save the previous
   package, units, configuration and drop-ins. Take a consistent snapshot of incoming
   (including .processing), archive, rejected and complete SQLite state with sidecars
   and lock. Include logs, permissions and ACLs. Verify independent backups,
   hashes and a restore on isolated storage. Stop if claims, staging files,
   SQLite recovery or pending gallery work remain unresolved.
2. [ ] **Verify volumes.** Check findmnt -T for /mnt/incoming, /mnt/memories and
   /mnt/rejected inside the unprivileged container. Verify backing sources, free
   space and inodes. Reject missing volumes, aliases or nested mounts. Configure
   distinct [storage tokens](docs/USER_GUIDE.md#configuration) before first
   indexing where available. Confirm each enabled root has its expected
   `.re_collect.identity` file before allowing writes.
3. [ ] **Install from the reviewed source distribution.** Check the release digest,
   /usr/bin/python3 (3.11+), timezone data, ExifTool and the intended service PATH.
   Verify SQLite 3.33+ and the service account. From the extracted source tree run
   `sudo ./install.sh --system --service-user www-data --service-group www-data --systemd`.
   Add `--on-failure /absolute/path/to/alert` only with a tested independent receiver.
   Confirm `/usr/local/bin/re.collect --version` matches the reviewed source version.
4. [ ] **Check access.** Compare host and container UID/GID mappings, id, stat and
   getfacl. Verify parent traversal and write access, default ACL and setgid inheritance,
   private writable /var/lib/re-collect and /var/log/re-collect. Do not recursively
   change ownership or ACLs. Verify typical media modes 0660 and 2770 with UMask=0007.
5. [ ] **Run the probe as the service account.** Prepare four absolute scratch parents
   with representative storage and ACLs outside live trees. Substitute those paths below.
   Review the printed UID, GID, capabilities, ACLs and modes as well as PASS.

~~~sh
sudo -u www-data -- /usr/bin/python3 -I -B /usr/local/libexec/re-collect/compatibility_probe.py \
  /scratch/incoming /scratch/archive /scratch/rejected /scratch/state
~~~

6. [ ] **Exercise a separate synthetic installation.** Use a scratch config, independent
   database, logs and three test roots, with hooks disabled. Copy synthetic photos,
   video, a duplicate, an undated file and an empty file. Run scan, dry-run, run twice,
   check and info. Compare SHA-256 with retained copies and inspect resulting modes.
   Never point a second database at the live archive.
7. [ ] **Review the live configuration.** Prepare /etc/re-collect/config.toml from
   the example only for a new installation. Verify root ownership and group readability
   (e.g. 0640), timezone, categories, readiness, upload exclusions and identity tokens.
   Confirm /var/lib/re-collect/index.sqlite3 and /var/log/re-collect/errors.log.
   Remove unused example hooks. Use the same config and account for all commands.
   Validate [mount dependencies](docs/USER_GUIDE.md#mount-dependencies-and-activation)
   on both jobs. Never initialize a second database for an active archive.
8. [ ] **Initialize and preview.** After verifying production bindings, run the commands
   below. Investigate every unexpected plan, missing file or nonzero exit before importing.

~~~sh
sudo -u www-data -- /usr/local/bin/re.collect --config /etc/re-collect/config.toml reindex
sudo -u www-data -- /usr/local/bin/re.collect --config /etc/re-collect/config.toml check
sudo -u www-data -- /usr/local/bin/re.collect --config /etc/re-collect/config.toml run --dry-run --json
~~~

9. [ ] **Integrate hooks.** Test each real gallery script as www-data with test output.
   Confirm foreground operation, idempotency, timeout, retry and hooks status. Install
   the JSON consumer and test delivery with synthetic data. Keep secrets outside argv.
   Confirm the separate service alert works without SQLite or JSON. Check duplicate
   alert handling. Configure gallery IDs before the first live publication.
10. [ ] **Test the actual systemd manager on the clone.** Reload the manager. Verify
    rendered units and calendars. Start both jobs. Test lock contention, a busy weekly
    retry, TERM, abnormal importer exit with a live hook, empty cgroup and reacquisition
    of the original lock. Check OnFailure on a forced failure, silence on busy/idle
    and safe refusal of wrong mounts. Exercise persistent timers across a restart.
11. [ ] **Activate only after approval.** On the target, run `sudo systemctl daemon-reload`,
    then `sudo systemctl enable --now re-collect.timer re-collect-reindex.timer`.
    A missed event can run immediately. Resume uploads in a controlled batch.
12. [ ] **Monitor.** Check `systemctl list-timers 're-collect*'` and
    `journalctl -u re-collect.service -u re-collect-reindex.service`. Review
    `errors.log`, `info`, `check`, `hooks status`, duplicate counts, storage
    capacity and the first weekly index.
    Repeated exit 3 can mean a surviving hook or a saturated import schedule.
13. [ ] **Roll back if necessary.** Disable both timers, pause uploads, wait for writers
    and descendants to finish and snapshot the failed state. Retain all claims, links
    and SQLite files. Restore the previous compatible package and config, reload units,
    verify bindings, then repeat check and dry-run. For incompatible state, reconcile
    a matching snapshot of all roots and state offline, preserving newer uploads and
    publications separately. Never restore only SQLite, delete import.lock or overwrite
    new media. On a first deployment without a prior version leave jobs disabled.

See [offline recovery](docs/USER_GUIDE.md#offline-recovery-procedure) and
[service behavior](docs/USER_GUIDE.md#systemd-operation) for details.

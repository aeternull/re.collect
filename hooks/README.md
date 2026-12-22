# Optional hook examples

These are independently installed examples, not part of the importer package.
They are included in the source distribution, not the wheel, and are not
installed or activated by re.collect. Review and test them in your environment
before adding them to the importer configuration. The core has no dependency
on any gallery or notification service.

The [hook contract](../docs/USER_GUIDE.md#hooks) describes scheduling, retries and
failure behavior. Use trusted foreground commands that do not write to managed
media, call the importer recursively, or modify its state.

## Gallery updates (`post_import`)

Gallery commands run after new archive publications and have persistent retries.
They must be idempotent and return a nonzero exit status on failure.

### Thumbsup

Install [Thumbsup](https://thumbsup.github.io/docs/) on the executing host.
Prepare a trusted JSON configuration with the archive as input and a separate
gallery output directory. Use a read-only archive mount where possible.
For example:

```json
{
    "input": "/srv/media/archive",
    "output": "/srv/www/gallery"
}
```

Copy `post_import/thumbsup.sh` to a trusted executable location, then add a hook:

```toml
[[hooks.post_import]]
id = "thumbsup"
command = ["/usr/local/bin/update-thumbsup", "/etc/thumbsup/gallery.json"]
```

The example calls Thumbsup in the foreground using its documented
`--config` option and propagates its exit status. Test with disposable input
and output directories before using your real archive.

### Piwigo

Piwigo synchronization depends on the installation and version.
The example `post_import/piwigo.sh` triggers an **existing site-provided
synchronizer**, not a Piwigo API implementation. Install a reliable,
idempotent synchronizer on the gallery host and verify its exit status.
Restrict a dedicated SSH key to that command on the gallery host.
Do not place administrator credentials in the hook or command arguments.

Provide a trusted SSH config on the importer host for the service user,
with an alias such as `gallery`, a dedicated key, and a preverified known-hosts
file. Copy the script to a trusted executable location:

```toml
[[hooks.post_import]]
id = "piwigo"
command = ["/usr/local/bin/update-piwigo", "/etc/re-collect/gallery.ssh", "gallery"]
```

The script requests the remote command `piwigo-sync` without a terminal, with
noninteractive authentication and strict host-key checking. The remote
restricted account must dispatch this request to the actual synchronizer.
For a local gallery, use the local synchronizer directly in `command`.

## Notifications (`post_run`)

Notifications receive a JSON batch on stdin and are best effort. They do not
alter the import result or use the gallery retry queue.

### Preview

`post_run/preview.py` prints a batch summary and never sends messages.

### ntfy

`post_run/ntfy.py` requires Python 3.11+, curl and trusted TLS CA certificates.
It publishes one count-only message per configured uploader per live run.
An uploader is identified by the first component of a relative incoming path.
It reports imported, undated, duplicate, rejected and error counts. Empty,
ignored-only, deferred-only and manual gallery-retry reports are silent.
Global and unassigned errors are not sent to personal topics; use the
[separate service failure hook](../docs/USER_GUIDE.md#independent-service-failure-alerts)
for service-level faults.

Copy `ntfy.example.toml` outside the checkout and configure the HTTPS endpoint,
a unique topic per uploader, and an absolute authentication-header path.
Create a dedicated ntfy account with write-only ACLs for those exact topics,
and an access token for it. Recipient accounts should have read access only
to their intended topics. See [ntfy access control](https://docs.ntfy.sh/config/#access-control).

Create the authentication file outside the repository, with the following
single line (replace the placeholder with your actual token):

```text
Authorization: Bearer tk_REPLACE_ME
```

Give the importer service account read access only (for example root-owned,
mode 0640 and a dedicated group). Do not expose the token in arguments, logs,
or Git. For each topic the curl call is bounded to ten seconds; set the
hook timeout to accommodate the number of configured uploaders.

Test without sending or reading authentication:

```sh
printf '%s\n' '{"command":"run","files":[{"path":"alice/photos/example.jpg","outcome":"imported"}]}' |
    python3 hooks/post_run/ntfy.py --config hooks/post_run/ntfy.example.toml --dry-run
```

After installation and verification, add:

```toml
[[hooks.post_run]]
id = "ntfy"
command = ["/usr/local/bin/re-collect-notify", "--config", "/etc/re-collect/ntfy.toml"]
timeout = 60
```

A failed delivery does not block delivery to another configured uploader.
No filenames, raw error strings or other uploaders' counts are forwarded.

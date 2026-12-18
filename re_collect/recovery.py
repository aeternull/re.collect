"""Internal storage API. The caller supplies stable findings, never arbitrary paths."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable, Iterator
from uuid import uuid4

from . import archive, database, metadata, naming, storage
from .config import Config, RESERVED, DEFAULT_DIRECTORY, DEFAULT_STEM, validate_templates
from .database import StateError
from .filesystem import directory, same_mount
from .locking import sync_directory
from .scanner import Finding, Fingerprint
from .storage import identity, lookup, require, signature


@dataclass
class Intent:
    id: str
    source: str
    original: list[int]
    digest: str
    binding: str
    batch: str
    kind: str
    base: str
    mtime_ns: int
    hooks: dict[str, str]
    controls: dict[str, list[int]]
    state: str = "PREPARED"
    claim_dir: list[int] | None = None
    claimed: list[int] | None = None
    target: str = ""
    target_dir: list[int] | None = None
    staged: list[int] | None = None
    published: list[int] | None = None
    duplicate_links: int | None = None
    original_dir: list[int] | None = None
    ancestor: str = ""
    ancestor_id: list[int] | None = None
    generations: dict[str, int] = field(default_factory=dict)
    uncertain: str = ""
    readiness: str = "stable"
    analysis_digest: str = ""
    resetting: bool = False
    dated_directory: str = DEFAULT_DIRECTORY
    dated_stem: str = DEFAULT_STEM
    cancelling: bool = False
    analysis: dict = field(default_factory=dict)

    @staticmethod
    def normalized_payload(data):
        values = json.loads(data)
        require(isinstance(values, dict), "Invalid recovery payload")
        require(("dated_directory" in values) == ("dated_stem" in values),
                "Incomplete recovery naming policy")
        values.setdefault("dated_directory", DEFAULT_DIRECTORY)
        values.setdefault("dated_stem", DEFAULT_STEM)
        values.setdefault("duplicate_links", None)
        return values

    @classmethod
    def from_payload(cls, data):
        return cls(**cls.normalized_payload(data))

    @property
    def category(self) -> str:
        return Path(self.source).parts[1]

    @property
    def processing(self) -> Path:
        return Path(".processing") / self.id

    @property
    def temporary(self) -> str:
        return f".re_collect-{self.id}.tmp"

    def validate(self, cfg: Config) -> None:
        require(bool(re.fullmatch("[0-9a-f]{32}", self.id)), "Invalid operation ID")
        validate_templates(self.dated_directory, self.dated_stem)
        source = Path(self.source)
        require(not source.is_absolute() and len(source.parts) >= 3
                and not set(source.parts).intersection(RESERVED | {'..'})
                and self.category in cfg.categories, "Unsafe original path")
        require(self.kind in ("archive", "duplicate", "rejected"), "Invalid operation type")
        for value in (self.base, self.target):
            if not value:
                continue
            path = Path(value)
            require(path.parts and not path.is_absolute() and '..' not in path.parts
                    and path.name != self.temporary, "Unsafe recovery destination")
            if self.kind == "rejected":
                require(path.parent == source.parent, "Invalid rejected path")
            else:
                require(archive.owner(cfg, path) == self.category, "Invalid archive category")
        require(len(self.original) == 8 and re.fullmatch("[0-9a-f]{64}", self.digest)
                and self.original_dir is not None and self.analysis and self.base,
                "Incomplete source evidence. Inspect legacy operations offline")
        require(self.state in ("PREPARED", "CLAIMED", "PLANNED", "STAGED", "PUBLISHED",
                               "RECORDED", "SOURCE_REMOVED", "COMPLETE"), "Invalid intent state")
        if self.state != "PREPARED":
            require(self.claimed and self.claim_dir and self.claimed[:5] == self.original[:5],
                    "Missing claim identity")
        if self.state not in ("PREPARED", "CLAIMED"):
            require(self.target and self.analysis_digest == self.digest, "Incomplete destination plan")
            if self.kind != "duplicate":
                require(Path(self.target).parent == Path(self.base).parent, "Invalid destination parent")
        if self.state in ("PUBLISHED", "RECORDED", "SOURCE_REMOVED", "COMPLETE"):
            require(self.published and self.target_dir, "Missing publication evidence")
        if self.ancestor:
            ancestor = Path(self.ancestor)
            require(self.target and not ancestor.is_absolute() and ".." not in ancestor.parts
                    and Path(self.target).parent.is_relative_to(ancestor) and self.ancestor_id,
                    "Invalid destination ancestor")
        if self.duplicate_links is not None:
            require(self.kind == "duplicate" and type(self.duplicate_links) is int
                    and self.duplicate_links > 0, "Invalid duplicate link evidence")
        require(not self.cancelling or self.state == "PREPARED", "Invalid cancellation")
        require(not self.resetting or self.state in ("PLANNED", "STAGED"), "Invalid reset")
        require(self.readiness in ("atomic", "stable"), "Invalid readiness evidence")
        require(self.staged is None or len(self.staged) in (5, 8), "Invalid staging evidence")
        for info in (self.claim_dir, self.target_dir, self.original_dir, self.ancestor_id):
            require(info is None or len(info) == 5, "Invalid identity evidence")
        for info in (self.claimed, self.published):
            require(info is None or len(info) == 8, "Invalid verification evidence")


def control_identities(cfg: Config) -> dict[str, list[int]]:
    controls = {}
    for key in ("database", "lock"):
        path = getattr(cfg, key)
        with directory(path.parent) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(info.st_nlink == 1, "Unsafe state link count")
            controls[key] = identity(info)
    for key in ("incoming", "archive", "rejected"):
        with directory(getattr(cfg, key)) as parent:
            controls[key] = identity(os.fstat(parent))
    return controls


def hook_snapshot(cfg: Config) -> dict[str, str]:
    return {hook.id: hashlib.sha256(json.dumps(hook.command).encode()).hexdigest()
            for hook in cfg.hooks}


def _record(db: database.Connection, intent: Intent) -> None:
    if intent.kind != "archive":
        return
    fp = intent.published
    entry = archive.Entry(intent.category, Path(intent.target),
                          Fingerprint(fp[0], fp[1], *fp[5:]), bytes.fromhex(intent.digest))
    db.execute("""INSERT INTO archive_files VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(category,path) DO UPDATE SET digest=excluded.digest,
        device=excluded.device, inode=excluded.inode, size=excluded.size,
        mtime_ns=excluded.mtime_ns, ctime_ns=excluded.ctime_ns""", entry.record())
    for name, fingerprint in intent.hooks.items():
        updated = db.execute("""INSERT INTO hook_state(id,fingerprint,pending) VALUES (?,?,1)
            ON CONFLICT(id) DO UPDATE SET pending=pending+1
            WHERE fingerprint=excluded.fingerprint""", (name, fingerprint))
        require(updated.rowcount == 1, f"Hook command changed: {name}")
        intent.generations[name] = db.execute(
            "SELECT pending FROM hook_state WHERE id=?", (name,)).fetchone()[0]


class Transfer:
    """One operation under the writer lock. After any exception reload durable evidence."""

    def __init__(self, cfg: Config, db: database.Connection, intent: Intent,
                 checkpoint: Callable[[str], None]):
        self.cfg = cfg
        self.db = db
        self.op = intent
        self.checkpoint = checkpoint
        self.private = cfg.incoming / intent.processing
        self.source = cfg.incoming / intent.source
        self.cursors = {}
        self.files = ExitStack()
        self.input: storage.VerifiedFile | None = None
        self.output: storage.VerifiedFile | None = None
        self.replay = False

    def verify(self, parent: int, name: str, expected: list[int], digest: str, *,
               source: bool = False, sync: bool = False, single: bool = False,
               fresh: bool = False) -> os.stat_result:
        pinned = self.input if source else self.output
        if pinned is None:
            require(self.replay, "Missing live verification evidence")
            pinned = storage.open_verified(self.files, parent, name)
            if source:
                self.input = pinned
            else:
                self.output = pinned
            fresh = False  # Just hashed in this process.
        if not source and self.op.duplicate_links is not None:
            require(pinned.info.st_nlink == self.op.duplicate_links, "Duplicate link count changed")
        return pinned.verify(parent, name, expected, digest, sync=sync, single=single, fresh=fresh)

    @property
    def root(self) -> Path:
        return self.cfg.rejected if self.op.kind == "rejected" else self.cfg.archive

    @property
    def target(self) -> Path:
        return self.root / self.op.target

    def guard(self) -> None:
        self.op.validate(self.cfg)
        require(database.binding(self.cfg) == self.op.binding ==
                self.db.execute("SELECT binding FROM settings").fetchone()[0],
                "Operation storage binding changed")
        self.db.check_paths(self.cfg)
        require(not self.op.uncertain, f"Uncertain durability: {self.op.uncertain}")
        if self.op.kind == "archive" and self.op.state in ("PLANNED", "STAGED", "PUBLISHED"):
            current = hook_snapshot(self.cfg)
            for name, fingerprint in self.op.hooks.items():
                prior = self.db.execute("SELECT fingerprint FROM hook_state WHERE id=?", (name,)).fetchone()
                require(current.get(name, fingerprint) == fingerprint and
                        (prior is None or prior[0] == fingerprint), f"Hook command changed: {name}")
        require(self.op.controls == control_identities(self.cfg), "Storage identity or permissions changed")

    def save(self, state: str, *, insert: bool = False, event: str | None = None) -> None:
        op = self.op
        old = op.state
        op.state = state
        event = event or state
        self.db.check_paths(self.cfg)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if state == "RECORDED" and old != state:
                _record(self.db, op)
            payload = json.dumps(asdict(op), sort_keys=True).encode()
            if insert:
                cursor = self.db.execute("INSERT INTO recovery_intents VALUES (?,?,?)",
                                         (op.id, state, payload))
            else:
                cursor = self.db.execute(
                    "UPDATE recovery_intents SET state=?,payload=? WHERE id=? AND state=?",
                    (state, payload, op.id, old))
            require(cursor.rowcount == 1, "Intent state mismatch")
            self.checkpoint("before_" + event)
        self.checkpoint(event)

    @contextmanager
    def claim_directory(self) -> Iterator[int]:
        with directory(self.private.parent) as container, directory(self.private) as fd:
            storage.check_private(container)
            same_mount(container, fd)
            storage.check_private(fd)
            require(identity(os.fstat(fd)) == self.op.claim_dir, "Claim directory changed")
            yield fd

    @contextmanager
    def target_directory(self) -> Iterator[int]:
        with directory(self.root) as root, directory(self.target.parent) as fd:
            same_mount(root, fd)
            require(identity(os.fstat(fd)) == self.op.target_dir, "Destination directory changed")
            yield fd

    def cancel_unclaimed(self) -> bool:
        """Only PREPARED without any claim can retire a stale analysis."""
        op = self.op
        if not op.cancelling:
            if op.claim_dir is not None:
                with self.claim_directory() as fd:
                    if lookup(fd, "source") is not None:
                        return False
            else:
                try:
                    with directory(self.private.parent) as container:
                        require(lookup(container, op.id) is None, "Unproven operation directory")
                except FileNotFoundError:
                    pass
            with directory(self.source.parent) as fd:
                require(identity(os.fstat(fd)) == op.original_dir, "Source directory changed")
                entry = lookup(fd, self.source.name)
                if entry is not None and signature(entry) == op.original:
                    return False
            op.cancelling = True
            self.save("PREPARED", event="cancel_unclaimed")
        if op.claim_dir is not None:
            with directory(self.private.parent) as fd:
                storage.check_private(fd)
                entry = lookup(fd, op.id)
                if entry is not None:
                    require(identity(entry) == op.claim_dir, "Unrelated operation directory")
                    os.rmdir(op.id, dir_fd=fd)
                sync_directory(fd)
        self.db.execute("DELETE FROM recovery_intents WHERE id=? AND state='PREPARED'", (op.id,))
        return True

    def claim(self, replay: bool) -> None:
        op = self.op

        def created(info: list[int]) -> None:
            op.claim_dir = info
            self.save("PREPARED", event="directory_identity")

        fresh = op.claim_dir is None
        if not fresh:
            with self.claim_directory():
                pass
        storage.ensure_parents(self.cfg.incoming, op.processing, self.checkpoint, private=True,
                               created=created if fresh else None)
        if fresh:
            self.save("PREPARED", event="claim_directory")
        with self.claim_directory() as parent:
            existing = lookup(parent, "source")
            if existing is None:
                if replay and op.readiness == "stable":
                    time.sleep(self.cfg.stability_interval)
                with directory(self.source.parent) as original:
                    require(identity(os.fstat(original)) == op.original_dir, "Source directory changed")
                    same_mount(original, parent)
                    info = self.verify(original, self.source.name, op.original, op.digest,
                                       source=True, sync=True, single=True)
                    require(op.readiness == "atomic" or time.time_ns() - info.st_mtime_ns >= self.cfg.min_file_age * 10**9,
                            "Source is too recent")
                    require(info.st_dev == os.fstat(parent).st_dev, "Cross-device claim refused")
                    self.guard()
                    self.checkpoint("before_rename")
                    self.input.check(original, self.source.name)
                    storage.rename_exclusive(original, self.source.name, parent)
                    self.input.transitioned(parent, "source", (1, 1))
                    self.checkpoint("renamed")
                    sync_directory(parent)
                    self.checkpoint("claim_synced")
                    sync_directory(original)
                    self.checkpoint("incoming_synced")
            # Rename can change ctime, but no other source properties or bytes.
            observed = lookup(parent, "source")
            require(observed is not None and identity(observed) == op.original[:5]
                    and observed.st_nlink == 1, "Different object claimed")
            changed = signature(observed)[:-1] != op.original[:-1]
            if existing is not None:
                require(replay, "Unproven claim")
                self.input = storage.open_verified(self.files, parent, "source")
                changed = changed or self.input.digest != op.digest
            if replay and changed:
                op.claimed = signature(observed)
                op.analysis_digest = ""
            else:
                current = self.verify(parent, "source", op.original[:-1], op.digest,
                                      source=True, sync=True, single=True)
                op.claimed = signature(current)
            if existing is not None:
                sync_directory(parent)
                with directory(self.source.parent) as original:
                    require(identity(os.fstat(original)) == op.original_dir, "Source directory changed")
                    sync_directory(original)
        self.save("CLAIMED")

    def verify_claim(self) -> None:
        with self.claim_directory() as fd:
            self.verify(fd, "source", self.op.claimed, self.op.digest, source=True, single=True)

    def refresh_changed(self) -> None:
        op = self.op
        with self.claim_directory() as parent:
            if self.input is None:
                fd = self.files.enter_context(storage.regular(parent, "source"))
            else:
                fd = self.input.fd
            info = os.fstat(fd)
            if signature(info) == op.claimed and op.analysis_digest and not op.resetting:
                if self.input is None:
                    self.input = storage.VerifiedFile.read(fd)
                self.input.check(parent, "source")
                return
            require(identity(info) == op.claimed[:5] and info.st_nlink == 1,
                    "Unrelated or linked claim")
            # A change invalidates even an atomic uploader's handoff.
            require(time.time_ns() - info.st_mtime_ns >= self.cfg.min_file_age * 10**9,
                    "Changed claim too recent")
            time.sleep(self.cfg.stability_interval)
            require(signature(os.fstat(fd)) == signature(info), "Claim still changing")
            self.input = storage.VerifiedFile.read(fd)
            digest = self.input.digest
            if info.st_size:
                row = metadata.extract([fd])[fd]
                analysis = (row if isinstance(row, metadata.Analysis) else metadata.classify(
                    row, self.source.name, self.cfg, datetime.now(self.cfg.timezone)))
            else:
                analysis = metadata.Analysis("rejected", "Empty file")
            require(analysis.status in ("dated", "undated", "rejected"), analysis.reason)
            self.verify(parent, "source", signature(info), digest, source=True, sync=True,
                        single=True, fresh=True)
        item = Finding(Path(op.source), analysis, Fingerprint.from_stat(info))
        year = datetime.fromisoformat(op.batch).year
        root, base = naming.destination(self.cfg, item, year, templates=(op.dated_directory, op.dated_stem))
        if op.target_dir and op.kind != "duplicate":
            with self.target_directory() as folder:
                temp = lookup(folder, op.temporary)
                if temp is not None:
                    require(op.staged is not None and len(op.staged) == 8,
                            "Unknown staging ownership")
                    self.verify(folder, op.temporary, op.staged, op.digest, single=True)
                    if not op.resetting:
                        op.resetting = True
                        self.save(op.state, event="reset_staging")
                    os.unlink(op.temporary, dir_fd=folder)
                    self.checkpoint("reset_unlinked")
                else:
                    require(op.resetting or op.state != "STAGED", "Missing staging evidence")
                sync_directory(folder)
        self.output = None
        op.claimed = signature(info)
        op.kind = "rejected" if root == self.cfg.rejected else "archive"
        op.base = str(base)
        op.ancestor = ""
        op.ancestor_id = None
        op.target = ""
        op.target_dir = op.staged = op.published = None
        op.duplicate_links = None
        op.digest = op.analysis_digest = digest
        op.analysis = analysis_evidence(item)
        op.mtime_ns = resolved_mtime(self.cfg, item, info)
        op.resetting = False
        self.save("CLAIMED", event="reanalyzed")

    def plan(self) -> None:
        op = self.op
        self.verify_claim()
        require(op.analysis_digest == op.digest and op.analysis.get("status") in
                (("rejected",) if op.kind == "rejected" else ("dated", "undated")),
                "Analysis does not match claim")
        if op.kind == "archive":
            candidate = archive.verified_duplicate(self.cfg, self.db, op.category,
                                                   bytes.fromhex(op.digest), self.files)
            if candidate is not None:
                match, self.output = candidate
                require(self.root / match not in self.reserved_targets(),
                        "Duplicate belongs to another unresolved operation")
                op.kind = "duplicate"
                op.target = str(match)
                with directory(self.target.parent) as parent:
                    op.target_dir = identity(os.fstat(parent))
                    info = self.output.check(parent, self.target.name)
                    op.published = signature(info)
                    op.duplicate_links = info.st_nlink
        if op.kind != "duplicate":
            self.choose_target()
            ancestor = self.target.parent
            while True:
                try:
                    with directory(ancestor) as parent:
                        op.ancestor_id = identity(os.fstat(parent))
                    op.ancestor = str(ancestor.relative_to(self.root))
                    break
                except FileNotFoundError:
                    if ancestor == self.root:
                        raise
                    ancestor = ancestor.parent
        self.save("PLANNED")

    def reserved_targets(self) -> set[Path]:
        reserved = set()
        for data, in self.db.execute("SELECT payload FROM recovery_intents WHERE id<>?", (self.op.id,)):
            other = Intent.from_payload(data)
            other.validate(self.cfg)
            if other.target:
                root = self.cfg.rejected if other.kind == "rejected" else self.cfg.archive
                reserved.add(root / other.target)
        return reserved

    def choose_target(self) -> None:
        target = naming.available(self.root, Path(self.op.base), self.reserved_targets(),
                                  cursors=self.cursors)
        relative = target.relative_to(self.root)
        if self.op.kind == "archive":
            naming.check_archive_target(self.cfg, self.op.category, relative)
        self.op.target = str(relative)

    def stage(self) -> None:
        op = self.op
        self.verify_claim()
        if op.target_dir is None:
            require(op.ancestor and op.ancestor_id, "Missing destination ancestor")
            with directory(self.root / op.ancestor) as ancestor:
                require(identity(os.fstat(ancestor)) == op.ancestor_id, "Destination ancestor changed")
            storage.ensure_parents(self.root, Path(op.target).parent, self.checkpoint)
            with directory(self.target.parent) as parent:
                op.target_dir = identity(os.fstat(parent))
            self.save("PLANNED", event="target_directory")

        def remember(info: list[int]) -> None:
            op.staged = info
            self.save("PLANNED", event="temporary_identity" if len(info) == 5 else "named_identity")

        with self.target_directory() as parent, self.claim_directory() as claims:
            if lookup(parent, op.temporary) is None:
                self.input.check(claims, "source")
                self.output = storage.stage_copy(self.files, self.input, parent, op.temporary,
                                                 op.mtime_ns, op.digest, remember, self.checkpoint)
            require(op.staged is not None and len(op.staged) == 8, "Unidentified temporary file")
            staged = self.verify(parent, op.temporary, op.staged, op.digest, sync=True, single=True)
            require(staged.st_mtime_ns == op.mtime_ns, "Staged mtime changed")
            sync_directory(parent)
        self.verify_claim()
        self.save("STAGED")

    def publish(self) -> None:
        op = self.op
        self.verify_claim()
        with self.target_directory() as parent:
            if op.kind == "duplicate":
                self.verify(parent, self.target.name, op.published, op.digest, sync=True)
            else:
                require(op.staged is not None and len(op.staged) == 8, "Missing named staging proof")
                staged = lookup(parent, op.temporary)
                require(staged is not None, "Missing staging link")
                existing = lookup(parent, self.target.name)
                linked = existing is not None and os.path.samestat(staged, existing)
                # The only expected ctime change here is creation of the second link.
                expected = op.staged[:-1] if linked else op.staged
                staged = self.verify(parent, op.temporary, expected, op.digest)
                require(staged.st_nlink == (2 if linked else 1), "Unexpected temporary links")
                if not linked:
                    for _ in range(128):
                        self.guard()
                        self.checkpoint("before_link")
                        self.output.check(parent, op.temporary)
                        try:
                            os.link(f"/proc/self/fd/{self.output.fd}", self.target.name,
                                    src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=True)
                        except FileExistsError:
                            self.choose_target()
                            self.save("STAGED", event="collision")
                            continue
                        self.output.transitioned(parent, self.target.name, (1, 2))
                        self.output.check(parent, op.temporary)
                        self.checkpoint("linked")
                        break
                    else:
                        raise StateError("Repeated concurrent destination collisions")
                published = self.verify(parent, self.target.name, op.staged[:-1], op.digest,
                                        sync=True, fresh=self.replay and not linked)
                require(published.st_nlink == 2, "Uncertain publication")
                op.published = signature(published)
            sync_directory(parent)
            self.checkpoint("publication_synced")
        self.save("PUBLISHED")

    def record(self) -> None:
        op = self.op
        with self.target_directory() as parent:
            if op.kind != "duplicate":
                # Removing the second link changes ctime. Only this transition
                # tolerates that change, including after a crash following unlink.
                temp = lookup(parent, op.temporary)
                expected = op.published if temp is not None else op.published[:-1]
                info = self.verify(parent, self.target.name, expected, op.digest)
                if temp is not None:
                    require(os.path.samestat(info, temp) and info.st_nlink == 2,
                            "Unrelated staging entry")
                    self.output.check(parent, op.temporary)
                    os.unlink(op.temporary, dir_fd=parent)
                    self.output.transitioned(parent, self.target.name, (2, 1))
                    self.checkpoint("temp_removed")
                require(lookup(parent, op.temporary) is None, "Temporary still present")
                final = self.verify(parent, self.target.name, op.published[:-1], op.digest,
                                    sync=True, single=True, fresh=self.replay and temp is not None)
                op.published = signature(final)
            else:
                self.verify(parent, self.target.name, op.published, op.digest, sync=True)
            sync_directory(parent)
            self.checkpoint("record_synced")
        self.save("RECORDED")

    def check_record(self) -> None:
        op = self.op
        row = self.db.execute("SELECT state,payload FROM recovery_intents WHERE id=?",
                              (op.id,)).fetchone()
        require(row is not None and row[0] == op.state, "Missing durable recording")
        recorded = Intent.normalized_payload(row[1])
        require(recorded == asdict(op), "Inconsistent durable recording")
        if op.kind != "archive":
            return
        entry = self.db.execute(
            "SELECT digest,device,inode,size,mtime_ns,ctime_ns FROM archive_files "
            "WHERE category=? AND path=?", (op.category, os.fsencode(op.target))).fetchone()
        fp = op.published
        require(entry == (bytes.fromhex(op.digest), str(fp[0]), str(fp[1]), *fp[5:]),
                "Missing or inconsistent archive recording")
        require(op.generations.keys() == op.hooks.keys(), "Incomplete generation evidence")
        for name, generation in op.generations.items():
            row = self.db.execute("SELECT fingerprint,pending FROM hook_state WHERE id=?",
                                  (name,)).fetchone()
            require(row is not None and row[0] == op.hooks[name] and row[1] >= generation > 0,
                    "Missing hook generation")

    def remove_claim(self) -> None:
        op = self.op
        with self.target_directory() as parent, self.claim_directory() as claims:
            self.verify(parent, self.target.name, op.published, op.digest, sync=True,
                        single=op.kind != "duplicate", fresh=self.replay)
            sync_directory(parent)
            self.check_record()
            if lookup(claims, "source") is not None:
                self.checkpoint("before_claim_removal")
                self.guard()
                self.check_record()
                self.verify(claims, "source", op.claimed, op.digest,
                            source=True, single=True, fresh=True)
                self.checkpoint("final_removal_check")
                self.guard()
                self.check_record()
                with self.target_directory() as current, self.claim_directory() as private:
                    self.input.check(private, "source")
                    self.output.check(current, self.target.name)
                    os.unlink("source", dir_fd=private)
                self.checkpoint("claim_removed")
            sync_directory(claims)
            self.checkpoint("removal_synced")
        self.save("SOURCE_REMOVED")

    def finish(self) -> None:
        self.check_record()
        with self.target_directory() as parent:
            self.verify(parent, self.target.name, self.op.published, self.op.digest,
                        single=self.op.kind != "duplicate")
        with directory(self.private.parent) as parent:
            storage.check_private(parent)
            existing = lookup(parent, self.op.id)
            if existing is not None:
                require(identity(existing) == self.op.claim_dir, "Unexpected operation directory")
                os.rmdir(self.op.id, dir_fd=parent)
                self.checkpoint("directory_removed")
            sync_directory(parent)
            self.checkpoint("cleanup_synced")
        self.save("COMPLETE")

    def resume(self, *, replay: bool) -> Path | None:
        try:
            self.replay = replay
            with self.files:
                return self._resume(replay)
        except (OSError, sqlite3.Error) as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if (getattr(exc, "errno", None) in (errno.EIO, errno.EROFS, errno.ENODEV, errno.EUCLEAN)
                    or getattr(exc, "sync_failed", False) or code == sqlite3.SQLITE_IOERR):
                try:
                    self.mark_uncertain(exc)
                except (StateError, OSError, sqlite3.Error, ValueError) as failure:
                    # A second, normally local error must not downgrade the first.
                    raise OSError(errno.EIO, f"{exc}. Could not persist uncertain durability: "
                                  f"{failure}") from failure
            raise
        finally:
            self.input = self.output = None

    def mark_uncertain(self, error: Exception) -> None:
        # Never serialize the attempted transition after a failed commit.
        self.db.check_paths(self.cfg)
        require(not self.db.in_transaction, "Uncertain transaction. Stop and inspect offline")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT payload FROM recovery_intents WHERE id=?",
                                  (self.op.id,)).fetchone()
            if row:
                payload = json.loads(row[0])
                payload["uncertain"] = str(error) or type(error).__name__
                self.db.execute("UPDATE recovery_intents SET payload=? WHERE id=?",
                                (json.dumps(payload).encode(), self.op.id))

    def _resume(self, replay: bool) -> Path | None:
        op = self.op
        self.guard()
        if replay and op.state == "PREPARED" and self.cancel_unclaimed():
            return None
        if replay and op.state in ("CLAIMED", "PLANNED", "STAGED"):
            self.refresh_changed()
        while True:
            self.guard()
            if op.state == "PREPARED":
                self.claim(replay)
                if replay:
                    self.refresh_changed()
            elif op.state == "CLAIMED":
                self.plan()
            elif op.state == "PLANNED" and op.kind != "duplicate":
                self.stage()
            elif op.state == "STAGED" or (op.state == "PLANNED" and op.kind == "duplicate"):
                self.publish()
            elif op.state == "PUBLISHED":
                self.record()
            elif op.state == "RECORDED":
                self.remove_claim()
            elif op.state == "SOURCE_REMOVED":
                self.finish()
            elif op.state == "COMPLETE":
                self.check_record()
                if replay and self.output is None:
                    # A restart after COMPLETE has no live publication evidence.
                    with self.target_directory() as parent:
                        self.verify(parent, self.target.name, op.published, op.digest,
                                    single=op.kind != "duplicate")
                self.files.close()
                self.checkpoint("before_retire")
                self.db.execute("DELETE FROM recovery_intents WHERE id=? AND state='COMPLETE'",
                                (op.id,))
                self.checkpoint("retired")
                return self.target
            else:
                raise StateError("Unknown recovery state")


def analysis_evidence(item: Finding) -> dict:
    analysis = item.analysis
    capture = analysis.capture
    return {"status": analysis.status, "extension": analysis.extension,
            "source": capture.source if capture else None,
            "instant": capture.instant.isoformat() if capture and capture.instant else None}


def resolved_mtime(cfg: Config, item: Finding, info: os.stat_result) -> int:
    captured = item.analysis.capture
    if item.analysis.status == "dated" and cfg.normalize_mtime:
        require(captured is not None and captured.instant is not None, "Missing capture time")
        return int(captured.instant.replace(microsecond=0).timestamp()) * 10**9
    return info.st_mtime_ns


def _noop(event: str) -> None:
    pass


class Storage:
    """Process one ready finding at a time inside a locked writer session."""

    def __init__(self, cfg: Config, db: database.Connection, checkpoint: Callable[[str], None] = _noop):
        self.cfg = cfg
        self.db = db
        self.checkpoint = checkpoint
        self.batch = datetime.now(cfg.timezone)
        db.check_paths(cfg)
        self.controls = control_identities(cfg)

        self.blocked: dict[str, Intent] = {}
        self.issues: dict[str, str] = {}
        self.check_orphans()

    def check_orphans(self) -> None:
        with directory(self.cfg.incoming) as root:
            if lookup(root, ".processing") is None:
                return
        with directory(self.cfg.incoming / ".processing") as parent:
            storage.check_private(parent)
            fd = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=parent)
            try:
                for name in os.listdir(fd):
                    require(bool(re.fullmatch("[0-9a-f]{32}", name)) and
                            self.db.execute("SELECT 1 FROM recovery_intents WHERE id=?",
                                            (name,)).fetchone() is not None,
                            f"Orphan processing entry: {name!r}")
            finally:
                os.close(fd)

    def _pending(self) -> Iterator[Intent]:
        require(self.db.execute("SELECT 1 FROM recovery_intents WHERE rowid<=0 LIMIT 1").fetchone()
                is None, "Invalid intent order")
        cursor = 0
        while True:
            row = self.db.execute(
                "SELECT rowid,id,state,payload FROM recovery_intents WHERE rowid>? "
                "ORDER BY rowid LIMIT 1", (cursor,)).fetchone()
            if row is None:
                break
            cursor, key, state, data = row
            try:
                op = Intent.from_payload(data)
                require(key == op.id and state == op.state, "Inconsistent recovery record")
                op.validate(self.cfg)
            except (TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
                raise StateError("Invalid recovery evidence") from exc
            yield op

    def recover(self, *, isolate: bool = False,
                before: Callable[[], None] | None = None,
                completed: Callable[[Intent], None] | None = None) -> list[Path]:
        """Attempt all local conflicts. Explicit isolation permits independent work."""
        recovered = []
        self.blocked.clear()
        self.issues.clear()
        self.db.check_paths(self.cfg)
        binding = database.binding(self.cfg)
        self.check_orphans()
        # A later intent can contain evidence of a shared storage failure.
        # Preflight the complete set before mutating even the first claim.
        for op in self._pending():
            require(op.controls == self.controls and op.binding == binding,
                    "Storage identity or permissions changed")
            require(not op.uncertain, f"Uncertain durability: {op.uncertain}")
        for op in self._pending():
            if before:
                before()
            transfer = Transfer(self.cfg, self.db, op, self.checkpoint)
            try:
                result = transfer.resume(replay=True)
            except (StateError, OSError) as exc:
                if not isolate or not self.local_failure(exc):
                    raise
                self.blocked[op.id] = op
                self.issues[op.id] = str(exc)
            else:
                if result is not None:
                    recovered.append(result)
                    if completed:
                        completed(op)
        return recovered

    def local_failure(self, exc: StateError | OSError) -> bool:
        if getattr(exc, "sync_failed", False):
            return False
        if isinstance(exc, OSError) and exc.errno not in (
                errno.ENOENT, errno.EEXIST, errno.EACCES, errno.EPERM, errno.ENOTEMPTY,
                errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
            return False
        self.db.check_paths(self.cfg)
        require(control_identities(self.cfg) == self.controls, "Control identity changed")
        database.verify_binding(self.db, self.cfg)
        return True

    def isolate_failure(self, exc: StateError | OSError) -> bool:
        """Reserve durable evidence after a failed live transfer without retrying it."""
        if not self.local_failure(exc):
            return False
        self.check_orphans()
        binding = database.binding(self.cfg)
        for op in self._pending():
            require(op.controls == self.controls and op.binding == binding,
                    "Storage identity or permissions changed")
            require(not op.uncertain, f"Uncertain durability: {op.uncertain}")
            self.blocked[op.id] = op
        return True

    def store(self, item: Finding) -> Path:
        op = self.store_intent(item)
        return (self.cfg.rejected if op.kind == "rejected" else self.cfg.archive) / op.target

    def store_intent(self, item: Finding) -> Intent:
        cfg = self.cfg
        pending = {key for key, in self.db.execute("SELECT id FROM recovery_intents")}
        require(pending == self.blocked.keys(), "Recover outstanding transfers first")
        require(self.db.execute("SELECT initialized FROM settings").fetchone()[0],
                "Complete the initial archive index first")
        require(item.analysis.status in ("dated", "undated", "rejected")
                and item.fingerprint is not None, "A stable classified finding is required")
        root, base = naming.destination(cfg, item, self.batch.year)
        source = cfg.incoming / item.path
        with ExitStack() as files:
            with directory(source.parent) as parent:
                original_dir = identity(os.fstat(parent))
                info = os.stat(source.name, dir_fd=parent, follow_symlinks=False)
                require(item.fingerprint.matches(info), "Original source changed")
                pinned = storage.open_verified(files, parent, source.name)
                require(signature(info) == signature(pinned.info) and pinned.info.st_nlink == 1,
                        "Source changed while hashing")
            return self._start(item, root, base, original_dir, pinned, files)

    def _start(self, item: Finding, root: Path, base: Path, original_dir: list[int],
               pinned: storage.VerifiedFile, files: ExitStack) -> Intent:
        cfg = self.cfg
        digest = pinned.digest
        info = pinned.info
        for blocked in self.blocked.values():
            same_media = (item.path.parts[1] == blocked.category and digest == blocked.digest
                          and root == cfg.archive and blocked.kind != "rejected")
            require(str(item.path) != blocked.source and not same_media,
                    "Transfer conflicts with an unresolved operation")
        mtime = resolved_mtime(cfg, item, info)
        op = Intent(uuid4().hex, str(item.path), signature(info), digest,
                    database.binding(cfg), self.batch.isoformat(),
                    "rejected" if root == cfg.rejected else "archive", str(base),
                    mtime, hook_snapshot(cfg), self.controls, analysis=analysis_evidence(item),
                    dated_directory=cfg.dated_directory, dated_stem=cfg.dated_stem,
                    original_dir=original_dir, readiness=cfg.readiness, analysis_digest=digest)
        transfer = Transfer(cfg, self.db, op, self.checkpoint)
        transfer.guard()
        transfer.input = pinned
        transfer.save("PREPARED", insert=True)
        transfer.files = files.pop_all()
        transfer.resume(replay=False)
        return op


@contextmanager
def session(cfg: Config, checkpoint: Callable[[str], None] = _noop) -> Iterator[Storage]:
    with database.writer(cfg) as db:
        yield Storage(cfg, db, checkpoint)

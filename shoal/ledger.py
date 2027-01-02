#!/usr/bin/env python3
"""The unified shoal communication primitive: a git-versioned, append-only event
ledger with one file per writer (readme 5.j, established 2026-09-20).

Every piece of agent traffic — tasking (offer/withdraw), work ownership
(claim/release/done), row state (state), and messages (msg) — is one JSON
line appended to `shoals/<id>/ledger/<writer>.jsonl` in the ledger repo
(config `ledger_repo`, cloned at config `ledger_dir`). One writer per file
means `git pull --rebase` never conflicts; append-only means history is the
audit trail; JSONL means every reader (agent, watcher, report, human via
`shoal show`) parses the same grammar. Direct session sends between peers
are retired: a peer that wants another's attention appends `msg`, and the
target's own `ledger-watch` wakes it.

Grammar (every line: ts, by, type, id; the rest per type):
  offer    to item [verb base prio note src]   put work on a queue (to=slug|*)
  withdraw item [to reason re]                 take an offer back
  claim    item [verb base src]                own the work (first landed wins)
  release  item kind [reason retry]            give it up: decline|lost-race|blocked|handoff
  done     item [verb kind url sha note]       finished (verified against GitHub by reconcile)
  msg      to text [kind re ack]               to=slug|*|user; kind=info|ack|ask|instruct|
                                               stall-suspect|server-respawned|starved|hold
  state    state [sub holder rescan_utc monitor note session host]   row state
  system   event [note]                        ledger-init|generation-*|shoal-retired|shoal-unretired
  capability model task result [effort deciding subject evidence note cost]
                                               one sampled check of a model's work (capability.py):
                                               result=clean|fault; by the group's assessor or user only

A retired shoal's ledger is read only: `append` refuses (retirement.py writes its own last events).

Permissions (checked at read time, so a bad line is flagged and ignored,
never silently honored): a line counts only in its own writer's file, so a name in
`by` that is not the file's gives no authority (`misplaced`, lint E3); only `user` (and the `shoal` system writer) may
offer or withdraw; an offer or withdraw written by a role is a violation
(flattened only, 2026-09-24). A role self-fills by
claiming board items, and hands its own claim to a peer with `release
--kind handoff --to <role>` (an implicit offer the recipient may claim). A
role with fill=assigned may claim only offers addressed to it or `*`;
anyone may msg anyone. Claims: the claim that LANDED on the remote first
wins — `claim()` checks before and after its push and a loser records
`release kind=lost-race` itself.

Shape (also checked at read time): a push can put any bytes into a ledger file, so `parse_line` gives an
event only for a line whose fields have the types the readers use (FIELD_TYPES); any other line is left out
and listed (`malformed`, lint E5), since one of them used to end every reader of the group. Links in the
repository are not checked out as links, and a ledger file that is one is neither read nor written.

Concurrency: one local clone per host, shared by every session on it; all
mutating git operations run under an flock so two sessions on one host
cannot interleave a rebase. Offline: an append that cannot push stays
committed locally and goes out on the next sync; readers keep working on
the last pulled state (a watcher counts fetch failures and dies loudly at 5).
"""
from __future__ import annotations

import datetime
import fcntl
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

DEFAULT_LEDGER_REPO = config.ledger_repo()
LEDGER_DIR = config.ledger_dir()
GIT_ENV = dict(os.environ, PATH="/usr/bin:/bin:/usr/local/bin:" + os.environ.get("PATH", ""),
               GIT_TERMINAL_PROMPT="0")

TYPES = ("offer", "withdraw", "claim", "release", "done", "msg", "state", "system", "queue", "grant", "capability")
QUEUE_NEXT_MAX = 3  # default length of a role's `next` list (one active item + up to N next)


def queue_next_max(spec=None) -> int:
    """How many next items a role declares: `features.workwake.next_max` in the spec
    (`workwake` may be `true` or an object), else QUEUE_NEXT_MAX."""
    ww = (getattr(spec, "features", None) or {}).get("workwake") if spec is not None else None
    raw = ww.get("next_max") if isinstance(ww, dict) else None
    try:
        return max(1, int(raw)) if raw is not None else QUEUE_NEXT_MAX
    except (TypeError, ValueError):
        return QUEUE_NEXT_MAX
RELEASE_KINDS = ("decline", "lost-race", "blocked", "handoff")
MSG_KINDS = ("info", "ack", "request", "ask", "instruct", "stall-suspect", "server-respawned",
             "starved", "hold", "wake-test", "health")
OFFER_SRC = ("user", "board", "peer")
VERB_RE = re.compile(r":(fix|review|scope|design|verify|triage|merge|doc|test|release|investigate)$")
DEFAULT_PRIO = 50


class LedgerError(RuntimeError):
    pass


# The type of each field the readers use. Measured 2027-01-02 over 92,197 events of live ledgers: no field had a second
# one. A field that is not named here is taken as it is; one added to the readers belongs here too
# (tests/test_ledger_shape.py gives every field a wrong type and runs the readers).
STR_FIELDS = ("ts", "by", "type", "id", "item", "verb", "base", "to", "text", "kind", "re", "src", "note", "reason", "retry",
              "cls", "suggest", "url", "sha", "state", "sub", "holder", "target", "blocked_on", "blocked", "rescan_utc",
              "monitor", "session", "host", "tag", "active", "status", "posture", "event", "mode", "level", "until", "since",
              "role", "scope", "grant", "while", "sig", "from", "to_shoal", "from_shoal", "fill", "req", "owner", "server",
              "instance", "gen", "model", "effort", "task", "result", "subject", "evidence", "target_key", "set_by")
FIELD_TYPES = {**dict.fromkeys(STR_FIELDS, str), "prio": int, "version": int, "ack": bool, "wake": bool, "now": bool,
               "part": bool, "next": list, "asks": list, "asks_held": list, "proxy": list, "dropped": list, "order": list,
               "features": list, "next_blocked": dict, "next_blocked_meta": dict, "spend": dict, "servers": dict,
               "lifecycle_checkpoint": dict, "handover_deferral": dict}
MEMBER_TYPES = {"next": str, "asks": str, "order": str, "features": str, "next_blocked": str, "next_blocked_meta": dict,
                "asks_held": dict, "dropped": dict, "proxy": dict, "servers": dict}  # of each entry of a list or a dict
TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z")
LINE_MAX = 1_000_000  # bytes; the longest line measured had 85,762
# what a terminal would obey (an escape sequence in a message), and half a surrogate pair, which no reader can print
CONTROL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
CONTROL_BYTES = re.compile(rb"\\(?:u00[01789]|u[dD][89a-fA-F]|[bf])|[\x7f\xc2]")  # where a line may hold one (raw: only these parse)


def _plain(v):
    """`v` with every control character in its strings replaced, at any depth."""
    if isinstance(v, str):
        return CONTROL_RE.sub("\ufffd", v)
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {_plain(k): _plain(x) for k, x in v.items()}
    return v


@functools.lru_cache(maxsize=4096)
def _is_day(day: str) -> bool:
    try:
        datetime.date.fromisoformat(day)
        return True
    except ValueError:
        return False


def parse_line(raw: bytes, writer: str) -> tuple[dict | None, str]:
    """(event, "") for one line of `writer`'s file, or (None, why) for a line no reader may use; (None, "") when empty."""
    raw = raw.strip()
    if not raw:
        return None, ""
    if len(raw) > LINE_MAX:
        return None, f"{len(raw)} bytes in one line"
    try:
        e = json.loads(raw.decode("utf-8"))
        if (b"\\" in raw or b"\xc2" in raw or b"\x7f" in raw) and CONTROL_BYTES.search(raw):  # three quick looks first
            e = _plain(e)
    except (ValueError, RecursionError):
        return None, "no JSON"
    if not isinstance(e, dict):
        return None, "no JSON object"
    if None in e.values():
        e = {k: v for k, v in e.items() if v is not None}  # a null says what a missing field says
    e.setdefault("by", writer)
    for k in ("ts", "type", "id"):
        if not e.get(k):
            return None, f"no `{k}`"
    for k, v in e.items():
        want = FIELD_TYPES.get(k)
        if want is None:
            continue
        if type(v) is not want:
            return None, f"`{k[:40]}` is a {type(v).__name__}"
        if want is list or want is dict:
            each = MEMBER_TYPES.get(k)
            if each is not None and any(type(x) is not each for x in (v.values() if want is dict else v)):
                return None, f"an entry of `{k}` has another type"
    if not TS_RE.fullmatch(e["ts"]) or not _is_day(e["ts"][:10]):
        return None, "`ts` is no time"
    return e, ""


def is_link(path: str, root: str) -> bool:
    """Whether `path`, or a folder between it and the clone's `root`, is a symbolic link: what it names can be outside."""
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    while len(path) > len(root):
        if os.path.islink(path):
            return True
        path = os.path.dirname(path)
    return False


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime | None = None) -> str:
    return (dt or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> datetime.datetime:
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def _ts(s: str) -> float | None:
    """Epoch seconds of a ledger stamp, None when it does not parse."""
    try:
        return parse_ts(s).timestamp()
    except (TypeError, ValueError):
        return None


# How long a pass (`release --kind decline`, `queue --pass`) keeps a role off an item, by its class, in hours: a blocked
# item comes back once its blocker has had a day to clear; a lane judgment is revisited after three; a duplicate, a call
# for the maintainer or for hardware holds a week. A pass made before the role's latest fill change lapses at once
DECLINE_LAPSE_H = {"blocked": 24, "out-of-lane": 72, "*": 168}


PART_VERBS = ("review",)  # a done of one of these is the writer's own share: the issue stays open for the others


def done_is_part(verb: str, part: bool = False, close: bool = False) -> bool:
    """Whether a done ends only its writer's share of the item. Measured 2026-12-28: twice in a day a role's done of its
    `:review` closed the issue for every role, and the lead whose fix it was could not claim it until the maintainer
    offered it again."""
    return part or (verb in PART_VERBS and not close)


def split_item(item: str) -> tuple[str, str]:
    """'app#600:fix' -> ('app#600', 'fix'); no verb -> ''."""
    item = (item or "").strip()
    m = VERB_RE.search(item)
    if m:
        return item[:m.start()], m.group(1)
    if ":" in item and "#" in item:
        key, verb = item.rsplit(":", 1)
        return key, verb
    return item, ""


def item_key(item: str, owners: dict[str, str] | None = None) -> str:
    """Canonical matching key: lower-case, verb dropped, and the owner stripped when the bare name stands for that
    repository: the group's own (its spec's `repos`), else the default owner's. With the default owner alone, a group
    whose repositories belong to another owner had two keys for one item, and two roles held it at once (2026-12-19)."""
    key, _ = split_item(item)
    key = key.strip().lower()
    if "/" in key and "#" in key:
        owner, rest = key.split("/", 1)
        if owner and owner == config.repo_owner(rest.split("#", 1)[0], owners).lower():
            key = rest
    return key


def new_id(*parts: str) -> str:
    h = hashlib.sha1(("|".join(parts) + "|" + os.urandom(6).hex()).encode()).hexdigest()
    return h[:10]


# ---- git plumbing ------------------------------------------------------------

def git(root: str, *argv: str, timeout: int = 60, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", root, *argv], capture_output=True, text=True,
                       timeout=timeout, env=GIT_ENV)
    if check and r.returncode != 0:
        raise LedgerError(f"git {' '.join(argv[:2])} failed: {(r.stdout + r.stderr).strip()[-300:]}")
    return r


class Lock:
    """flock on <root>/.shoal-lock: every mutating git op on the shared clone."""

    def __init__(self, root: str):
        self.path = os.path.join(root, ".shoal-lock")
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


LEDGER_IGNORES = (".shoal-lock", "*.tmp")


def ensure_gitignore(root: str) -> list[str]:
    """Make the ledger repo's `.gitignore` name the lock file and temp files; returns the
    lines added (none when already present). Existing lines are kept and nothing is
    duplicated. The change is committed (not pushed) so the tree stays clean: an untracked
    `.shoal-lock`, or a modified `.gitignore`, makes the next rebase refuse (measured
    2026-09-28: a hand-made `.gitignore` naming only an older lock name stopped every pull)."""
    path = os.path.join(root, ".gitignore")
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError:
        text = ""
    have = {ln.strip() for ln in text.splitlines()}
    add = [p for p in LEDGER_IGNORES if p not in have]
    if not add:
        return []
    with Lock(root):
        with open(path, "a") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("".join(f"{p}\n" for p in add))
        if os.path.isdir(os.path.join(root, ".git")):
            git(root, "add", "--", ".gitignore", check=False)
            git(root, "commit", "--quiet", "-m", "ledger: ignore the lock file and temp files",
                "--", ".gitignore", check=False)
    return add


UNION_RULE = "shoals/*/ledger/*.jsonl merge=union"
# in the clone's own attributes only, which win over the repository's: a pushed `.gitattributes` cannot have git rewrite
# these files on the way in (another encoding or line end, a filter), which would make every line unreadable, nor hide which lines a push took out
PLAIN_RULE = "shoals/** diff !text !eol !ident !filter !working-tree-encoding"


def _ensure_attributes_locked(root: str) -> list[str]:
    """Caller holds the clone's Lock. Make append-only ledger files merge by union, in two places:
    the clone's own `.git/info/attributes` (in force for every rebase, including one onto a remote
    that does not carry the rule yet) and the repository's `.gitattributes` (committed, not pushed,
    so every other clone gets it). Writer files are append-only, so a union of two appends is exact.
    Two hosts appending to one shared file (`user`, `shoal`) before a sync made the rebase conflict
    and wedged that host's clone: every later pull failed (measured 2026-10-19, two hosts)."""
    done = []
    gitdir = os.path.join(root, ".git")
    if not os.path.isdir(gitdir):
        return done
    for path, commit in ((os.path.join(gitdir, "info", "attributes"), False), (os.path.join(root, ".gitattributes"), True)):
        try:
            text = open(path).read()
        except OSError:
            text = ""
        have = {ln.strip() for ln in text.splitlines()}
        add = [x for x in ((UNION_RULE,) if commit else (PLAIN_RULE, UNION_RULE)) if x not in have]
        if not add:
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("".join(x + "\n" for x in add))
        done.append(path)
        if commit:
            git(root, "add", "--", ".gitattributes", check=False)
            git(root, "commit", "--quiet", "-m", "ledger: append-only writer files merge by union (multi-host)",
                "--", ".gitattributes", check=False)
    return done


def _no_links_locked(root: str) -> None:
    """Caller holds the clone's Lock. Git writes a link of the repository as a small text file here, never as a link: a
    pushed link in a writer's place sent that role's next event into a file outside the ledger."""
    path = os.path.join(root, ".git", "config")
    try:
        with open(path) as fh:
            if re.search(r"^\s*symlinks\s*=\s*false\s*$", fh.read(), re.M):
                return
    except OSError:
        return
    git(root, "config", "core.symlinks", "false", check=False)


def ensure_gitattributes(root: str) -> list[str]:
    """`_ensure_attributes_locked` under the clone's Lock; returns the files changed."""
    with Lock(root):
        _no_links_locked(root)
        return _ensure_attributes_locked(root)


def ensure_clone(root: str = LEDGER_DIR, remote: str = DEFAULT_LEDGER_REPO,
                 quiet: bool = False) -> str:
    """Clone the queue repo if absent. Returns the root."""
    if os.path.isdir(os.path.join(root, ".git")):
        return root
    if not remote:
        raise LedgerError(f"no ledger clone at {root} and no ledger repo to clone: pass --ledger-repo "
                          "or set `ledger_repo` in the host config (SHOAL_LEDGER_REPO)")
    os.makedirs(os.path.dirname(root), exist_ok=True)
    r = subprocess.run(["git", "clone", "--quiet", "-c", "core.symlinks=false", remote, root], capture_output=True,
                       text=True, timeout=120, env=GIT_ENV)
    if r.returncode != 0:
        raise LedgerError(f"clone {remote} -> {root} failed: {(r.stdout + r.stderr).strip()[-300:]}")
    if not quiet:
        print(f"cloned {remote} -> {root}")
    return root


def has_remote(root: str) -> bool:
    return git(root, "remote", check=False).stdout.strip() != ""


def sync_pull(root: str, timeout: int = 60) -> bool:
    """fetch + rebase onto the remote branch. False when the fetch fails
    (offline): the caller keeps working on local state."""
    if not has_remote(root):
        return True
    with Lock(root):
        return sync_pull_locked(root, timeout)


def sync_pull_locked(root: str, timeout: int = 60) -> bool:
    """`sync_pull` for a caller that already holds the clone's Lock (it is not re-entrant)."""
    if not has_remote(root):
        return True
    try:
        r = git(root, "fetch", "--quiet", "origin", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        # a hung fetch is a failed fetch (offline): it killed two watchers on 2026-10-14
        return False
    if r.returncode != 0:
        return False
    _no_links_locked(root)
    _ensure_attributes_locked(root)  # cheap when present; an older clone gets the union rule here
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    # --autostash: a multi-line write (`queue`: claim, state and queue appended, then ONE commit)
    # releases the lock between its appends, so a pull can land on an uncommitted line of another
    # writer's file; a plain rebase refused it and the error killed the pulling watcher (FM-17,
    # measured 2026-10-13: ie-integration and it-arch-reviewer read NOWATCH). One file per writer,
    # so the stashed line always re-applies.
    from ledger_history import own_rebased, own_unsent
    unsent = own_unsent(root, f"origin/{branch}")
    r = git(root, "rebase", "--quiet", "--autostash", f"origin/{branch}", check=False, timeout=timeout)
    if r.returncode != 0 and not _keep_own_files_locked(root, timeout):
        git(root, "rebase", "--abort", check=False)
        raise LedgerError(f"rebase onto origin/{branch} failed (should be impossible: one file per "
                          f"writer, and shared append-only files merge by union): "
                          f"{(r.stdout + r.stderr).strip()[-300:]}")
    own_rebased(root, f"origin/{branch}", unsent)
    return True


def _keep_own_files_locked(root: str, timeout: int = 60) -> bool:
    """Caller holds the clone's Lock, inside a rebase that stopped. A push removed a writer's file in which this clone has a
    line not sent yet: keep this clone's whole file, line included, and go on. True when the rebase went through. Without it
    the clone never pulled again, and every watcher on the host ended after five tries. Any other conflict is not touched."""
    for _ in range(200):  # one stop a commit
        state = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no", check=False).stdout.split("\0")
        stuck = [x for x in state if x[:2] in ("DD", "AU", "UD", "UA", "DU", "AA", "UU")]
        ours = [x[3:] for x in stuck if x[:2] == "DU" and re.fullmatch(r"shoals/[^/]+/ledger/[^/]+\.jsonl", x[3:])]
        if not ours or len(ours) != len(stuck):
            return False
        git(root, "add", "--", *ours)
        r = git(root, "-c", "core.editor=true", "rebase", "--continue", check=False, timeout=timeout)
        if r.returncode == 0:
            return True
    return False


def sync_push(root: str, attempts: int = 3) -> bool:
    if not has_remote(root):
        return True
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    for _ in range(attempts):
        with Lock(root):
            r = git(root, "push", "--quiet", "origin", branch, check=False, timeout=60)
        if r.returncode == 0:
            return True
        if not sync_pull(root):
            return False
    return False


def unpushed(root: str) -> int:
    if not has_remote(root):
        return 0
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    r = git(root, "rev-list", "--count", f"origin/{branch}..HEAD", check=False)
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


# ---- the ledger --------------------------------------------------------------

class Ledger:
    def __init__(self, sid: str, root: str = "", sync: bool = True):
        self.sid = sid
        self.root = root or LEDGER_DIR
        self.sync = sync and has_remote(self.root) if os.path.isdir(self.root) else sync
        from layout import group_dir
        self.dir = group_dir(self.root, sid)
        self.ldir = os.path.join(self.dir, "ledger")
        self._events: list[dict] | None = None
        self._misplaced: list[dict] = []
        self._malformed: list[dict] = []

    # -- files
    @staticmethod
    def file_name(writer: str) -> str:
        """The name of a writer's file, without its ending."""
        return re.sub(r"[^A-Za-z0-9_.-]", "-", writer)

    def writer_path(self, writer: str) -> str:
        return os.path.join(self.ldir, f"{self.file_name(writer)}.jsonl")

    def exists(self) -> bool:
        return os.path.isdir(self.ldir)

    def init(self, spec_snapshot: dict | None = None, note: str = "") -> str:
        ensure_gitignore(self.root)
        ensure_gitattributes(self.root)
        os.makedirs(self.ldir, exist_ok=True)
        keep = os.path.join(self.ldir, ".gitkeep")
        if not os.path.exists(keep):
            open(keep, "a").close()
        paths = [keep]
        if spec_snapshot is not None:
            from layout import spec_file
            sp = spec_file(self.dir)
            with open(sp, "w") as fh:
                json.dump(spec_snapshot, fh, indent=2)
                fh.write("\n")
            paths.append(sp)
        with Lock(self.root):
            rels = [os.path.relpath(p, self.root) for p in paths]
            git(self.root, "add", "--", *rels)
            git(self.root, "commit", "--quiet", "-m", f"{self.sid}: ledger init (spec snapshot)", "--", *rels,
                check=False)
        return self.append(SYSTEM_WRITER, "system", event="ledger-init", note=note, _commit=True)["id"]

    def snapshot_spec(self, spec_dict: dict, push: bool = True) -> None:
        """Refresh the group's spec copy in the ledger (the copy remote agents read)."""
        from layout import spec_file
        os.makedirs(self.dir, exist_ok=True)
        p = spec_file(self.dir)
        with open(p, "w") as fh:
            json.dump(spec_dict, fh, indent=2)
            fh.write("\n")
        with Lock(self.root):
            git(self.root, "add", "--", os.path.relpath(p, self.root))
            r = git(self.root, "commit", "--quiet", "-m", f"{self.sid}: spec snapshot", check=False)
            if r.returncode == 0:
                from ledger_history import note_own_save
                note_own_save(self.root)
        if push and self.sync and r.returncode == 0:
            sync_push(self.root)

    # -- write
    def read_only(self) -> str:
        """Why this ledger takes no more events ('' while it does): its shoal is retired."""
        from layout import spec_file
        try:
            with open(spec_file(self.dir)) as fh:
                when = json.load(fh).get("retired_utc")
        except (OSError, ValueError, AttributeError):
            return ""
        return f"{self.sid} is retired (since {when}): its ledger is read only (nothing written)" if when else ""

    def append(self, by: str, typ: str, _commit: bool = True, _push: bool | None = None,
               _finalize=None, _retiring: bool = False, **fields) -> dict:
        """Append one event. A retired shoal's ledger refuses every event except the retirement's own: its hook outcomes,
        and what retirement.py writes with `_retiring`."""
        if typ not in TYPES:
            raise LedgerError(f"unknown event type {typ!r} (want one of {TYPES})")
        if not _retiring and not (by == SYSTEM_WRITER and typ == "system" and fields.get("event") == "retire-hook"):
            why = self.read_only()
            if why:
                raise LedgerError(why)
        ev = {"ts": iso(), "by": by, "type": typ}
        ev["id"] = new_id(ev["ts"], by, typ, str(fields.get("item") or fields.get("to") or ""))
        for k, v in fields.items():
            if v is None or v == "":
                continue
            ev[k] = v
        if _finalize is not None:
            _finalize(ev)  # may add derived fields (a grant's signature) before serialization
        if "item" in ev:
            key, verb = split_item(str(ev["item"]))
            ev["item"] = key
            if verb and not ev.get("verb"):
                ev["verb"] = verb
        os.makedirs(self.ldir, exist_ok=True)
        path = self.writer_path(by)
        line = json.dumps(ev, separators=(",", ":"), ensure_ascii=False)
        with Lock(self.root):
            self._write(path, line + "\n")
            if _commit:
                rel = os.path.relpath(path, self.root)
                git(self.root, "add", "--", rel)
                subject = f"{self.sid} {by} {typ} {ev.get('item') or ev.get('to') or ev.get('event') or ''}".strip()
                git(self.root, "commit", "--quiet", "-m", subject[:72], "--", rel)
        self._events = None
        push = self.sync if _push is None else _push
        if _commit and push:
            sync_push(self.root)
        return ev

    def _write(self, path: str, text: str) -> None:
        """Append to a writer's file, never through a link: one that a push put there would send the event into a file
        outside the ledger. A file whose last line has no end gets one first, or both lines would be lost."""
        if is_link(path, self.root):
            raise LedgerError(f"{os.path.relpath(path, self.root)} is a link, or stands in a linked folder: nothing written. "
                              "A push replaced it: look at `git log` of that path")
        with open(path, "ab+") as fh:
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    text = "\n" + text
            fh.write(text.encode("utf-8", "replace"))

    def commit_own(self, by: str, subject: str) -> None:
        """Commit lines appended with `_commit=False` to `by`'s file as ONE commit
        (batch verbs such as `triage`); a no-op when nothing is staged."""
        path = self.writer_path(by)
        rel = os.path.relpath(path, self.root)
        with Lock(self.root):
            git(self.root, "add", "--", rel)
            if subprocess.run(["git", "-C", self.root, "diff", "--cached", "--quiet", "--", rel],
                              env=GIT_ENV).returncode == 0:
                return
            git(self.root, "commit", "--quiet", "-m", subject[:72], "--", rel)
        self._events = None

    # -- read
    def pull(self) -> bool:
        ok = sync_pull(self.root) if self.sync else True
        self._events = None
        return ok

    def events(self, reload: bool = False) -> list[dict]:
        """Every event, oldest first. A line whose `by` is not the writer of the file it stands in is left out, for every
        reader alike: one member could write `user` or a peer's name into its own file and so offer work, send the
        maintainer's mail, end a peer's claim or overwrite its state. `misplaced` lists them."""
        if self._events is not None and not reload:
            return self._events
        evs, misplaced, malformed = [], [], []
        if os.path.isdir(self.ldir):
            for fn in sorted(os.listdir(self.ldir)):
                if not fn.endswith(".jsonl"):
                    continue
                writer, path = fn[:-6], os.path.join(self.ldir, fn)
                if is_link(path, self.root) or not os.path.isfile(path):
                    malformed.append({"file": writer, "line": 0, "why": "a link or no regular file: nothing in it is read"})
                    continue
                with open(path, "rb") as fh:
                    for n, line in enumerate(fh):
                        e, why = parse_line(line, writer)
                        if e is None:
                            if why:
                                malformed.append({"file": writer, "line": n + 1, "why": why})
                            continue
                        e["_writer_file"] = writer
                        e["_n"] = n
                        (evs if self.file_name(e["by"]) == writer else misplaced).append(e)
        evs.sort(key=lambda e: (e["ts"], e["by"], e["_n"]))
        self._events, self._misplaced, self._malformed = evs, misplaced, malformed
        return evs

    def malformed(self) -> list[dict]:
        """The lines no reader may use: {file, line (from 1; 0 for the whole file), why}."""
        self.events()
        return self._malformed

    def misplaced(self) -> list[dict]:
        """The lines `events` leaves out: each stands in the file of another writer than the one it names."""
        self.events()
        return self._misplaced

    def landed_order(self, ids: list[str]) -> dict[str, int]:
        """Commit position of each event id on the current branch (0 = oldest).
        Used only to settle contested claims; ids not found map to a large number."""
        out = {}
        try:
            log = git(self.root, "log", "--reverse", "--format=%H", "--", os.path.relpath(self.ldir, self.root)).stdout.split()
            pos = {h: i for i, h in enumerate(log)}
            for i in ids:
                r = git(self.root, "log", "--format=%H", "-S", f'"id":"{i}"', "--",
                        os.path.relpath(self.ldir, self.root), check=False)
                hs = r.stdout.split()
                out[i] = min((pos.get(h, 10**9) for h in hs), default=10**9)
        except LedgerError:
            for i in ids:
                out[i] = 10**9
        return out


# ---- permissions -------------------------------------------------------------

# The system writer: `shoal`.
SYSTEM_WRITER = "shoal"
SYSTEM_WRITERS = (SYSTEM_WRITER,)
RETIRE_EVENTS = ("shoal-retired", "shoal-unretired")  # each ends every grant signed before it (grants.ended_before)
OFFER_WRITERS = ("user",) + SYSTEM_WRITERS  # the only writers that may offer or withdraw


class Perms:
    """Resolved from the shoal spec; `user` and `shoal` are implicit writers."""

    def __init__(self, spec=None):
        self.roles = {}
        if spec is not None:
            for r in spec.roles:
                self.roles[r.slug] = {"fill": getattr(r, "fill", "assigned")}

    def is_role(self, by: str) -> bool:
        return by in self.roles

    def may_offer(self, by: str, to: str) -> bool:
        """Only `user` (and the `shoal` system writer) puts work on a queue; a role-written
        offer is a violation. Peer transfer is `release --kind handoff --to`, never an offer."""
        return by in OFFER_WRITERS

    def may_withdraw(self, by: str, offer: dict | None) -> bool:
        return by in OFFER_WRITERS

    def may_claim(self, by: str, addressed_to: str | None, src: str) -> bool:
        """addressed_to: the offer's `to` (slug, `*`) or None when no offer exists
        (board/self claim)."""
        if by in OFFER_WRITERS:
            return True
        role = self.roles.get(by)
        if role is None:
            return False
        if addressed_to in (by, "*"):
            return True
        if addressed_to is None:
            return role.get("fill") == "self"
        return False


# ---- projection --------------------------------------------------------------

def _settle(t: dict, release: dict) -> None:
    """A pending transfer answered by its holder's release: done when it handed the item to the target, else failed."""
    ok = release.get("kind") == "handoff" and release.get("to") == t["to"]
    t.update(status="done" if ok else "failed", release=release)


class View:
    """Fold the ledger into queue status. Invalid events (permission
    violations) are collected in `violations` and otherwise ignored."""

    def __init__(self, ledger: Ledger, spec=None):
        self.ledger = ledger
        self.spec = spec
        self.perms = Perms(spec)
        self.repo_owners = config.repo_owners(getattr(spec, "repos", None))  # what a bare repository name means here
        config.use_repos(self.repo_owners)
        self.offers: dict[str, dict] = {}       # offer id -> offer (with status)
        self.by_item: dict[str, list[dict]] = {}  # item key -> offers
        self.claims: dict[str, list[dict]] = {}   # item key -> live claims (ordered)
        self.done: dict[str, dict] = {}           # item key -> done event
        self.reopened: dict[str, list] = {}       # item key -> done events a later user offer reopened
        self.releases: list[dict] = []
        self.msgs: list[dict] = []
        self.states: dict[str, dict] = {}         # slug -> last state event
        self.queues: dict[str, dict] = {}         # slug -> latest role-owned `queue` version
        self.modes: dict[str, dict] = {}          # mode name -> latest system mode event
        self.grant_events: list[dict] = []        # grant/revoke events by `user` (verified lazily, grants.py)
        self.capability_events: list[dict] = []   # sampled checks by the assessor or `user` (capability.py)
        self.last_by: dict[str, str] = {}         # writer -> last ts
        self.violations: list[tuple[dict, str]] = []
        self.contested: dict[str, list[dict]] = {}
        self.dismissals: dict[str, dict] = {}     # slug -> latest needs-dismissed or needs-restored event
        self.fills: dict[str, str] = {}           # slug -> ts of its latest role-fill change
        self.retirements: list[dict] = []         # shoal-retired and shoal-unretired events, oldest first
        self._transfers: list[dict] = []          # `shoal transfer` records, each with its status (transfers())
        self.mcp: dict[str, dict] = {}            # slug -> latest `mcp-servers` event (mcp_servers.py)
        self.moves: list[dict] = []               # `role-moved` events (move_role.py): a role that left or came
        self._left: set[str] = set()              # roles that left: `role-moved` to another shoal, `role-removed`
        self._fold()
        # a role that left the spec has no state here any more: its last one (waiting on you, on a peer, on CI) is where it
        # is now, or nowhere. Every list of roles by their state reads `states` (the daily "roles waiting on you" page,
        # `blocked_by`, the CI sweep's targets), and one that moved on 2026-12-07 stayed on its old shoal's page
        for slug in self._left:
            if spec is not None and spec.role(slug) is None:
                self.states.pop(slug, None)
                self.queues.pop(slug, None)  # its queue's blockers name peers it no longer waits on here (_departed)

    def _viol(self, e: dict, why: str) -> None:
        self.violations.append((e, why))

    def _departed(self) -> dict[str, str]:
        """{slug: fill} for roles this ledger saw leave (`role-moved` out, renamed, or `role-removed`) that the spec does not
        have now. Each wrote as a role until it left: its own claims before that are no violations (after a rename on
        2026-12-09 the shoal's view listed every claim the role ever made under its old name as one)."""
        out: dict[str, str] = {}
        if self.spec is None:
            return out
        for e in self.ledger.events():
            if e.get("type") == "system" and e.get("by") in OFFER_WRITERS and (
                    e.get("event") == "role-removed" or (e.get("event") == "role-moved" and e.get("to_shoal"))):
                slug = str(e.get("role") or "")
                if slug and not self.perms.is_role(slug):
                    out[slug] = str(e.get("fill") or "assigned")
        return out

    def _fold(self) -> None:
        departed = self._departed()
        for slug, fill in departed.items():
            self.perms.roles[slug] = {"fill": fill}
        for e in self.ledger.events():
            by, typ = e.get("by", "?"), e.get("type")
            self.last_by[by] = max(self.last_by.get(by, ""), e["ts"])
            if typ == "system" and e.get("by") in OFFER_WRITERS and str(e.get("role") or "") in departed and (
                    e.get("event") == "role-removed" or (e.get("event") == "role-moved" and e.get("to_shoal"))):
                self.perms.roles.pop(str(e.get("role")), None)  # from here on it writes here no more
            if typ == "offer":
                to = e.get("to", "")
                if not to or not e.get("item"):
                    self._viol(e, "offer without to/item")
                    continue
                if not self.perms.may_offer(by, to):
                    self._viol(e, f"{by} may not offer to {to}")
                    continue
                e = dict(e, status="open")
                key = self.key(e["item"])
                if by == "user" and key in self.done:
                    # the maintainer offering a done item opens a new round of work on it (a review
                    # after another role's smoke check, 2026-10-13: the key drops the verb); a role's
                    # offer never reopens one (cmd_offer refuses it)
                    self.reopened.setdefault(key, []).append(self.done.pop(key))
                self.offers[e["id"]] = e
                self.by_item.setdefault(key, []).append(e)
            elif typ == "withdraw":
                key = self.key(e.get("item", ""))
                targets = [o for o in self.by_item.get(key, []) if o["status"] in ("open", "claimed", "declined")
                           and (not e.get("to") or o["to"] == e.get("to"))
                           and (not e.get("re") or o["id"] == e.get("re"))]
                if not targets:
                    self._viol(e, "withdraw with no open or claimed offer")
                    continue
                for o in targets:
                    if not self.perms.may_withdraw(by, o):
                        self._viol(e, f"{by} may not withdraw {o['id']}")
                        continue
                    o["status"] = "withdrawn"
                    o["withdrawn_by"] = by
            elif typ == "claim":
                key = self.key(e.get("item", ""))
                if not key:
                    self._viol(e, "claim without item")
                    continue
                if key in self.done:
                    self._viol(e, "claim on a done item")
                    continue
                addressed = None
                for o in self.by_item.get(key, []):
                    if o["status"] == "open" and o["to"] in (by, "*"):
                        addressed = o["to"]
                        break
                if addressed is None and any(o["status"] == "open" for o in self.by_item.get(key, [])):
                    addressed = next(o["to"] for o in self.by_item.get(key, []) if o["status"] == "open")
                if addressed is None and self.declined_handoff(key, by):
                    addressed = by
                if not self.perms.may_claim(by, addressed, e.get("src", "")):
                    self._viol(e, f"{by} may not claim {key} (offer to {addressed})")
                    continue
                live = [c for c in self.claims.get(key, []) if c.get("_live")]
                if any(c["by"] == by for c in live):
                    continue  # idempotent re-claim
                e = dict(e, _live=True)
                self.claims.setdefault(key, []).append(e)
                for o in self.by_item.get(key, []):
                    if o["status"] == "open" and o["to"] in (by, "*"):
                        o["status"] = "claimed"
                        o["claimed_by"] = by
            elif typ == "release":
                key = self.key(e.get("item", ""))
                mine = [c for c in self.claims.get(key, []) if c.get("_live") and c["by"] == by]
                for c in mine:
                    c["_live"] = False
                    c["released"] = e
                self.releases.append(e)
                for t in self._transfers:  # the holder's answer to a `shoal transfer` of this item
                    if t["status"] == "pending" and t["item"] == key and t["from"] == by:
                        _settle(t, e)
                if e.get("kind") == "handoff" and e.get("to") and mine:
                    # the holder hands ITS OWN claim to a named role: an implicit offer, so the
                    # recipient can claim it (and is woken if idle); no peer write to a queue
                    o = {"id": e["id"] + "-h", "ts": e["ts"], "by": by, "type": "offer", "to": e["to"],
                         "item": key, "verb": e.get("verb") or (mine[0].get("verb") or ""),
                         "prio": int(e.get("prio") or 20), "src": "handoff",
                         "note": e.get("reason", ""), "status": "open"}
                    self.offers[o["id"]] = o
                    self.by_item.setdefault(key, []).append(o)
                if e.get("kind") == "decline":
                    for o in self.by_item.get(key, []):
                        # a handoff to this role is over with its no: left open it kept every other role, its sender included,
                        # off an item nobody held (2026-12-19). The maintainer's offer stays theirs to withdraw
                        ours = o.get("src") == "handoff" and o["to"] == by and o["status"] == "open"
                        if not ours and not (o["status"] == "claimed" and o.get("claimed_by") == by):
                            continue
                        o["status"] = "declined" if o.get("src") == "handoff" and o["to"] == by else "open"
                        o.pop("claimed_by", None)
                        o["declined_by"] = sorted(set(o.get("declined_by", []) + [by]))
            elif typ == "done":
                key = self.key(e.get("item", ""))
                if e.get("part"):  # the writer's own share: its claim and its offers end, the item stays open for the others
                    for c in self.claims.get(key, []):
                        if c.get("_live") and c["by"] == by:
                            c["_live"] = False
                            c["done"] = e
                    for o in self.by_item.get(key, []):
                        if (o["status"] == "claimed" and o.get("claimed_by") == by) or (o["status"] == "open" and o["to"] == by):
                            o["status"] = "done"
                    for t in self._transfers:  # the holder's claim ended: a transfer away from it has nothing to move
                        if t["status"] == "pending" and t["item"] == key and t["from"] == by:
                            t.update(status="superseded", by_event=e["id"])
                    continue
                self.done[key] = e
                for t in self._transfers:
                    if t["status"] == "pending" and t["item"] == key:
                        t.update(status="superseded", by_event=e["id"])
                for c in self.claims.get(key, []):
                    if c.get("_live"):
                        c["_live"] = False
                        c["done"] = e
                for o in self.by_item.get(key, []):
                    if o["status"] in ("open", "claimed"):
                        o["status"] = "done"
            elif typ == "msg":
                self.msgs.append(e)
            elif typ == "state":
                self.states[by] = e
            elif typ == "queue":
                if e.get("_writer_file") != by or (self.spec is not None and not self.perms.is_role(by)):
                    self._viol(e, f"queue event by {by} not in its own role file")
                    continue
                self.queues[by] = e
            elif typ == "grant":
                if by != "user" or e.get("_writer_file") != "user":
                    self._viol(e, f"grant event by {by}: only the maintainer grants")
                    continue
                self.grant_events.append(e)
            elif typ == "capability":
                import capability as _cap
                why = _cap.refusal(self.spec, by, str(e.get("subject") or ""), e.get("_writer_file")) or _cap.malformed(e)
                if why:
                    self._viol(e, why)
                    continue
                self.capability_events.append(e)
            elif typ == "system" and e.get("event") in ("needs-dismissed", "needs-restored"):
                if by not in OFFER_WRITERS:
                    self._viol(e, f"{by} may not dismiss a role's needs-you")
                    continue
                self.dismissals[str(e.get("role") or "")] = e
            elif typ == "system" and e.get("event") in RETIRE_EVENTS:
                if by != SYSTEM_WRITER or e.get("_writer_file") != SYSTEM_WRITER:
                    self._viol(e, f"{by} may not end or bring back the shoal")
                    continue
                self.retirements.append(e)
            elif typ == "system" and e.get("event") == "mcp-servers" and by in OFFER_WRITERS:
                self.mcp[str(e.get("role") or "")] = e
            elif typ == "system" and e.get("event") == "role-fill":
                self.fills[str(e.get("role") or "")] = e.get("ts", "")  # the latest fill change: older passes lapse
            elif typ == "system" and e.get("event") == "role-moved":
                if by not in OFFER_WRITERS:
                    self._viol(e, f"{by} may not move a role")
                    continue
                self.moves.append(e)
                if e.get("to_shoal"):
                    self._left.add(str(e.get("role") or ""))
            elif typ == "system" and e.get("event") == "role-removed" and by in OFFER_WRITERS:
                self._left.add(str(e.get("role") or ""))
            elif typ == "system" and e.get("event") == "transfer":
                if by not in OFFER_WRITERS:
                    self._viol(e, f"{by} may not transfer an item")
                    continue
                key = self.key(e.get("item", ""))
                for t in self._transfers:  # a later transfer of the same item replaces a pending one
                    if t["status"] == "pending" and t["item"] == key:
                        t.update(status="superseded", by_event=e["id"])
                t = {"id": e["id"], "ts": e["ts"], "item": key, "from": e.get("from") or "", "to": e.get("to") or "",
                     "prio": e.get("prio"), "req": e.get("req"), "note": e.get("note") or "",
                     "status": "pending" if e.get("req") else "done"}
                self._transfers.append(t)
                # events of one second fold by writer, so a holder's release in the transfer's own second folds
                # first (measured 2026-11-08: a fast run left a landed handoff's transfer pending); the transfer
                # verb checks the holder before it writes, so such a release answers it
                for r in self.releases:
                    if t["status"] == "pending" and r["ts"] == t["ts"] and r["by"] == t["from"] \
                            and self.key(r.get("item", "")) == key:
                        _settle(t, r)
            elif typ == "system" and e.get("mode"):
                if by not in OFFER_WRITERS:
                    self._viol(e, f"{by} may not set mode {e.get('mode')}")
                    continue
                self.modes[e["mode"]] = e
        for key, cs in self.claims.items():
            live = [c for c in cs if c.get("_live")]
            if len(live) > 1:
                self.contested[key] = live

    def key(self, item: str) -> str:
        """`item_key` by this group's own repositories, whichever group the process folded last."""
        return item_key(item, self.repo_owners)

    def declined_handoff(self, key: str, slug: str) -> bool:
        """True when `slug` declined a handoff of this item: it may still take it up, while nobody else was given it."""
        return any(o["status"] == "declined" and o["to"] == slug for o in self.by_item.get(self.key(key), []))

    # -- queries
    def winner(self, key: str) -> dict | None:
        """The live claim that landed first (contested: commit order, then ts)."""
        key = self.key(key)
        live = [c for c in self.claims.get(key, []) if c.get("_live")]
        if not live:
            return None
        if len(live) == 1:
            return live[0]
        order = self.ledger.landed_order([c["id"] for c in live])
        return sorted(live, key=lambda c: (order.get(c["id"], 10**9), c["ts"], c["by"]))[0]

    def others_on(self, key: str, by: str) -> list[str]:
        """The other roles a done of `key` by `by` would end the item for: 'lead (holds it)', 'lead (offered it)'. The
        maintainer ends an item for everyone on purpose, and an offer to `*` or to its decliner waits for nobody. Measured over
        two live ledgers on 2026-12-29: 5 of 637 whole-item dones met one, three of them reviews (a share by now) and two
        fixes, and the maintainer had to offer both of those again."""
        if by in OFFER_WRITERS:
            return []
        key = self.key(key)
        here = lambda slug: slug != by and (self.spec is None or self.perms.is_role(slug))  # noqa: E731 - a role that left waits no more
        out = {o["to"]: "offered it" for o in self.by_item.get(key, []) if o["status"] == "open" and o["to"] != "*"
               and o["to"] not in o.get("declined_by", []) and here(o["to"])}
        out.update({c["by"]: "holds it" for c in self.claims.get(key, []) if c.get("_live") and here(c["by"])})
        return [f"{slug} ({why})" for slug, why in sorted(out.items())]

    def active(self, slug: str) -> list[dict]:
        out = []
        for key, cs in self.claims.items():
            for c in cs:
                if c.get("_live") and c["by"] == slug:
                    w = self.winner(key)
                    out.append(dict(c, contested=(w is not None and w["by"] != slug)))
        return sorted(out, key=lambda c: c["ts"])

    def queue(self, slug: str) -> list[dict]:
        """Open offers addressed to slug or `*` (not declined by slug), by prio then ts."""
        out = [o for o in self.offers.values() if o["status"] == "open"
               and o["to"] in (slug, "*") and slug not in o.get("declined_by", [])]
        return sorted(out, key=lambda o: (int(o.get("prio", DEFAULT_PRIO)), o["ts"]))

    def decline_mail(self, slug: str, items: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """(role, text) for each role whose handoff `slug` is about to decline, from (item, reason) pairs. Its offer closes
        with the decline, and the item then has neither a holder nor an offer, which only this mail says."""
        out = []
        for item, why in items:
            key = self.key(item)
            for o in self.by_item.get(key, []):
                mine = o["status"] == "open" or o["status"] == "claimed" and o.get("claimed_by") == slug
                if mine and o.get("src") == "handoff" and o["to"] == slug and self.perms.is_role(o["by"]):
                    out.append((o["by"], f"{slug} declined the {key} you handed over ({o['id']}): {short(why, 200) or 'no reason given'}. "
                                         f"It is nobody's now: claim it again, hand it to another role, or leave it on the board"))
        return out

    def declined(self, slug: str, now: float | None = None) -> dict[str, dict]:
        """The items `slug` passed on that still keep it off them. A pass lapses (DECLINE_LAPSE_H by its class: a
        `blocked` pass after a day, an `out-of-lane` one after three, the rest after a week), and so does every pass
        made before the role's latest fill change, so an item comes back to the pool instead of staying out of reach
        (measured 2026-11-11: two fill=self roles idle with 19 and 17 of the board's 30 items passed, most from their
        fill=assigned days)."""
        refill = self.fills.get(slug, "")
        now = time.time() if now is None else now
        out = {}
        for r in self.releases:
            if r["by"] != slug or r.get("kind") != "decline":
                continue
            if refill and r.get("ts", "") < refill:
                continue
            t = _ts(r.get("ts", ""))
            hours = DECLINE_LAPSE_H.get(str(r.get("cls") or ""), DECLINE_LAPSE_H["*"])
            if t is not None and now - t > hours * 3600:
                continue
            out[self.key(r.get("item", ""))] = r
        return out

    def taken(self) -> set[str]:
        """Item keys that are claimed (live) or done: not candidates for anyone."""
        s = set(self.done)
        for key, cs in self.claims.items():
            if any(c.get("_live") for c in cs):
                s.add(key)
        return s

    def offered_open(self) -> set[str]:
        """Item keys with an open offer to anyone: already in the system, so
        never re-surfaced as a board candidate."""
        return {self.key(o["item"]) for o in self.offers.values() if o["status"] == "open"}

    def last_done(self, slug: str, n: int = 3) -> list[dict]:
        ds = [d for d in self.done.values() if d["by"] == slug]
        return sorted(ds, key=lambda d: d["ts"])[-n:]

    def msgs_to(self, slug: str, since_ts: str = "") -> list[dict]:
        return [m for m in self.msgs if m.get("to") in (slug, "*") and m["ts"] > since_ts
                and m.get("by") != slug]

    def unacked(self, slug: str) -> list[dict]:
        """msgs by slug with ack=true that have no msg re=<id> from the target."""
        return [m for m in self.msgs if m["by"] == slug and m.get("ack") and not self.acknowledged(m)]

    def acknowledged(self, request: dict) -> bool:
        """A linked response from the addressed recipient, never an unrelated writer or queue write. The maintainer's
        side is one sender: a request signed `user` (the maintainer, or an operator seat acting for them) is acked by
        a reply to `user` or to a seat's `ext:<label>`, and a seat's `ext:` request by a reply to `user` (2026-12-12: a
        role acked the operator seat's `--by user` request to `ext:<seat>`, and health kept chasing it)."""
        return any(m.get("re") == request["id"] and self._to_sender(m.get("to"), request["by"])
                   and (m.get("by") == request.get("to") or
                        (request.get("to") == "*" and m.get("by") != request["by"])) for m in self.msgs)

    def answered_unlinked(self, request: dict) -> bool:
        """Whether the recipient of one role's request has written to its sender since, in a message linked to nothing:
        most likely the answer without its `--re` (measured 2026-12-16: both unacked-work pages of one hour were such
        answers). Not an acknowledgment, so the request stays listed and its recipient is still woken for it; it is only
        no reason to page the maintainer. Never for a request of the maintainer's side or of shoal itself, whose sender
        waits for the link, nor for a `session-blocked` wait's request, whose sender still waits after the message."""
        by, to = request.get("by"), request.get("to")
        if by == "user" or by in SYSTEM_WRITERS or str(by or "").startswith("ext:") or request.get("blocked"):
            return False
        return any(m.get("by") == to and m.get("to") == by and not m.get("re") and m["ts"] > request["ts"]
                   for m in self.msgs)

    @staticmethod
    def _to_sender(to, by) -> bool:
        """Whether a reply addressed `to` reaches a request's sender `by` (acknowledged)."""
        if to in (by, "*"):
            return True
        side = lambda x: x == "user" or str(x or "").startswith("ext:")  # noqa: E731
        return side(to) and side(by)

    def _still_blocked(self, request: dict) -> bool:
        """A `session-blocked` wait's request to its holder (`worker.blocked_requests`) is work only while its sender
        still waits on that target: once the wait ends (the holder did it, or the sender moved on) it is not chased."""
        st = self.states.get(request["by"]) or {}
        return (st.get("state") == "waiting" and st.get("sub") == "session-blocked"
                and request["blocked"] in (st.get("target") or "", st.get("blocked_on") or ""))

    def unacked_to(self, slug: str) -> list[dict]:
        # a replaced queue order, and a transfer's request once its handoff landed (or it failed or was replaced), are
        # no longer work to chase
        closed = ({o["id"] for o in self.queue_orders(slug) if o["status"] == "superseded"}
                  | {t["req"] for t in self._transfers if t["req"] and t["status"] != "pending"}
                  | {m["id"] for m in self.msgs if m.get("blocked") and not self._still_blocked(m)})
        return [m for m in self.msgs if m.get("to") == slug and m.get("kind") == "request"
                and m.get("ack") and not self.acknowledged(m) and m["id"] not in closed]

    def transfers(self, slug: str | None = None) -> list[dict]:
        """`shoal transfer` records, oldest first, each with a status: pending (the holder has not released it),
        done (its handoff to the target landed, or nothing was held), failed (the holder released it another way;
        `release` attached) or superseded (a later transfer of the item, or its done). With slug: those from or to it."""
        return [dict(t) for t in self._transfers if slug is None or slug in (t["from"], t["to"])]

    def queue_orders(self, slug: str) -> list[dict]:
        """The maintainer's `shoal queue-order`s to slug, oldest first, each with a status: applied (the role acked
        it), superseded (a later order replaced it) or pending."""
        orders = [m for m in self.msgs if m.get("to") == slug and m.get("kind") == "request"
                  and isinstance(m.get("order"), list)]
        out = []
        for i, m in enumerate(orders):
            status = ("applied" if self.acknowledged(m) else "superseded" if i < len(orders) - 1 else "pending")
            out.append({"id": m["id"], "ts": m["ts"], "to": slug, "order": list(m["order"]),
                        "note": m.get("note") or "", "status": status})
        return out

    def role_state(self, slug: str) -> dict | None:
        return self.states.get(slug)

    # a wait or a run of the role's own: its waiter is not waiting on anyone, and a peer in one is not stalled
    OWN_RUN_TARGETS = ("job:", "resv:", "lease:", "gh-run:", "az-build:", "pool:")

    def roles_named(self, text: str, but: str = "") -> list[str]:
        """The spec's role slugs named in free text as whole names (`looped-lens` is not named by `looped-lens-data`),
        in order of first mention; `but` is left out."""
        if self.spec is None or not text:
            return []
        hits = []
        for r in self.spec.roles:
            if r.slug == but:
                continue
            m = re.search(r"(?<![\w-])" + re.escape(r.slug) + r"(?![\w-])", text)
            if m:
                hits.append((m.start(), r.slug))
        return [s for _, s in sorted(hits)]

    def wait_holders(self, slug: str) -> list[str]:
        """The roles `slug`'s current wait names: its `blocked_on` role, then those its `holder` text names. [] when it is
        not waiting, or waits on a run of its own (a job, a reservation, a lease, CI)."""
        st = self.states.get(slug) or {}
        if st.get("state") != "waiting" or str(st.get("target") or "").startswith(self.OWN_RUN_TARGETS):
            return []
        out = []
        b = str(st.get("blocked_on") or "").split(":", 1)[0]
        if b and b != slug and (self.spec is None or self.spec.role(b) is not None):
            out.append(b)
        out += [r for r in self.roles_named(str(st.get("holder") or ""), but=slug) if r not in out]
        return out

    CHAIN_CLOCK_MAX_MIN = 120  # a peer that set itself a check this soon is moving; one set for tomorrow is not
    CHAIN_TIMED_MAX_MIN = 720  # ... unless the waiter timed its own wake to it (at most CHAIN_CLOCK_MAX_MIN after it)

    def _timed_to(self, target: str, due: str) -> bool:
        """Whether a waiter's `target` is a `time:` that ends with a peer's clock `due`, or at most CHAIN_CLOCK_MAX_MIN after."""
        kind, _, own = target.partition(":")
        if kind != "time" or own < due:
            return False
        try:
            a, b = (datetime.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S") for t in (due, own))
        except ValueError:
            return False
        return b - a <= datetime.timedelta(minutes=self.CHAIN_CLOCK_MAX_MIN)

    def wait_chain(self, slug: str, busy: frozenset | set = frozenset()) -> dict | None:
        """The first peer `slug` waits on (wait_holders) that is itself not moving: not active, and not waiting on a
        run of its own. {peer, peer_state, since} with `since` the later of the two state writes, else None (measured
        2026-12-15 to 12-18: 118 role-hours of waits on peers, 42 of them while the named peer was stalled itself).
        A peer waiting for a `time:` of its own wakes itself then: until it is due, when that is soon
        (CHAIN_CLOCK_MAX_MIN), it is moving, and after it `since` counts from the due time. Anything the peer wrote
        since its state counts as movement too. Measured 2026-12-18 and 12-19: the first two pages were both false, one
        a minute before the peer's own check, the other while the peer, woken by it, was sending its result.
        A later check of the peer (CHAIN_TIMED_MAX_MIN) is no stall either when the waiter's own `time:` ends with it or
        soon after: the wait was timed to that check, and both wake by themselves (false pages of 2026-12-22 and 12-26).
        `busy`: roles whose turn is known to run now; whatever their last state says, they are moving."""
        mine = self.states.get(slug) or {}
        for p in self.wait_holders(slug):
            ps = self.states.get(p) or {}
            if not ps or p in busy or ps.get("state") == "active" or (ps.get("state") == "waiting" and str(ps.get("target") or "").startswith(self.OWN_RUN_TARGETS)):
                continue
            moved = [str(mine.get("ts") or ""), str(ps.get("ts") or ""), self.last_by.get(p, "")]
            kind, _, due = str(ps.get("target") or "").partition(":")
            if ps.get("state") == "waiting" and kind == "time" and due:
                if iso() < due <= iso(utcnow() + datetime.timedelta(minutes=self.CHAIN_CLOCK_MAX_MIN)):
                    continue
                if iso() < due <= iso(utcnow() + datetime.timedelta(minutes=self.CHAIN_TIMED_MAX_MIN)) \
                        and self._timed_to(str(mine.get("target") or ""), due):
                    continue
                if due <= iso():
                    moved.append(due)
            return {"peer": p, "peer_state": ps, "since": max(moved)}
        return None

    def current_queue(self, slug: str) -> dict | None:
        """The role's latest declared queue version (proposal §D), or None. An ask the maintainer held to a time
        (`asks_held`, `queue --hold-ask`) is back among the open `asks` once that time has passed, so every reader
        (Needs you, the return and unraised-ask wakes, `next`) sees it open again without a write by the role. One the
        maintainer deferred with no time (`--hold-until maintainer`) never opens by itself: they come back to it."""
        q = self.queues.get(slug)
        held = (q or {}).get("asks_held")
        if not held:
            return q
        import ask_answers
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        due = [h for h in held if not ask_answers.held_by_maintainer(h) and str(h.get("until") or "") <= now]
        if not due:
            return q
        asks = list(q.get("asks") or [])
        asks += [h["ask"] for h in due if h.get("ask") and h["ask"] not in asks]
        return dict(q, asks=asks, asks_held=[h for h in held if h not in due] or None)

    def is_idle(self, slug: str) -> bool:
        """Idle = the role's latest queue version has no active item. A role that has
        never written a queue version is idle unless it holds a live claim."""
        q = self.queues.get(slug)
        if q is not None:
            return not q.get("active")
        return not self.active(slug)

    def item_done(self, item: str) -> dict | None:
        """The `done` that resolves a blocker on `item` (BLOCKER STALE, blocked_by), or None while it is open."""
        return self.done.get(self.key(item)) if item else None

    def passed_since(self, slug: str, item: str, since: str) -> bool:
        """True when `slug` passed on `item` at or after `since`: its answer to a peer that waits on the item."""
        key = self.key(item)
        return any(r["by"] == slug and r.get("kind") == "decline" and self.key(r.get("item", "")) == key
                   and r["ts"] >= since for r in self.releases)

    def blocked_by(self, slug: str) -> list[dict]:
        """Roles whose latest state waits on `slug` (state `blocked_on` = `<slug>[:item]`):
        [{role, item, since, holder, own}]. The blocker's `next` and the health quorum read this.
        An item the waiter itself holds is not the blocker's to schedule: the waiter waits on the blocker (an
        approval, a slot), not on its work. That entry has no item, and `own` names it (measured 2026-12-03: a peer
        recorded `<slug>:<its own claim>`, and the blocker's `next` asked it to schedule an item it would then be told
        to drop as TAKEN, while health woke it for not scheduling it).
        An entry is answered, and left out, once its item is done (what makes the waiter's blocker stale) or once `slug`
        has passed on it since the waiter recorded it: the rest is the waiter's to do (measured 2026-12-07: two parked
        peers' queues still named an item its role had finished, and health woke that role to schedule it)."""
        out = []

        def answered(b: str, since: str) -> bool:
            item = b.split(":", 1)[1] if ":" in b else ""
            return bool(item) and (self.item_done(item) is not None or self.passed_since(slug, item, since))

        def entry(r: str, b: str, since: str, holder: str) -> dict:
            item = b.split(":", 1)[1] if ":" in b else ""
            w = self.winner(self.key(item)) if item else None
            if w is not None and w.get("by") == r:
                return {"role": r, "item": "", "own": item, "since": since, "holder": holder}
            return {"role": r, "item": item, "own": "", "since": since, "holder": holder}
        for r, st in self.states.items():
            b = str(st.get("blocked_on") or "")
            if st.get("state") == "waiting" and b and b.split(":", 1)[0] == slug and r != slug and not answered(b, st["ts"]):
                out.append(entry(r, b, st["ts"], st.get("holder", "")))
        # next items a peer recorded as blocked on this role (`queue --blocked ITEM=<slug>:<item>`)
        for r, q in self.queues.items():
            if r == slug:
                continue
            for waiting_item, b in (q.get("next_blocked") or {}).items():
                b = str(b)
                # when this blocker was recorded, not the peer's latest queue write that only carried it on
                since = ((q.get("next_blocked_meta") or {}).get(waiting_item) or {}).get("since") or q.get("ts", "")
                if b.split(":", 1)[0] == slug and not answered(b, since):
                    out.append(entry(r, b, q.get("ts", ""), f"{r}'s {waiting_item} waits on it"))
        return out

    def held_unscheduled(self, slug: str) -> list[str]:
        """Live claims the role holds that its declared queue (active + next) omits."""
        q = self.queues.get(slug)
        if q is None:
            return []
        planned = {self.key(x) for x in [q.get("active") or ""] + list(q.get("next") or []) if x}
        return sorted(self.key(c["item"]) for c in self.active(slug) if self.key(c["item"]) not in planned)

    def freeze(self) -> dict | None:
        """The live freeze mode event, or None. A freeze is a mode with an explicit end, never mail:
        measured 2026-09-27, lanes kept honoring a freeze message for a day after it ended."""
        m = self.modes.get("freeze")
        return m if m is not None and m.get("state") == "on" else None

    def freeze_lifted(self) -> dict | None:
        """The freeze-off event when the freeze ended in the last 24 hours, else None."""
        m = self.modes.get("freeze")
        if m is None or m.get("state") != "off":
            return None
        import datetime as _dt
        try:
            ts = _dt.datetime.strptime(m["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
        except (KeyError, ValueError):
            return None
        return m if _dt.datetime.now(_dt.timezone.utc) - ts < _dt.timedelta(hours=24) else None

    def user_offline(self) -> dict | None:
        """The live user-offline mode event, or None when the maintainer is online."""
        m = self.modes.get("user-offline")
        return m if m is not None and m.get("state") == "on" else None

    def autonomous(self) -> dict | None:
        """The live user-offline event when it is at the level `autonomous`, else None. It says how the shoal runs, not
        what anybody may do: a grant signed `--while autonomous` reads it through its signature (grants.in_force)."""
        m = self.user_offline()
        return m if m is not None and m.get("level") == "autonomous" else None


# ---- rendering ---------------------------------------------------------------

def fmt_item(e: dict) -> str:
    verb = e.get("verb")
    return f"{e.get('item', '?')}{(':' + verb) if verb else ''}"


def short(s: str, n: int = 60) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[:n - 1] + "…"


def _hold_note(view: View, slug: str) -> str:
    """What the role's watcher on this host holds for a person at its session (ledger_watch.hold_note), or ''."""
    spec = view.spec
    try:
        from roles import is_local
        role = spec.role(slug) if spec is not None else None
        if role is None or not role.session or not is_local(role, spec):
            return ""
        from ledger_watch import hold_note
        return hold_note(view.ledger.sid, slug)
    except Exception:  # noqa: BLE001 - the status views never fail on a sidecar
        return ""


def ask_lines(q: dict, prefix: str = "", limit: int = 0) -> list[str]:
    """A role's asks as the role view and the status table show them: each open ask (the maintainer's to answer) and
    each held one with how it is held, by text (its first line when `limit` is given). A role in Needs you for its asks
    always shows what to answer, a question on screen or not (measured 2026-12-02: a role read Needs you with an ask
    recorded and not raised, and nothing on screen to answer)."""
    import ask_answers

    def text(x) -> str:
        return ask_answers.first_line(x, limit) if limit else " ".join(str(x or "").split())
    out = [f"{prefix}ask [{i} {ask_answers.ask_id(x)}]: {text(x)}" for i, x in enumerate((q or {}).get("asks") or [], 1)]
    out += [f"{prefix}{ask_answers.held_label(h)} [h{j} {ask_answers.ask_id(h.get('ask'))}]: {text(h.get('ask'))}"
            for j, h in enumerate((q or {}).get("asks_held") or [], 1)]
    return out


def render_role(view: View, slug: str, candidates: list[dict] | None = None,
                hb_age_min: float | None = None, n_msgs: int = 5) -> str:
    L = []
    role = view.spec.role(slug) if view.spec is not None else None
    if role is not None:
        L.append(f"role: {role.label}")
        try:
            import accounts
            pin = accounts.pin_of(role)
        except Exception:  # noqa: BLE001 - the role view never fails on host settings
            pin = ""
        if pin:
            L.append(f"provider: {role.ecosystem}, kept there by automatic balancing: {pin}"
                     + ("" if pin.startswith("[accounts]") else " (`handoff --ecosystem` changes it, `--no-pin` clears it)"))
    L += [f"{move_line(e)} ({e['ts']})" for e in view.moves if e.get("role") == slug]
    st = view.role_state(slug)
    if st:
        sub = f"/{st['sub']}" if st.get("sub") else ""
        holder = f" holder={short(st.get('holder', ''), 50)}" if st.get("holder") else ""
        rescan = f" rescan={st['rescan_utc']}" if st.get("rescan_utc") else ""
        if st.get("state") == "waiting" and st.get("rescan_utc") and st["rescan_utc"] < iso():
            rescan += " RESCAN EXPIRED"
        blk = f" blocked-on={st['blocked_on']}" if st.get("blocked_on") else ""
        L.append(f"state: {st.get('state')}{sub}{holder}{blk}{rescan} (at {st['ts']})")
        ch = view.wait_chain(slug)
        if ch:
            ps = ch["peer_state"]
            what = ps.get("holder") or ps.get("target") or ps.get("sub") or ""
            L.append(f"WAIT CHAIN: waits on {ch['peer']}, which is {ps.get('state')}"
                     + (f" ({short(str(what), 60)})" if what else "") + f" since {ps.get('ts', '?')}")
    else:
        L.append("state: (no state event yet)")
    if hb_age_min is not None:
        L.append(f"heartbeat: {hb_age_min:.0f}m ago (this host)")
    held = _hold_note(view, slug)
    if held:
        L.append(f"watcher: {held}")
    qv = view.current_queue(slug)
    if qv is not None:
        L.append(f"queue v{qv.get('version')}: active={qv.get('active') or '-'} next={','.join(qv.get('next') or []) or '-'}"
                 + (f" asks={len(qv['asks'])}" if qv.get("asks") else ""))
        L += ask_lines(qv)
    for request in view.unacked_to(slug):
        L.append(f"REQUEST NEEDS ACK {request['id']} from {request['by']}: "
                 f"reply with msg --re {request['id']} ({short(request.get('text', ''), 100)})")
    for h in view.held_unscheduled(slug):
        L.append(f"HELD-UNSCHEDULED {h}: claimed but in neither active nor next (schedule or release it)")
    for b in view.blocked_by(slug):
        L.append(f"BLOCKING {b['role']} on " + (b['item'] or (f"its own {b['own']}" if b.get('own') else '(unnamed item)'))
                 + f" since {b['since']}")
    act = view.active(slug)
    L.append("claims: " + (", ".join(fmt_item(c) + (" [CONTESTED: lost]" if c.get("contested") else "")
                                     + (f" base={c['base']}" if c.get("base") else "") for c in act) or "none"))
    q = view.queue(slug)
    if q:
        L.append(f"queue ({len(q)} offered):")
        for i, o in enumerate(q, 1):
            L.append(f"  {i}. {fmt_item(o)} prio={o.get('prio', DEFAULT_PRIO)} by={o['by']} to={o['to']}"
                     + (f" base={o['base']}" if o.get("base") else "")
                     + (f" — {short(o.get('note', ''), 70)}" if o.get("note") else "")
                     + f" [{o['id']}]")
    else:
        L.append("queue: empty")
    if candidates is not None:
        if candidates:
            L.append(f"board candidates (self-fill, top {len(candidates)}):")
            for i, c in enumerate(candidates, 1):
                L.append(f"  {i}. {c['item']} pos={c.get('pos')} — {short(c.get('title', ''), 70)}")
        else:
            L.append("board candidates: none eligible")
    ms = view.msgs_to(slug)[-n_msgs:]
    if ms:
        L.append(f"msgs (last {len(ms)}):")
        for m in ms:
            L.append(f"  {m['ts']} {m['by']}->{m['to']} [{m.get('kind', 'info')}] {short(m.get('text', ''), 90)} [{m['id']}]")
    dec = view.declined(slug)
    if dec:
        L.append("declined: " + "; ".join(f"{k} ({short(r.get('reason', ''), 40)}"
                                          + (f"; retry when {short(r.get('retry', ''), 30)}" if r.get("retry") else "") + ")"
                                          for k, r in dec.items()))
    ld = view.last_done(slug)
    if ld:
        L.append("last-done: " + "; ".join(f"{fmt_item(d)} {d['ts']}" + (f" {d['url']}" if d.get("url") else "") for d in ld))
    return "\n".join(L)


def render_all(view: View, spec, candidates_for=None, hb_ages: dict[str, float] | None = None) -> str:
    """The status table: one row per role."""
    n_next = queue_next_max(spec)
    grants_by_role: dict[str, int] = {}
    try:
        import grants as _g
        for g in _g.live_grants(view, spec):
            key = g.get("role") or "*"
            grants_by_role[key] = grants_by_role.get(key, 0) + 1
    except Exception:  # noqa: BLE001 - the status table never fails on grants
        grants_by_role = {}
    L = [f"# shoal {view.ledger.sid}: ledger view at {iso()}", ""]
    L.append(f"| role | fill | state | active | next (max {n_next}) | grants | last event |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for r in spec.roles:
        st = view.role_state(r.slug)
        state = "(none)"
        if st:
            state = st.get("state", "?") + (f"/{st['sub']}" if st.get("sub") else "")
            if st.get("holder"):
                state += f" ({short(st['holder'], 40)})"
            if st.get("state") == "waiting" and st.get("rescan_utc") and st["rescan_utc"] < iso():
                state += " RESCAN-EXPIRED"
        qv = view.current_queue(r.slug)
        if qv is not None:  # the role's declared queue is the truth when it exists
            act = qv.get("active") or "—"
            nxt = list(qv.get("next") or [])[:n_next]
        else:
            act = ", ".join(fmt_item(c) + (" CONTESTED" if c.get("contested") else "") for c in view.active(r.slug)) or "—"
            nxt = [fmt_item(o) for o in view.queue(r.slug)[:n_next]]
        held = view.held_unscheduled(r.slug)
        if held:
            act += f" (+held-unscheduled {', '.join(held)})"
        if len(nxt) < 3 and candidates_for is not None:
            for c in (candidates_for(r.slug) or [])[:3 - len(nxt)]:
                nxt.append(c["item"] + " (board)")
        fill = getattr(r, "fill", "assigned")
        last = view.last_by.get(r.slug, "never")
        if hb_ages and r.slug in hb_ages and hb_ages[r.slug] is not None:
            last += f" (hb {hb_ages[r.slug]:.0f}m)"
        if not r.session:
            pk = getattr(r, "parked", None) or {}
            state = "parked (no session)" + (f" since {pk['at']}" if pk.get("at") else "") + \
                (f": {pk['note']}" if pk.get("note") else "") + (f"; until {pk['until']}" if pk.get("until") else "")
        held_ = _hold_note(view, r.slug)
        if held_:
            state += f"; WATCHER {held_}"
        pin = (getattr(r, "provider_pin", None) or {}).get("provider")
        if pin:
            fill += f", pinned to {pin}"
        ng = grants_by_role.get(r.slug, 0) + grants_by_role.get("*", 0)
        L.append(f"| **{r.label}** | {fill} | {state} | {act} | {', '.join(nxt) or '—'} | {ng or '—'} | {last} |")
    asks = [x for r in spec.roles for x in ask_lines(view.current_queue(r.slug) or {}, f"  {r.slug} ", 120)]
    if asks:
        L.append("")
        L.append("asks (open ones are yours to answer; held ones wait for you or their time):")
        L += asks
    pool = [o for o in view.offers.values() if o["status"] == "open" and o["to"] == "*"]
    if pool:
        L.append("")
        L.append(f"pool offers (to=*): " + ", ".join(fmt_item(o) for o in pool))
    parks = [e for e in view.ledger.events() if e.get("type") == "system" and e.get("event") in PARK_EVENTS][-5:]
    if parks:
        L.append("")
        L.append("parked and unparked (last 5):")
        L += [f"- {e['ts']} {park_line(e)}" for e in parks]
    if view.moves:
        L.append("")
        L.append("moved between shoals:")
        L += [f"- {e['ts']} {move_line(e)}" for e in view.moves]
    to_user = [m for m in view.msgs if m.get("to") == "user"][-5:]
    if to_user:
        L.append("")
        L.append("msgs to user (last 5):")
        for m in to_user:
            L.append(f"- {m['ts']} {m['by']} [{m.get('kind', 'info')}] {short(m.get('text', ''), 100)}")
    if view.contested:
        L.append("")
        L.append("CONTESTED claims: " + "; ".join(f"{k}: {', '.join(c['by'] for c in cs)}" for k, cs in view.contested.items()))
    ignored = len(view.violations) + len(view.ledger.misplaced()) + len(view.ledger.malformed())
    if ignored:
        L.append("")
        L.append(f"permission violations ignored: {ignored} (see `shoal ledger-lint`)")
    return "\n".join(L)


PARK_EVENTS = ("role-parked", "role-unparked")


def park_line(e: dict) -> str:
    """One park or unpark as `show` and the ledger tail print it: the role, who or what did it, and why."""
    note = f": {short(str(e['note']), 120)}" if e.get("note") else ""
    if e.get("event") == "role-parked":
        return f"{e.get('role')} parked by {e.get('parked_by') or '?'}" + \
            (f" until {e['until']}" if e.get("until") else "") + note
    auto = {"until": " (its park's end came)", "offer": " (an offer to it landed)"}.get(str(e.get("cause") or ""), "")
    return f"{e.get('role')} unparked by {e.get('unparked_by') or '?'}{auto}{note}"


def move_line(e: dict) -> str:
    """One `role-moved` event as `show` and the digest print it: where the role went or came from, its last incarnation
    there and the matching event in the other shoal's ledger."""
    out = bool(e.get("to_shoal"))
    other, name = str(e.get("to_shoal") if out else e.get("from_shoal") or "?"), str(e.get("other_role") or e.get("role"))
    if e.get("renamed"):  # a move within one shoal (move-role --as): both events are in this ledger
        return (f"{e.get('role')} {'renamed' if out else 'renamed from'} {name}; last incarnation as {e.get('role') if out else name} "
                f"{e.get('tag') or '?'}" + (f", session {str(e['session'])[:12]}" if e.get("session") else ""))
    return (f"{e.get('role')} moved {'to' if out else 'here from'} shoal {other}"
            + (f" ({'as' if out else 'was'} {name})" if name != e.get("role") else "")
            + f"; last incarnation {'here' if out else 'there'} {e.get('tag') or '?'}"
            + (f", session {str(e['session'])[:12]}" if e.get("session") else "") + f"; event {e.get('other_event')} there")


# ---- lint --------------------------------------------------------------------

def lint(view: View) -> list[tuple[str, str]]:
    out = []
    for e, why in view.violations:
        out.append(("E1", f"{e['ts']} {e.get('by')} {e.get('type')} {e.get('item') or e.get('to', '')}: {why}"))
    for key, cs in view.contested.items():
        out.append(("E2", f"contested claim on {key}: {', '.join(c['by'] for c in cs)} (loser must release kind=lost-race)"))
    for m in view.ledger.malformed():
        out.append(("E5", f"{m['file']}.jsonl line {m['line']}: {m['why']}: not read"))
    for e in view.ledger.misplaced():
        out.append(("E3", f"{e['ts']} {e.get('type')} by {e.get('by')} lives in {e.get('_writer_file')}.jsonl "
                          "(one writer per file): not read"))
    for e in view.ledger.events():
        if e.get("type") == "release" and e.get("kind") not in RELEASE_KINDS:
            out.append(("W1", f"{e['ts']} release by {e.get('by')} kind={e.get('kind')!r} not in {RELEASE_KINDS}"))
        if e.get("type") == "msg" and e.get("kind", "info") not in MSG_KINDS:
            out.append(("W2", f"{e['ts']} msg by {e.get('by')} kind={e.get('kind')!r} not in {MSG_KINDS}"))
        if e.get("type") in ("offer", "claim") and not e.get("verb"):
            out.append(("W3", f"{e['ts']} {e['type']} {e.get('item')} without a verb (:fix/:review/...)"))
        if e.get("type") == "offer" and not e.get("base"):
            out.append(("W4", f"{e['ts']} offer {e.get('item')} to {e.get('to')} without a base (repo@sha)"))
    try:
        import grants as _g
        if view.spec is not None and _g.enabled(view.spec):
            for e in view.grant_events:
                if not _g.verify(e):
                    out.append(("E4", f"{e['ts']} grant {e.get('id')} [{e.get('role')}] does not verify "
                                      f"(unsigned, tampered, or no trusted signer here): ignored by every reader"))
    except Exception:  # noqa: BLE001 - lint must not fail on a grants import problem
        pass
    for o in view.offers.values():
        if o["status"] == "open":
            try:
                age_h = (utcnow() - parse_ts(o["ts"])).total_seconds() / 3600
            except Exception:
                continue
            if age_h > 72:
                out.append(("W5", f"offer {fmt_item(o)} to {o['to']} open {age_h:.0f}h (stale base? withdraw or re-offer)"))
    return out


# ---- telemetry bridge --------------------------------------------------------

def as_telemetry(ledger: Ledger, spec=None, since=None, until=None) -> list[dict]:
    """Ledger events reshaped into telemetry-schema events so shoal_report can
    fold them in with the local event log. `state` -> session_transition;
    everything else -> ledger_<type>."""
    eco = {r.slug: r.ecosystem for r in spec.roles} if spec is not None else {}
    sess = {r.slug: (r.session or r.slug) for r in spec.roles} if spec is not None else {}
    out = []
    for e in ledger.events():
        try:
            t = parse_ts(e["ts"])
        except Exception:
            continue
        if since and t < since:
            continue
        if until and t > until:
            continue
        by = e.get("by", "?")
        base = {"ts_utc": e["ts"], "shoal": ledger.sid, "session": e.get("session") or sess.get(by, by),
                "ecosystem": eco.get(by, "ledger"), "slug": by, "run": {}, "ledger_id": e.get("id", ""),
                "channel": "ledger"}
        if e["type"] == "state":
            ev = dict(base, type="session_transition", from_state="", to_state=e.get("state", ""),
                      to_sub=e.get("sub", ""), holder=e.get("holder", ""), target=e.get("target", ""),
                      monitor=e.get("monitor", ""),
                      rescan_min=e.get("rescan_min", ""), note=e.get("note", ""), via="ledger")
        else:
            ev = dict(base, type=f"ledger_{e['type']}")
            for k, v in e.items():
                if k.startswith("_") or k in ("ts", "by", "type", "id"):
                    continue
                ev[k] = v
        out.append(ev)
    return out

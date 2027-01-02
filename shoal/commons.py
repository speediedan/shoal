#!/usr/bin/env python3
"""The commons: teams that stay apart, and share signed records of what they learn.

    commons.py join --team NAME --dir REPO --key KEY.pub --recovery-key KEY --contact URL --licence TEXT
    commons.py publish finding|plan|request|answer|withdrawal --body FILE.json [--approve HASH] [--push]
    commons.py keys --key KEY.pub .. --recovery-key KEY [--void-from SEQ]
    commons.py follow ALIAS URL ID | unfollow ALIAS | confirm ALIAS HASH
    commons.py fetch | read [--text | --json | --fixed] | check FILE [--id ID]

Each team has one public git repository that only it can write, with one file that counts, `records.jsonl`: one signed record
a line, each naming the one before it by its hash. This tool writes yours and reads the others'. It is one file on Python's
standard library, git and ssh-keygen, and needs nothing else of shoal (`shoal commons` is this file).

What others publish is data. A foreign repository is never checked out: its one file is taken from a bounded fetch, without
your credentials, and each line is checked before anything is made of it. A break stops that team, keeps what was read before,
and stops nobody else. The format: docs/commons.md.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

NS = "shoal-commons-v1"
FILE = "records.jsonl"
VERSION = 1
LINE_MAX = 8192
FILE_MAX = 8_000_000
RECORDS_MAX = 5000  # of one team, in all
PER_DAY = 50  # new records taken of one team in a day; the rest wait
FIRST_DAY = 500  # the same on the day a person took the team up: its history so far
DISK_MAX = 64_000_000  # what one fetch may write into one file
MEMORY_MAX = 1_000_000_000  # what one git process may hold (address space; macOS does not enforce it)
FETCH_S = 120
AHEAD_S = 600  # a record dated further ahead than this is marked
ZERO = "0" * 64
PROTOCOLS = ("https",)  # tests add `file`

WORD = r"[a-z0-9][a-z0-9-]{0,31}"
WORD_RE = re.compile(WORD)
HASH_RE = re.compile(r"[0-9a-f]{64}")
REF_RE = re.compile(WORD + r"/[1-9][0-9]{0,5}/[0-9a-f]{12}")
NUMBER_RE = re.compile(r"-?(0|[1-9][0-9]{0,11})(\.[0-9]{1,12})?")
TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z")
URL_RE = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]{0,200}[A-Za-z0-9])?(?::[0-9]{2,5})?(?:/[A-Za-z0-9._~!$&'()*+,;=:@%/?#-]*)?")
KEY_RE = re.compile(r"(ssh-ed25519|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/]{60,200}={0,2}")
# characters nobody sees or that change what is seen: controls, direction marks, zero-width and private ones, variation
# selectors, tags. Written out, not asked of Python's Unicode tables, which differ between versions
HIDDEN_RE = re.compile("[\x00-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f"
                       "\u3164\ud800-\uf8ff\ufe00-\ufe0f\ufeff\uffa0\ufff0-\uffff\U000e0000-\U0010ffff]")


class Refused(Exception):
    """Something this tool will not do or take; the text says what and why."""


class Break(Exception):
    """A line after which nothing of its team can be trusted to be in order."""


# ---- fields ------------------------------------------------------------------

def _text(limit):
    def f(v):
        if not isinstance(v, str) or not v.strip():
            return "is no text"
        if len(v) > limit:
            return f"has {len(v)} characters, {limit} at most"
        return "has a hidden or control character" if HIDDEN_RE.search(v) else ""
    return f


def _like(rx, what, limit=300):
    return lambda v: "" if isinstance(v, str) and len(v) <= limit and rx.fullmatch(v) else f"is no {what}"


def _one_of(*words):
    return lambda v: "" if isinstance(v, str) and v in words else f"is none of {', '.join(words)}"


def _count(v):
    return "" if type(v) is int and 1 <= v <= 10**12 else "is no whole number from 1"


def _time(v):
    return "" if parse_time(v) is not None else "is no time (2027-01-31T12:00:00Z)"


def _rows(v):
    if not isinstance(v, dict) or not {"sha256"} <= set(v) <= {"sha256", "url"}:
        return "needs `sha256`, and may have `url`"
    return _like(HASH_RE, "SHA-256")(v["sha256"]) or ("" if "url" not in v else _like(URL_RE, "https address")(v["url"]))


def _keys(most):
    def f(v):
        if not isinstance(v, list) or not 1 <= len(v) <= most or not all(isinstance(k, str) for k in v) or len(set(v)) != len(v):
            return f"needs 1 to {most} different keys"
        return "" if all(KEY_RE.fullmatch(k) for k in v) else "takes ssh-ed25519 keys only, `<type> <key>` with no comment"
    return f


URL, REF, NUMBER, WORDS = _like(URL_RE, "https address"), _like(REF_RE, "reference (<team>/<seq>/<12 digits>)"), \
    _like(NUMBER_RE, "number written as text (\"0.25\")"), _like(WORD_RE, "short word (a-z, 0-9, -)")
# {kind: {field: (check, needed)}}
BODIES = {
    "finding": {"topic": (WORDS, 1), "question": (_text(300), 1), "method": (_text(600), 1), "set": (_text(200), 1), "n": (_count, 1),
                "control": (_text(300), 1), "metric": (_text(80), 1), "value": (NUMBER, 1), "low": (NUMBER, 0), "high": (NUMBER, 0),
                "bar": (NUMBER, 1), "verdict": (_one_of("failed", "passed", "unclear"), 1), "limits": (_text(300), 1),
                "reopen": (_text(300), 1), "rows": (_rows, 1), "code": (URL, 0), "repeats": (REF, 0)},
    "plan": {"topic": (WORDS, 1), "question": (_text(300), 1), "method": (_text(300), 1), "until": (_time, 1)},
    "request": {"topic": (WORDS, 1), "want": (_one_of("repeat", "compute", "explain"), 1), "about": (REF, 0),
                "text": (_text(600), 1), "until": (_time, 1)},
    "answer": {"re": (REF, 1), "reply": (_one_of("yes", "no", "partly"), 1), "text": (_text(600), 1), "finding": (REF, 0),
               "url": (URL, 0)},
    "withdrawal": {"re": (REF, 1), "why": (_one_of("wrong", "replaced", "not-ours-to-share"), 1), "text": (_text(300), 1),
                   "by": (REF, 0)},
    "team": {"name": (WORDS, 1), "contact": (URL, 1), "licence": (_text(80), 1), "keys": (_keys(4), 1), "recovery": (_keys(2), 1),
             "void_from": (_count, 0)},
}
CONTENT = tuple(k for k in BODIES if k != "team")
# the fields that hold no words of the writer's choice, and so may go further than the reader
FIXED = ("n", "value", "low", "high", "bar", "verdict", "want", "reply", "why", "until")
PLAN_DAYS = 14


def parse_time(v) -> datetime.datetime | None:
    if not isinstance(v, str) or not TIME_RE.fullmatch(v):
        return None
    try:
        return datetime.datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(t: datetime.datetime | None = None) -> str:
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def body_fault(kind: str, body, at: str = "") -> str:
    """Why a body is no good record of its kind, "" when it is."""
    want = BODIES.get(kind)
    if want is None:
        return f"the kind {str(kind)[:40]!r} is not known here"
    if not isinstance(body, dict):
        return "the body is no object"
    for k in body:
        if k not in want:
            return f"{kind} has no field {str(k)[:40]!r}"
    for k, (check, needed) in want.items():
        if k not in body:
            if needed:
                return f"{kind} needs `{k}`"
            continue
        why = check(body[k])
        if why:
            return f"`{k}` {why}"
    if kind == "plan" and at:
        a, b = parse_time(at), parse_time(body["until"])
        if a and b and not a < b <= a + datetime.timedelta(days=PLAN_DAYS):
            return f"`until` is not within {PLAN_DAYS} days after the plan"
    return ""


# ---- one record, one form ----------------------------------------------------

def canonical(rec: dict) -> bytes:
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def _no_fraction(text):
    raise ValueError(f"{text[:20]}: a number with a fraction is written as text")


def parse(line: bytes) -> dict:
    """The record of one line, or Break: anything but the one way to write it."""
    if len(line) > LINE_MAX:
        raise Break(f"a line of {len(line)} bytes, {LINE_MAX} at most")
    try:
        rec = json.loads(line.decode("utf-8"), parse_float=_no_fraction, parse_constant=_no_fraction)
        same = isinstance(rec, dict) and canonical(rec) == line
    except (ValueError, RecursionError) as exc:
        raise Break(f"no record: {str(exc)[:80]}") from None
    if not same:
        raise Break("not written in the one form a record has (keys sorted, no spaces, each key once)")
    if set(rec) != {"at", "body", "kind", "prev", "seq", "sig", "team", "v"}:
        raise Break("a field of the record is missing or unknown")
    if type(rec["v"]) is not int or type(rec["seq"]) is not int or not all(isinstance(rec[k], str) for k in ("at", "kind", "prev", "sig", "team")):
        raise Break("a field of the record has another type")
    if parse_time(rec["at"]) is None:
        raise Break("`at` is no time")
    return rec


# ---- signatures --------------------------------------------------------------

def _keygen(*argv: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
    kg = shutil.which("ssh-keygen")
    if not kg:
        raise Refused("ssh-keygen is not on the PATH")
    return subprocess.run([kg, *argv], input=stdin, capture_output=True, timeout=60)


def sign(data: bytes, key: str) -> str:
    """The signature over `data` as one line of base64."""
    key = os.path.expanduser(key)
    if not os.path.isfile(key):
        raise Refused(f"no key at {key}")
    with tempfile.TemporaryDirectory() as td:
        msg = os.path.join(td, "record")
        with open(msg, "wb") as fh:
            fh.write(data)
        # its questions (a passphrase, a touch) go to the terminal of whoever signs
        r = subprocess.run([shutil.which("ssh-keygen") or "ssh-keygen", "-Y", "sign", "-f", key, "-n", NS, msg],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if r.returncode != 0:
            raise Refused(f"signing with {key} failed: {r.stderr.strip()[:200]}")
        with open(msg + ".sig") as fh:
            return "".join(ln.strip() for ln in fh if not ln.startswith("-----"))


def signed_by(data: bytes, sig: str, keys: list[str]) -> bool:
    """Whether one of `keys` made this signature over `data` for this use."""
    try:
        if base64.b64encode(base64.b64decode(sig, validate=True)).decode() != sig or not 100 < len(sig) < 2000:
            return False
    except ValueError:
        return False
    armor = "\n".join(["-----BEGIN SSH SIGNATURE-----", *(sig[i:i + 70] for i in range(0, len(sig), 70)),
                       "-----END SSH SIGNATURE-----", ""])
    with tempfile.TemporaryDirectory() as td:
        sf, af = os.path.join(td, "sig"), os.path.join(td, "signers")
        with open(sf, "w") as fh:
            fh.write(armor)
        with open(af, "w") as fh:
            fh.write("".join(f'team namespaces="{NS}" {k}\n' for k in keys))
        return _keygen("-Y", "verify", "-f", af, "-I", "team", "-n", NS, "-s", sf, stdin=data).returncode == 0


def public_key(path: str) -> str:
    """`<type> <key>` of a key file, public or private."""
    path = os.path.expanduser(path)
    pub = path if path.endswith(".pub") else path + ".pub"
    try:
        with open(pub) as fh:
            key = " ".join(fh.read().split()[:2])
    except OSError as exc:
        raise Refused(f"cannot read the public key {pub}: {exc.strerror}") from None
    if not KEY_RE.fullmatch(key):
        raise Refused(f"{pub}: ssh-ed25519 keys only, plain or on a token (ssh-keygen -t ed25519)")
    return key


# ---- a team's chain ----------------------------------------------------------

class Chain:
    """A team's records, fed line by line. A line that `feed` raises Break for is not taken, and nothing after it may be."""

    def __init__(self, tid: str = "", confirmed: tuple = (), mine: bool = False):
        self.id, self.confirmed, self.mine = tid, set(confirmed), mine  # `mine`: nobody has to ask about new recovery keys
        self.name, self.keys, self.recovery = "", [], []
        self.lines: list[bytes] = []
        self.records: list[dict] = []  # each with _hash, _fault (left out: why), _marks, _void
        self.head, self.size = ZERO, 0

    def feed(self, line: bytes, verify: bool = True, clock: datetime.datetime | None = None) -> dict:
        rec = parse(line)
        seq = len(self.records) + 1
        if rec["seq"] != seq:
            raise Break(f"record {rec['seq']} stands where {seq} belongs")
        if rec["prev"] != self.head:
            raise Break(f"record {seq} does not follow the one before it")
        if seq > RECORDS_MAX:
            raise Break(f"more than {RECORDS_MAX} records")
        h, first = digest(line), seq == 1
        fault = body_fault(rec["kind"], rec["body"], rec["at"]) if rec["v"] == VERSION else f"format version {rec['v']}"
        if first:
            if self.id and h != self.id:
                raise Break(f"its first record is {h[:12]}, not the {self.id[:12]} this team is known by")
            if rec["kind"] != "team" or fault:
                raise Break(f"the first record names the team and its keys; this one: {fault or rec['kind']}")
        elif rec["team"] != self.name:
            raise Break(f"record {seq} speaks for {rec['team'][:32]!r}")
        if rec["kind"] == "team":
            if fault:
                raise Break(f"record {seq} changes the keys and is no good: {fault}")
            if rec["body"]["name"] != rec["team"] or (not first and rec["body"]["name"] != self.name):
                raise Break(f"record {seq} changes the name of the team")
            if rec["body"].get("void_from", 2) not in range(2, max(seq, 3)):
                raise Break(f"record {seq}: `void_from` names no record between the first and this one")
        if verify:
            by = rec["body"]["recovery"] if first else self.recovery if rec["kind"] == "team" else self.keys
            if not signed_by(canonical({k: v for k, v in rec.items() if k != "sig"}), rec["sig"], by):
                raise Break(f"record {seq} is not signed with " + ("a recovery key" if rec["kind"] == "team" else "a key")
                            + " of the team that holds here")
        if rec["kind"] == "team":
            if not (first or self.mine or h in self.confirmed) and sorted(rec["body"]["recovery"]) != sorted(self.recovery):
                raise Held(seq, h, self.recovery, rec["body"]["recovery"])
            for r in self.records[rec["body"].get("void_from", seq) - 1:]:
                if r["kind"] != "team":
                    r["_void"] = True
            self.name, self.keys, self.recovery = rec["team"], rec["body"]["keys"], rec["body"]["recovery"]
        marks = []
        if self.records and rec["at"] < self.records[-1]["at"]:
            marks.append("dated before the one before it")
        if parse_time(rec["at"]) > (clock or now()) + datetime.timedelta(seconds=AHEAD_S):
            marks.append("dated ahead")
        rec.update(_hash=h, _fault=fault, _marks=marks, _void=False)
        self.id = self.id or h
        self.records.append(rec)
        self.lines.append(line)
        self.head, self.size = h, self.size + len(line) + 1
        return rec


class Held(Break):
    """New recovery keys: a person asks the team by another way before they count."""

    def __init__(self, seq, h, old, new):
        super().__init__(f"record {seq} ({h[:12]}) changes the RECOVERY keys. Ask the team by another way (not their repository), "
                         f"then `confirm <alias> {h[:12]}`. Old: {'; '.join(k[-16:] for k in old)}. New: {'; '.join(k[-16:] for k in new)}")
        self.hash = h


def split(data: bytes) -> list[bytes]:
    """The whole lines of a file; Break when it is too big or ends inside one."""
    if len(data) > FILE_MAX:
        raise Break(f"a file of {len(data)} bytes, {FILE_MAX} at most")
    if data and not data.endswith(b"\n"):
        raise Break("the file ends inside a line")
    return data.split(b"\n")[:-1]


def ref_of(rec: dict) -> str:
    return f"{rec['team']}/{rec['seq']}/{rec['_hash'][:12]}"


# ---- local files -------------------------------------------------------------

def home() -> str:
    return os.path.expanduser(os.environ.get("COMMONS_HOME") or "~/.local/share/commons")


def load(name: str, default):
    try:
        with open(os.path.join(home(), name)) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except ValueError as exc:
        raise Refused(f"{os.path.join(home(), name)} does not read: {exc}") from None


def save(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def save_json(name: str, v) -> None:
    save(os.path.join(home(), name), (json.dumps(v, indent=2, sort_keys=True) + "\n").encode())


@contextlib.contextmanager
def locked():
    """One writer at a time over this tool's files."""
    import fcntl
    os.makedirs(home(), mode=0o700, exist_ok=True)
    with open(os.path.join(home(), ".lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def settings() -> dict:
    """settings.json: {"plans": false, "topics": [..]}, all optional."""
    d = load("settings.json", {})
    return d if isinstance(d, dict) else {}


# ---- fetching ----------------------------------------------------------------

def _limits():
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (DISK_MAX, DISK_MAX))
    resource.setrlimit(resource.RLIMIT_CPU, (FETCH_S, FETCH_S))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with contextlib.suppress(ValueError, OSError):  # a server that never stops answering is held in memory by git
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_MAX, MEMORY_MAX))


def _git(repo: str, *argv: str, timeout: float = 30) -> bytes:
    """git over a scratch repository with nothing of this user's: no settings, credentials, hooks or prompts."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": repo, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "SSH_ASKPASS": "true", "LC_ALL": "C",
           **{k: v for k, v in os.environ.items() if k.lower() in ("https_proxy", "no_proxy", "ssl_cert_file", "ssl_cert_dir")}}
    conf = ["protocol.allow=never", *(f"protocol.{p}.allow=always" for p in PROTOCOLS), "credential.helper=", "http.followRedirects=false",
            f"core.hooksPath={os.devnull}", "fetch.fsckObjects=true", "core.bigFileThreshold=8m", "gc.auto=0", "submodule.recurse=false",
            "pack.threads=1", "fetch.writeCommitGraph=false"]
    with tempfile.TemporaryFile() as said:  # a server's messages come this way too: a file ends at DISK_MAX, a pipe never
        p = subprocess.Popen(["git", "--git-dir", repo, *(x for c in conf for x in ("-c", c)), *argv], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=said, env=env, start_new_session=True, preexec_fn=_limits)
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Refused(f"no end after {timeout:.0f} s") from None
        finally:  # its helpers too, whatever happened
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
        if p.returncode != 0:
            said.seek(max(0, said.seek(0, os.SEEK_END) - 1000))
            why = HIDDEN_RE.sub(" ", said.read().decode("utf-8", "replace")).strip()
            raise Refused(why[-200:] or f"git ended with {p.returncode} (too big, or too long)")
    return out


def check_url(url: str) -> str:
    """Why an address is none to fetch from."""
    if "file" in PROTOCOLS and url.startswith("file:///"):
        return ""
    return "" if URL_RE.fullmatch(url) and len(url) <= 300 and "@" not in url.split("/", 3)[2] else "an https address with no user in it, please"


def fetch(url: str) -> bytes:
    """`records.jsonl` of the newest commit at `url`. Nothing is checked out, and nothing but this file is looked at."""
    why = check_url(url)
    if why:
        raise Refused(why)
    with tempfile.TemporaryDirectory(prefix="commons-") as td:
        repo = os.path.join(td, "r.git")
        subprocess.run(["git", "init", "-q", "--bare", "--template=", repo], check=True, capture_output=True,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": td, "GIT_CONFIG_NOSYSTEM": "1"})
        _git(repo, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--end-of-options",
             url, "+HEAD:refs/heads/theirs", timeout=FETCH_S)
        row = _git(repo, "ls-tree", "-l", "refs/heads/theirs", "--", FILE).decode("utf-8", "replace").split()
        if len(row) < 5:
            raise Refused(f"no {FILE} there")
        if row[0] != "100644" or row[1] != "blob":
            raise Refused(f"{FILE} is no plain file there")
        if not row[3].isdigit() or int(row[3]) > FILE_MAX:
            raise Refused(f"{FILE} has {row[3]} bytes, {FILE_MAX} at most")
        return _git(repo, "cat-file", "blob", row[2])


# ---- reading others ----------------------------------------------------------

def _copy(alias: str) -> str:
    return os.path.join(home(), "seen", alias, FILE)


def own_copy(alias: str, team: dict) -> Chain:
    """What this reader has taken of a team so far. Its signatures were checked when it was taken."""
    ch = Chain(team["id"], tuple(team.get("confirmed") or ()))
    try:
        with open(_copy(alias), "rb") as fh:
            for line in split(fh.read()):
                ch.feed(line, verify=False)
    except FileNotFoundError:
        pass
    except Break as exc:
        raise Refused(f"this reader's own copy of {alias} is damaged ({exc}); `unfollow` and `follow` it again") from None
    return ch


def take(alias: str, team: dict, data: bytes) -> dict:
    """Judge a team's file against this reader's copy and take what is new and good. Returns the team's new state."""
    st = dict(team.get("state") or {}, status="ok", why="", waiting=0)
    seen = dict(st.get("first_seen") or {})
    ch = own_copy(alias, team)
    had, today = len(ch.lines), iso()[:10]
    spent = sum(1 for t in seen.values() if t[:10] == today)
    most = FIRST_DAY if str(team.get("since", ""))[:10] == today else PER_DAY
    try:
        lines = split(data)
        for i, mine in enumerate(ch.lines):
            if i >= len(lines) or lines[i] != mine:
                raise Rewritten(f"record {i + 1} is " + ("gone" if i >= len(lines) else "another one now") + ": this reader keeps the one it saw first")
        for line in lines[had:]:
            if spent >= most:
                st.update(waiting=len(lines) - len(ch.lines))
                break
            ch.feed(line)
            seen[str(len(ch.records))] = iso()
            spent += 1
    except Rewritten as exc:
        st.update(status="rewritten", why=str(exc))
    except Held as exc:
        st.update(status="held", why=str(exc), held=exc.hash)
    except Break as exc:
        st.update(status="stopped", why=str(exc))
    if st["status"] != "ok":
        st["last_break"] = {"at": iso(), "why": st["why"][:200]}  # stays when the team goes on
    if len(ch.lines) > had:
        save(_copy(alias), b"".join(ln + b"\n" for ln in ch.lines))
    st.update(first_seen=seen, records=len(ch.records), head=ch.head, name=ch.name)
    return st


class Rewritten(Break):
    """A record this reader has is gone from the team's file, or is another one there."""


def rows(teams: dict, chains: dict[str, Chain], topics: list[str]) -> list[dict]:
    """One row a content record of every team, with what other records say about it."""
    by_hash: dict = {}
    for a, ch in chains.items():
        for r in ch.records:
            if not r["_fault"]:
                by_hash[r["_hash"][:12]] = None if r["_hash"][:12] in by_hash else (a, r)  # two records for one reference: neither
    gone, shown = set(), {}
    for a, ch in chains.items():
        for r in ch.records:
            if r["_fault"] or r["_void"]:
                continue
            about = by_hash.get(str(r["body"].get("re", "")).rsplit("/", 1)[-1])
            if about and about[0] == a:  # only a team's own word takes its record back, or shows its rows
                if r["kind"] == "withdrawal" and about[1]["seq"] < r["seq"]:
                    gone.add(about[1]["_hash"])
                elif r["kind"] == "answer" and r["body"].get("url"):
                    shown[about[1]["_hash"]] = r["body"]["url"]
    good = lambda r: not r["_void"] and r["_hash"] not in gone  # noqa: E731
    conf: dict[str, set] = {}
    for a, ch in chains.items():
        for r in ch.records:
            if r["kind"] != "finding" or r["_fault"] or not good(r) or "repeats" not in r["body"]:
                continue
            at = by_hash.get(r["body"]["repeats"].rsplit("/", 1)[-1])
            if at and at[0] != a and at[1]["kind"] == "finding" and good(at[1]) and at[1]["body"]["verdict"] == r["body"]["verdict"]:
                conf.setdefault(at[1]["_hash"], set()).add(a)
    out = []
    for a, ch in chains.items():
        st = teams[a].get("state") or {}
        for r in ch.records:
            if r["kind"] == "team":
                continue
            b = r["body"] if not r["_fault"] else {}
            topic = b.get("topic", "")
            out.append({"team": a, "id": ch.id[:12], "fetched": st.get("fetched", ""), "status": st.get("status", "new"), "seq": r["seq"],
                        "ref": f"{a}/{r['seq']}/{r['_hash'][:12]}", "kind": r["kind"] if r["kind"] in CONTENT else "other",
                        "topic": topic if topic in topics else "other" if topic else "",
                        **{k: b[k] for k in FIXED if k in b}, "confirmed_by": sorted(conf.get(r["_hash"], ())),
                        "rows_shown": bool((b.get("rows") or {}).get("url") or shown.get(r["_hash"])),
                        "state": "left out" if r["_fault"] else "void" if r["_void"] else "withdrawn" if r["_hash"] in gone else "stands",
                        "first_seen": (st.get("first_seen") or {}).get(str(r["seq"]), ""), "marked": bool(r["_marks"]),
                        "_rec": r, "_rows_url": (b.get("rows") or {}).get("url") or shown.get(r["_hash"], "")})
    return out


def fixed(row: dict) -> dict:
    """A row with nothing of the writer's own words in it: no text, no address, no topic but the reader's own."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


# ---- the gate outwards -------------------------------------------------------

SLIPS = "the check for paths, hosts, keys and your private words finds slips only."

LEAKS = (
    ("a path of a machine", re.compile(r"(?:^|[\s\"'(=:`])(?:/(?:home|users|mnt|root|tmp|var|etc|opt|srv|data|media|scratch|private|workspace)/|~/|[a-z]:\\)", re.I)),
    ("the name of a private host", re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:local|lan|internal|intranet|corp|home|ts\.net)\b|\blocalhost\b", re.I)),
    ("the address of a host", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])|\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b", re.I)),
    ("a mail address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("something like a key", re.compile(r"\b(?:sk-|gh[pousr]_|github_pat_|glpat-|xox[a-z]-|hf_|AKIA|AIza|ya29\.)[\w-]{8,}|BEGIN [A-Z ]*KEY|ssh-(?:ed25519|rsa) "
                                        r"|\b(?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*\S", re.I)),
    ("a long run of letters and digits", re.compile(r"(?<![\w/+-])(?=[\w+/-]*\d)(?=[\w+/-]*[a-z])[\w+/-]{32,}", re.I)),
)


def private_words(st: dict | None = None) -> list[tuple[str, re.Pattern]]:
    """What never leaves, each as (how to name it, what finds it): `private` in settings.json, the lines of the files
    `private_files` names there, and this machine's and this user's names. A word counts however short it is, whole and
    without regard to case; `re:<pattern>` is a pattern. Whatever does not read stops everything that goes out."""
    import getpass
    import socket
    st, said = settings() if st is None else st, []
    for k in ("private", "private_files"):
        v = st.get(k) or []
        v = [v] if isinstance(v, str) else v
        if not isinstance(v, list) or not all(isinstance(w, str) for w in v):
            raise Refused(f"`{k}` in {os.path.join(home(), 'settings.json')} is no list of texts, so nothing goes out")
        said.append(v)
    words = list(said[0])
    for f in said[1]:
        try:
            with open(os.path.expanduser(f), encoding="utf-8-sig") as fh:
                words += [ln for ln in fh if not ln.startswith("#")]
        except (OSError, ValueError) as exc:
            raise Refused(f"cannot read the private words in {f}, so nothing goes out: {exc}") from None
    for name in (getpass.getuser, lambda: socket.gethostname().split(".")[0]):
        with contextlib.suppress(Exception):
            words += [w for w in [name()] if len(w) >= 3]  # not what the person chose: a user `a` would stop every text
    out = {}
    for w in filter(None, (w.strip() for w in words)):
        if w[:3].lower() != "re:":
            out[f"private word {w.lower()!r}"] = re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", re.I)
            continue
        try:
            rx = re.compile(w[3:].strip(), re.I)
        except (re.error, RecursionError, OverflowError) as exc:
            raise Refused(f"the private pattern {w!r} does not read, so nothing goes out: {exc}") from None
        if rx.search(""):
            raise Refused(f"the private pattern {w!r} finds something in every text, so nothing goes out")
        out[f"private pattern {w!r}"] = rx
    return sorted(out.items())


def _strings(v, where=""):
    if isinstance(v, str):
        yield where, v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield from _strings(x, f"{where}.{k}" if where else k)


def leaks(body: dict) -> list[str]:
    """What in a body says more about its writer than about the work, as `<field>: <what>`. It finds slips, not intent."""
    words, out = private_words(), []
    for where, text in _strings(body):
        if where in ("rows.sha256", "re", "by", "about", "finding", "repeats"):
            continue  # hashes and references
        address = where in ("url", "code", "contact", "rows.url")
        for what, rx in LEAKS:
            m = rx.search(text)
            if m and not (address and what.startswith(("a path", "a long run"))):  # a commit in an address is one
                out.append(f"`{where}` has {what}: {m.group().strip()[:40]!r}")
        for what, rx in words:
            m = rx.search(text)
            if m:
                out.append(f"`{where}` has the {what}" + (f": {m.group()[:40]!r}" if "pattern" in what[:16] else ""))
    return out


def unattended(key: str) -> str:
    """Why this key can sign with nobody there, "" when it takes a person (a passphrase, or a touch on a token)."""
    pub = public_key(key)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if shutil.which("ssh-add") and pub.split()[1] in subprocess.run(["ssh-add", "-L"], capture_output=True, text=True, timeout=10).stdout:
            return "is loaded in ssh-agent"
    if pub.startswith("sk-"):
        return ""
    return "opens without a passphrase" if _keygen("-y", "-P", "", "-f", os.path.expanduser(key)).returncode == 0 else ""


# ---- writing one's own -------------------------------------------------------

def own() -> dict:
    d = load("own.json", None)
    if not d:
        raise Refused("this team has not joined yet (`join`)")
    return d


def own_chain(d: dict) -> Chain:
    """The own file, checked whole: a fault in it is found here, not by everybody else."""
    try:
        with open(os.path.join(d["dir"], FILE), "rb") as fh:
            ch = Chain(d["id"], mine=True)
            for line in split(fh.read()):
                ch.feed(line)
            return ch
    except OSError as exc:
        raise Refused(f"cannot read {os.path.join(d['dir'], FILE)}: {exc.strerror}") from None
    except Break as exc:
        raise Refused(f"your own file is broken, and every reader would stop there: {exc}") from None


def make(ch: Chain, kind: str, body: dict, key: str, team: str = "") -> bytes:
    at = iso()
    why = body_fault(kind, body, at)
    if why:
        raise Refused(why)
    rec = {"at": at, "body": body, "kind": kind, "prev": ch.head, "seq": len(ch.records) + 1, "team": team or ch.name, "v": VERSION}
    line = canonical(dict(rec, sig=sign(canonical(rec), key)))
    try:
        ch.feed(line)
    except Break as exc:
        raise Refused(f"readers would refuse this record: {exc}") from None
    return line


def _cell(v) -> str:
    """A text as one cell of a Markdown table that shows the same characters."""
    return re.sub(r"([\\|`*_\[\]<>&~#!$])", r"\\\1", str(v))


def table(ch: Chain) -> str:
    """FINDINGS.md: every finding on one line, for people with no tool."""
    withdrawn = {str(r["body"].get("re", "")).rsplit("/", 1)[-1] for r in ch.records if r["kind"] == "withdrawal" and not r["_void"] and not r["_fault"]}
    out = [f"# Findings of {ch.name}", "", f"Written from `{FILE}`, which is signed and counts. This table is for reading. Team id: `{ch.id}`.", "",
           "| # | Tested | On what set | n | Result | Bar | Verdict | What it does not show | What would reopen it | Rows |",
           "| ---: | --- | --- | ---: | --- | --- | --- | --- | --- | --- |"]
    for r in ch.records:
        if r["kind"] != "finding" or r["_fault"]:
            continue
        b = r["body"]
        span = f" ({b.get('low', '?')} to {b.get('high', '?')})" if "low" in b or "high" in b else ""
        state = " (void)" if r["_void"] else " (withdrawn)" if r["_hash"][:12] in withdrawn else ""
        link = f"[shown]({b['rows']['url'].replace('(', '%28').replace(')', '%29').replace('|', '%7C')})" if "url" in b["rows"] else "not shown"
        out.append("| " + " | ".join([str(r["seq"]), _cell(f"{b['question']} {b['method']}"), _cell(b["set"]), str(b["n"]),
                                      _cell(f"{b['metric']}: {b['value']}{span}"), b["bar"], b["verdict"] + state, _cell(b["limits"]),
                                      _cell(b["reopen"]), f"{link}, `{b['rows']['sha256'][:12]}`"]) + " |")
    return "\n".join(out) + "\n"


ELSEWHERE = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX")


def _own_git(d: dict, *argv: str, env: dict | None = None, timeout: float = 60) -> str:
    """git in the team's own clone, with this user's settings (a push needs their credentials). Inside a git hook the environment
    names another repository, which would win over `-C`."""
    env = {k: v for k, v in (os.environ if env is None else env).items() if k not in ELSEWHERE}
    try:
        r = subprocess.run(["git", "-C", d["dir"], *argv], capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Refused(f"git {argv[0]}: no end after {timeout:.0f} s") from None
    if r.returncode != 0:
        raise Refused(f"git {argv[0]}: {(r.stderr or r.stdout).strip()[-200:]}")
    return r.stdout


def who(team: str) -> str:
    return f"{team} <{team}@users.noreply.invalid>"  # a public commit names the team, and nobody's name, address or time zone


def not_ours(d: dict, team: str, sha: str) -> str:
    """Why a commit is none that this tool made, "" when it is one: it holds nothing but the two files and the team's name."""
    raw = _own_git(d, "cat-file", "commit", sha)
    me = re.escape(who(team))
    if not re.fullmatch(r"tree [0-9a-f]+\n(parent [0-9a-f]+\n)?" rf"author {me} [0-9]+ \+0000\ncommitter {me} [0-9]+ \+0000\n\n"
                        rf"{re.escape(team)}: (first record|keys|({'|'.join(CONTENT)}) [0-9]+)\n", raw):
        return "was not made by this tool"
    files = _own_git(d, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", sha).split("\0")
    other = [f for f in files if f and f not in (FILE, "FINDINGS.md")]
    return f"has {other[0]!r}" if other else ""


def outward(d: dict, team: str) -> tuple[str, str]:
    """(address, branch) a push goes to, after a look at all it would send. A push sends every commit the other side does not
    have, so one made by hand in this clone would go out with the record, name and mail address included."""
    urls = _own_git(d, "remote", "get-url", "--push", "--all", "origin").split()
    if len(urls) != 1:
        raise Refused(f"`origin` has {len(urls)} addresses to push to; one, please")
    branch = _own_git(d, "symbolic-ref", "--short", "HEAD").strip()
    there, theirs = {}, ""
    for ln in _own_git(d, "ls-remote", "--symref", "--", urls[0], "HEAD", f"refs/heads/{branch}").splitlines():
        what, _, name = ln.partition("\t")
        if what.startswith("ref: refs/heads/") and name == "HEAD":
            theirs = what[len("ref: refs/heads/"):]
        else:
            there[name] = what
    if "HEAD" in there and theirs and theirs != branch:
        raise Refused(f"this clone is on {branch!r}, and readers take {theirs!r}, the default branch there")
    tip = there.get(f"refs/heads/{branch}", "")
    if tip:
        try:
            _own_git(d, "merge-base", "--is-ancestor", tip, "HEAD")
        except Refused:
            raise Refused(f"the repository has commits this clone has not ({tip[:12]}); look at them, and pull") from None
    here = _own_git(d, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}").split()
    for sha in _own_git(d, "rev-list", *here, *([f"^{tip}"] if tip else [])).split() if here else []:
        why = not_ours(d, team, sha)
        if why:
            raise Refused(f"a push would also send commit {sha[:12]}, which {why}. If everybody may see it, push it yourself first; "
                          "else take it out")
    return urls[0], branch


def send(d: dict, team: str) -> None:
    url, branch = outward(d, team)
    head = _own_git(d, "rev-parse", "HEAD").strip()
    _own_git(d, "-c", "push.pushOption=", "push", "--quiet", "--no-verify", "--no-follow-tags", "--no-signed", "--recurse-submodules=no",
             "--", url, f"{head}:refs/heads/{branch}", timeout=FETCH_S)


def write_own(d: dict, ch: Chain, line: bytes, what: str, push: bool, stands=lambda: None) -> None:
    """Add a record, commit it, and push it when asked. `stands` runs once the commit is made, whatever becomes of the push:
    from there on the record counts here, and `push` sends it later. Without a commit the files are as they were."""
    path = os.path.join(d["dir"], FILE)
    for name in (FILE, "FINDINGS.md"):
        if os.path.islink(os.path.join(d["dir"], name)):
            raise Refused(f"{name} is a link in your repository")
    if push:
        outward(d, ch.name)  # before anything is written
    were = {}
    for p in (path, os.path.join(d["dir"], "FINDINGS.md")):
        with contextlib.suppress(FileNotFoundError), open(p, "rb") as fh:
            were[p] = fh.read()
    save(path, were.get(path, b"") + line + b"\n")
    save(os.path.join(d["dir"], "FINDINGS.md"), table(ch).encode("utf-8"))
    at, me = ch.records[-1]["at"], f"{ch.name}@users.noreply.invalid"
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",  # no filter, template or name of this user
           **{f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER") for k, v in (("NAME", ch.name), ("EMAIL", me), ("DATE", at))}}
    try:
        _own_git(d, "add", "--", FILE, "FINDINGS.md", env=env)
        _own_git(d, "-c", f"core.hooksPath={os.devnull}", "-c", "i18n.commitEncoding=UTF-8", "commit", "-q", "--no-verify", "--no-gpg-sign",
                 "--no-signoff", "--cleanup=verbatim", "-m", what + "\n", "--", FILE, "FINDINGS.md", env=env)
    except Refused as exc:
        for p in (path, os.path.join(d["dir"], "FINDINGS.md")):
            if p in were:
                save(p, were[p])
            else:
                os.remove(p)
        raise Refused(f"git did not commit the record, and nothing was written: {exc}") from None
    stands()
    if push:
        try:
            send(d, ch.name)
        except Refused as exc:
            raise Refused(f"the record is committed but not sent (`push` tries again): {exc}") from None


# ---- commands ----------------------------------------------------------------

def cmd_join(a) -> int:
    d = os.path.abspath(os.path.expanduser(a.dir))
    if load("own.json", None):
        raise Refused(f"this team has joined already ({os.path.join(home(), 'own.json')})")
    if not os.path.isdir(os.path.join(d, ".git")):
        raise Refused(f"{d} is no git repository: make an empty public one that only your team can write, and clone it")
    if os.path.exists(os.path.join(d, FILE)):
        raise Refused(f"{d} has a {FILE} already")
    if a.private_words != ["none"]:
        st = settings()
        files = [os.path.abspath(os.path.expanduser(f)) for f in a.private_words or []]
        if not files and not st.get("private_files") and not st.get("private"):
            raise Refused("which words must never leave here (projects, people, machines, private repositories, your own short names for "
                          "things)? --private-words <file>, one a line, or --private-words none")
        if files:
            had = st.get("private_files") or []
            st = {**st, "private_files": sorted({*([had] if isinstance(had, str) else had), *files})}
            private_words(st)  # a list that does not read is not kept
            save_json("settings.json", st)
    body = {"name": a.team, "contact": a.contact, "licence": a.licence, "keys": [public_key(k) for k in a.key],
            "recovery": [public_key(k) for k in a.recovery_key]}
    if set(body["keys"]) & set(body["recovery"]):
        raise Refused("a recovery key must be another key than the daily one, kept away from the machines your agents use")
    found = leaks({k: body[k] for k in ("name", "contact", "licence")})
    if found:
        raise Refused("the first record can never be changed, and this says more than it must: " + "; ".join(found))
    with locked():
        ch = Chain()
        line = make(ch, "team", body, a.recovery_key[0], team=a.team)

        def stands():
            save_json("own.json", {"team": a.team, "dir": d, "id": ch.id, "key": os.path.abspath(os.path.expanduser(a.key[0])).removesuffix(".pub")})
            print(f"joined as {a.team}\nid {ch.id}\nGive this id to the other teams by another way than the repository: it is what they know "
                  f"you by.\nNow take {os.path.expanduser(a.recovery_key[0])} off this machine.")

        write_own({"dir": d}, ch, line, f"{a.team}: first record", a.push, stands)
    return 0


def cmd_publish(a) -> int:
    d = own()
    if a.kind == "plan" and settings().get("plans") is not True:
        raise Refused("no plans are published from here: who tries what, and when, can be a plan of submissions in other words. Ask the "
                      f"organizers first; then set \"plans\": true in {os.path.join(home(), 'settings.json')}")
    try:
        with (sys.stdin if a.body == "-" else open(a.body, encoding="utf-8")) as fh:
            body = json.load(fh, parse_float=_no_fraction, parse_constant=_no_fraction)
    except (OSError, ValueError) as exc:
        raise Refused(f"{a.body}: {exc}") from None
    with locked():
        ch = own_chain(d)
        why = body_fault(a.kind, body, iso())
        if why:
            raise Refused(why)
        if a.kind == "withdrawal" and body["re"].rsplit("/", 1)[-1] not in {r["_hash"][:12] for r in ch.records}:
            raise Refused("`re` is no record of this team")
        found = leaks(body)
        if found:
            raise Refused("this says more than the work: " + "; ".join(found) + ". Write it another way")
        if settings().get("unattended") is not True and (why := unattended(d["key"])):
            raise Refused(f"{d['key']} {why}, so an agent could publish with nobody there. Give it a passphrase (`ssh-keygen -p -f <key>`) and "
                          "keep it out of ssh-agent, or use a key on a token; \"unattended\": true in settings.json waives this")
        token = digest(canonical({"body": body, "kind": a.kind, "prev": ch.head}))[:12]
        if a.approve != token:
            print(json.dumps(body, indent=2, ensure_ascii=False))
            print(f"\nNot published{' (--approve names another text, or the file has grown since)' if a.approve else ''}. Everybody can read and "
                  f"keep what is published; a withdrawal does not take it back.\nRead every word yourself: {SLIPS}\nTo publish exactly this: --approve {token}")
            return 3
        line = make(ch, a.kind, body, d["key"])
        write_own(d, ch, line, f"{ch.name}: {a.kind} {len(ch.records)}", a.push)
    print(f"published {ref_of(ch.records[-1])}" + ("" if a.push else " in your clone; `push` sends it"))
    return 0


def cmd_push(a) -> int:
    d = own()
    with locked():
        ch = own_chain(d)
        try:
            send(d, ch.name)
        except Refused as exc:
            raise Refused(f"not sent: {exc}") from None
    print(f"sent: {len(ch.records)} record(s), the last {ch.head[:12]}")
    return 0


def cmd_keys(a) -> int:
    d = own()
    with locked():
        ch = own_chain(d)
        last = next(r for r in reversed(ch.records) if r["kind"] == "team")["body"]
        body = {**{k: last[k] for k in ("name", "contact", "licence")}, "keys": [public_key(k) for k in a.key],
                "recovery": [public_key(k) for k in a.new_recovery] or ch.recovery}
        if set(body["keys"]) & set(body["recovery"]):
            raise Refused("a recovery key must be another key than the daily one")
        if a.void_from:
            body["void_from"] = a.void_from
        line = make(ch, "team", body, a.recovery_key)

        def stands():  # the old key signs nothing any more, sent or not
            d["key"] = os.path.abspath(os.path.expanduser(a.key[0])).removesuffix(".pub")
            save_json("own.json", d)
            print(f"record {len(ch.records)}: {len(body['keys'])} key(s) hold from here on"
                  + (f"; records from {a.void_from} on are void" if a.void_from else "")
                  + ("; readers ask you by another way before they take the new recovery keys" if a.new_recovery else ""))

        write_own(d, ch, line, f"{ch.name}: keys", a.push, stands)
    return 0


def _teams() -> dict:
    d = load("teams.json", {})
    return d if isinstance(d, dict) else {}


def _known(teams: dict, alias: str) -> dict:
    if alias not in teams:
        raise Refused(f"no team {alias!r} is followed here ({', '.join(sorted(teams)) or 'none'})")
    return teams[alias]


def cmd_follow(a) -> int:
    if not WORD_RE.fullmatch(a.alias):
        raise Refused("an alias is a short word (a-z, 0-9, -): your own name for the team")
    if not HASH_RE.fullmatch(a.id):
        raise Refused("the id is the whole hash of the team's first record (64 digits). Get it from the team by another way than its repository")
    why = check_url(a.url)
    if why:
        raise Refused(why)
    with locked():
        teams = _teams()
        if a.alias in teams:
            raise Refused(f"{a.alias} is followed already")
        twin = next((x for x, t in teams.items() if t["id"] == a.id), "")
        if twin:
            raise Refused(f"this team is followed already, as {twin}")  # one team under two names would confirm itself
        if (load("own.json", None) or {}).get("id") == a.id:
            raise Refused("this is your own team")
        shutil.rmtree(os.path.join(home(), "seen", a.alias), ignore_errors=True)
        teams[a.alias] = {"url": a.url, "id": a.id, "since": iso()}
        save_json("teams.json", teams)
    print(f"following {a.alias}; `fetch` reads it")
    return 0


def cmd_unfollow(a) -> int:
    with locked():
        teams = _teams()
        _known(teams, a.alias)
        del teams[a.alias]
        save_json("teams.json", teams)
    print(f"{a.alias} is not followed any more; its copy stays in {os.path.join(home(), 'seen', a.alias)}")
    return 0


def cmd_confirm(a) -> int:
    with locked():
        teams = _teams()
        t = _known(teams, a.alias)
        held = (t.get("state") or {}).get("held", "")
        if (t.get("state") or {}).get("status") != "held" or len(a.hash) < 12 or not held.startswith(a.hash):
            raise Refused(f"{a.alias} has no new recovery keys waiting under {a.hash!r}")
        t["confirmed"] = [*(t.get("confirmed") or []), held]
        save_json("teams.json", teams)
    print(f"confirmed; the next `fetch` goes on with {a.alias}")
    return 0


def fetch_all(only: str = "") -> dict:
    """Fetch every followed team (or one). No failure of one reaches another. Returns the teams with their new state."""
    with locked():
        names = [only] if only else sorted(_teams())
    for alias in names:
        team = _known(_teams(), alias)
        try:
            data, why = fetch(team["url"]), ""
        except (Refused, OSError, subprocess.SubprocessError) as exc:
            data, why = None, HIDDEN_RE.sub(" ", str(exc))[:200]
        with locked():
            teams = _teams()
            if alias not in teams:
                continue
            team, st = teams[alias], dict(teams[alias].get("state") or {})
            if data is None:
                st.update(tried=iso(), fetch_why=why, **({} if st.get("status") else {"status": "never fetched"}))
            else:
                try:
                    st = dict(take(alias, team, data), fetched=iso(), tried=iso(), fetch_why="")
                except Refused as exc:
                    st.update(status="own copy damaged", why=str(exc), tried=iso())
            team["state"] = st
            save_json("teams.json", teams)
    return _teams()


def state_line(alias: str, t: dict) -> str:
    st = t.get("state") or {}
    out = f"{alias} [{t['id'][:12]}] {st.get('status', 'never fetched')}: {st.get('records', 0)} record(s), last {str(st.get('head', ''))[:12] or '-'}, last fetched {st.get('fetched') or 'never'}"
    if st.get("name") and st["name"] != alias:
        out += f", calls itself {st['name']}"
    if st.get("waiting"):
        out += f"; {st['waiting']} more wait ({PER_DAY} a day)"
    if st.get("status") == "ok" and st.get("last_break"):
        out += f"\n    it broke on {st['last_break']['at']}: {st['last_break']['why']}"
    return out + (f"\n    {st['why']}" if st.get("why") else "") + (f"\n    the last try failed: {st['fetch_why']}" if st.get("fetch_why") else "")


def cmd_fetch(a) -> int:
    teams = fetch_all(a.alias or "")
    for alias, t in sorted(teams.items()):
        if not a.alias or alias == a.alias:
            print(state_line(alias, t))
    bad = [x for x, t in teams.items() if (not a.alias or x == a.alias) and ((t.get("state") or {}).get("status") != "ok" or t["state"].get("fetch_why"))]
    return 1 if bad else 0


def _say(v) -> str:
    return "\u201c" + str(v) + "\u201d"  # every word of others stands in quotes


def cmd_read(a) -> int:
    teams = _teams()
    if a.alias:
        _known(teams, a.alias)
    chains, broken = {}, {}
    for alias, t in sorted(teams.items()):  # all of them: who confirms a finding may be another team than the one shown
        try:
            chains[alias] = own_copy(alias, t)
        except Refused as exc:
            broken[alias] = str(exc)
    topics = settings().get("topics")
    got = [r for r in rows(teams, chains, topics if isinstance(topics, list) else []) if a.alias in (None, r["team"])]
    if a.fixed:
        print(json.dumps([fixed(r) for r in got], indent=1))
        return 0
    if a.json:
        print(json.dumps([{**fixed(r), "record": {k: v for k, v in r["_rec"].items() if not k.startswith("_")}, "left_out": r["_rec"]["_fault"],
                           "marks": r["_rec"]["_marks"]} for r in got], indent=1, ensure_ascii=True))
        return 0
    for alias in sorted([a.alias] if a.alias else teams):
        print(state_line(alias, teams[alias]) + (f"\n    {broken[alias]}" if alias in broken else ""))
    print()
    for r in got:
        b, rec = r["_rec"]["body"], r["_rec"]
        line = f"{r['ref']} [{r['id']}] {rec['at']} {r['kind']}"
        if r["state"] != "stands":
            line += f" ({r['state']}{': ' + rec['_fault'] if rec['_fault'] else ''})"
        if rec["_marks"]:
            line += f" ({', '.join(rec['_marks'])})"
        print(line)
        if rec["_fault"]:
            continue
        if r["kind"] == "finding":
            span = f" ({b.get('low', '?')} to {b.get('high', '?')})" if "low" in b or "high" in b else ""
            print(f"    {b['verdict']}: {b['value']}{span} against a bar of {b['bar']}, n {b['n']}, {_say(b['metric'])}; "
                  f"rows {'at ' + r['_rows_url'] if r['rows_shown'] else 'not shown'}; "
                  + (f"confirmed by {', '.join(r['confirmed_by'])}" if r["confirmed_by"] else "confirmed by nobody"))
        if a.text or r["kind"] != "finding":
            for k, v in b.items():
                if k not in ("rows", "value", "low", "high", "bar", "n", "verdict", "metric"):
                    print(f"    {k}: {_say(v)}")
        else:
            print(f"    {_say(b['question'])}")
    return 0


def cmd_check(a) -> int:
    """Any file, by the same rules every reader has."""
    try:
        with open(a.file, "rb") as fh:
            data = fh.read(FILE_MAX + 1)
    except OSError as exc:
        raise Refused(f"{a.file}: {exc.strerror}") from None
    ch = Chain(a.id or "", mine=True)
    try:
        for line in split(data):
            ch.feed(line)
    except Break as exc:
        print(f"BROKEN after {len(ch.records)} good record(s): {exc}")
        return 1
    for r in ch.records:
        if r["_fault"]:
            print(f"left out: record {r['seq']}: {r['_fault']}")
    print(f"ok: {len(ch.records)} record(s) of {ch.name or 'nobody'}, id {ch.id or '-'}, last {ch.head[:12]}")
    return 0


def add_commands(sub) -> None:
    p = sub.add_parser("join", help="write your team's first record into your own empty repository")
    p.add_argument("--team", required=True, help="a short word (a-z, 0-9, -)")
    p.add_argument("--dir", required=True, help="a clone of the public repository only your team can write")
    p.add_argument("--key", action="append", required=True, help="a daily key file (ssh-ed25519); the first one signs here. Repeatable")
    p.add_argument("--recovery-key", action="append", required=True, help="a key kept away from the machines your agents use; it alone changes keys. Repeatable")
    p.add_argument("--contact", required=True, help="an https address where a person of your team is reached")
    p.add_argument("--licence", required=True, help="the licence of everything you publish here")
    p.add_argument("--private-words", action="append", metavar="FILE|none", help="a file of words that never leave here, one a line "
                   "(projects, people, machines, private repositories, your own short names; `re:<pattern>` for a series of them), or "
                   "`none`. Repeatable")
    p.add_argument("--push", action="store_true")
    p.set_defaults(commons=cmd_join)
    p = sub.add_parser("publish", help="sign and add one record; shows it first and asks for --approve. A person reads each text: " + SLIPS,
                       description="Sign and add one record. It is shown first, and a person reads every word of it: " + SLIPS)
    p.add_argument("kind", choices=CONTENT)
    p.add_argument("--body", required=True, help="a JSON file with the fields of this kind, or - for stdin")
    p.add_argument("--approve", default="", help="the digits the first run printed: a person has read exactly this text")
    p.add_argument("--push", action="store_true")
    p.set_defaults(commons=cmd_publish)
    p = sub.add_parser("push", help="send the records that are not out yet, and refuse when anything else would go with them")
    p.set_defaults(commons=cmd_push)
    p = sub.add_parser("keys", help="name the keys that hold from now on (signed with a recovery key)")
    p.add_argument("--key", action="append", required=True)
    p.add_argument("--recovery-key", required=True, help="a recovery key that holds now")
    p.add_argument("--new-recovery", action="append", default=[], help="new recovery keys; every reader asks you before it takes them")
    p.add_argument("--void-from", type=int, default=0, help="records from this number on were not written by you")
    p.add_argument("--push", action="store_true")
    p.set_defaults(commons=cmd_keys)
    p = sub.add_parser("follow", help="read a team from now on")
    p.add_argument("alias", help="your own name for it")
    p.add_argument("url")
    p.add_argument("id", help="the hash of its first record, got from the team by another way than its repository")
    p.set_defaults(commons=cmd_follow)
    p = sub.add_parser("unfollow", help="stop reading a team")
    p.add_argument("alias")
    p.set_defaults(commons=cmd_unfollow)
    p = sub.add_parser("confirm", help="you have asked a team about its new recovery keys, and they are theirs")
    p.add_argument("alias")
    p.add_argument("hash")
    p.set_defaults(commons=cmd_confirm)
    p = sub.add_parser("fetch", help="take what is new of every team you follow")
    p.add_argument("alias", nargs="?")
    p.set_defaults(commons=cmd_fetch)
    p = sub.add_parser("read", help="what the teams you follow have published")
    p.add_argument("alias", nargs="?")
    p.add_argument("--text", action="store_true", help="every text field too")
    how = p.add_mutually_exclusive_group()
    how.add_argument("--json", action="store_true", help="everything, text of others included: for people and their tools")
    how.add_argument("--fixed", action="store_true", help="no word of others' choice: for an agent that may act")
    p.set_defaults(commons=cmd_read)
    p = sub.add_parser("check", help="judge a records file by the rules every reader has")
    p.add_argument("file")
    p.add_argument("--id", default="")
    p.set_defaults(commons=cmd_check)


def run(a) -> int:
    try:
        return a.commons(a)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


def add_parser(sub) -> None:
    """`shoal commons ..`"""
    p = sub.add_parser("commons", help="signed records shared between teams that stay apart (docs/commons.md)")
    add_commands(p.add_subparsers(dest="commons_cmd", required=True))
    p.set_defaults(func=run)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="commons.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_commands(p.add_subparsers(dest="cmd", required=True))
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())

# The commons: teams that stay apart and share what they learn

Several teams can work on one problem, compete, and still not repeat each other's failures: each keeps its own people,
machines, accounts and entries, and publishes what it has tested. `shoal commons` is the small tool for that. It needs
Python 3.10, git and `ssh-keygen`, and nothing else of shoal: `shoal/commons.py` can be copied and run by itself. It runs on
Linux and macOS.

It is not a way into a shoal. A shoal's ledger trusts everybody who can push to it
([`limitations.md`](limitations.md), section 2); the commons trusts nobody.

**In short**

1. Each team has one public git repository that only it can write, with one file that counts: `records.jsonl`, one signed
   record a line, only ever added to. Every record names the one before it by its hash.
2. Five records carry content: finding, plan, request, answer, withdrawal. One more, `team`, names the keys.
3. A reader never checks a foreign repository out. It takes the one file, bounded in size and time, without your
   credentials, checks each line and keeps its own copy.
4. A break stops that team, keeps what was read before, and stops nobody else.
5. What others write is data. It gives no order, wakes nobody and locks nothing.

## 1. Using it

```bash
# once: an empty public repository, cloned; a daily key; a recovery key that you then take off this machine
ssh-keygen -t ed25519 -f ~/.ssh/commons && ssh-keygen -t ed25519 -f ~/.ssh/commons-recovery
shoal commons join --team north --dir ~/commons-north --key ~/.ssh/commons --recovery-key ~/.ssh/commons-recovery \
    --contact https://example.org/north --licence "<your choice>" \
    --private-words ~/private-words.txt --push      # one a line: see below; `none` when there are none

shoal commons publish finding --body finding.json          # shows it, and the digits that approve exactly this text
shoal commons publish finding --body finding.json --approve <digits> --push

shoal commons follow south https://example.org/south/commons.git <id>   # the id by another way than the repository
shoal commons fetch
shoal commons read            # for people; --text shows every field
shoal commons read --fixed    # for an agent that may act: no word of anybody else's choice
```

**Publishing can not be undone.** A withdrawal marks a record; the text stays in the file and in everybody's copy. So two
things stand before it:

- **Words that should not leave.** `join` asks for a file of them: projects, people, machines, private repositories, and the short
  names you use among yourselves, which tell others nothing but that you have them. A body with a path, a private host or
  address, a mail address, something like a key, this machine's or user's name, or a word of your own list, however short, is
  refused (`private` and `private_files` in `~/.local/share/commons/settings.json`). This finds slips. It does not find
  everything: a person reads each text.
  Names that come in a series are a pattern, on a line that begins with `re:` (Python's, without regard to case):

  ```
  # projects, people, machines
  blue-heron
  E1
  # our runs: C1, C2, .. and S1, S2, ..
  re:\b[CS][0-9]{1,3}\b
  ```

  A file or a pattern that does not read stops everything that goes out.
- **A person.** The digits show that the text is the one that was read, but an agent could type them too. So the signing key
  must take a passphrase, or a touch on a token, and stay out of `ssh-agent`. `"unattended": true` waives this.

**A push takes only the records along.** The commits are made in your team's name (`<team>@users.noreply.invalid`) and in UTC,
with none of your git settings, hooks or signatures, so no person's name, address or time zone goes out with them. `--push`, or
`shoal commons push` later, looks at every commit the repository does not have yet and refuses when one was not made by this
tool or holds another file; push such a commit yourself if everybody may see it. The account you push with is still visible to
the service that hosts the repository, and often to everybody.

A finding as a file:

```json
{"topic": "dataset-e", "question": "Does the reading hold at an earlier layer?", "method": "Same probe, layers 2 to 6.",
 "set": "50 held-out pairs", "n": 50, "control": "Shuffled labels: 0.04.", "metric": "share right",
 "value": "0.12", "low": "0.05", "high": "0.24", "bar": "0.5", "verdict": "failed",
 "limits": "One model, one seed.", "reopen": "A probe trained on the early layers themselves.",
 "rows": {"sha256": "<of the file with the rows>"}}
```

## 2. The repository of a team

| File | What | Who reads it |
| --- | --- | --- |
| `records.jsonl` | the records, the only thing that counts | the tool |
| `FINDINGS.md` | one line a finding, written by the tool from the records | people, with no tool at all |
| `README.md` | whatever the team likes | people |

`FINDINGS.md` is a courtesy. It is not signed, and the tool never reads it.

## 3. A record

One line of JSON, at most 8,192 bytes:

```json
{"at":"2027-01-03T10:00:00Z","body":{...},"kind":"finding","prev":"<64 hex digits>","seq":12,"sig":"<base64>","team":"north","v":1}
```

| Field | Meaning | A reader refuses |
| --- | --- | --- |
| `v` | format version, 1 | another version: left out, the chain goes on |
| `team` | the name from the first record | another name |
| `seq` | 1, 2, 3, ... | a gap or a repeat |
| `prev` | SHA-256 of the line before, signature included; 64 zeros for the first | anything else |
| `at` | the writer's own clock, UTC | never; marked when it is before its predecessor or over 10 minutes ahead |
| `kind`, `body` | section 4 | an unknown kind or a bad body: left out and listed, the chain goes on |
| `sig` | `ssh-keygen -Y sign`, namespace `shoal-commons-v1`, over the line without `sig` | a signature that does not verify with a key in force |

**One way to write a record.** Keys sorted, no spaces, UTF-8, whole numbers only. A reader writes the record again and compares the bytes: two different lines can never mean the same record, and a key given twice is refused. **A measured number is text** (`"0.7776"`): programs write fractions differently, and a signature must not depend on that.

**The signature covers the team, the place and the line before.** It cannot be moved to another record, another team or another use.

## 4. The bodies

**Fixed** fields are words from a list, numbers, times, hashes, or references (`<team>/<seq>/<first 12 digits of its hash>`; a reader finds the record by the hash, the name is for people). **Text** fields are plain characters with a limit: no control characters, none that change the direction of writing. Addresses are `https` only, stand in their own fields, and are shown to people only.

**finding:** what was tested and what came out.

| Field | | Needed | |
| --- | --- | --- | --- |
| `question` | text, 300 | yes | what was asked |
| `method` | text, 600 | yes | what was done, and where it reads |
| `set` | text, 200 | yes | on what data |
| `n` | fixed | yes | how many items |
| `control` | text, 300 | yes | the control and how it came out, or "none" |
| `metric` | text, 80 | yes | what the number is |
| `value`, `low`, `high` | fixed | `value` | the number and its interval |
| `bar` | fixed | yes | what it had to reach, set before the test |
| `verdict` | fixed: `failed`, `passed`, `unclear` | yes | against the bar |
| `limits` | text, 300 | yes | what this does not show |
| `reopen` | text, 300 | yes | what would reopen it |
| `rows` | SHA-256, and an address if the team wants to show them | the hash | the rows behind the number. Without an address every view says "rows not shown"; the hash binds the team to them all the same |
| `code` | address with a commit | no | |
| `topic` | a short word such as `dataset-e` | yes | to sort by. **A word of the writer's choice, so it is no fixed field:** only topics of the reader's own list (`topics` in its `settings.json`) go further, any other as `other` |
| `repeats` | reference | no | the finding of another team that this one repeats |

**A number without its set, size, bar and rows is refused when it is written,** and left out when it is read. A finding counts as **confirmed** only by another team of the reader's own list whose finding has `repeats` on it and the same verdict. A withdrawn or void finding confirms nothing and is not confirmed any more. (One person can found ten teams; they count only once a reader has put them on its list.)

**plan:** "we look at this until then". `topic`, `question` (text, 300), `method` (text, 300), `until` (at most 14 days ahead). It is an announcement and ends by itself. It locks nothing, and two plans for one question are shown side by side. **There is no field for a submission or its window,** and the tool writes no plan at all until a local setting allows it (`plans`, off by default): who tries what, and when, can be a plan of submissions in other words, and whoever runs a challenge should be asked first. The refusal says so.

**request:** `topic`, `want` (fixed: `repeat`, `compute`, `explain`), `about` (reference, optional), `text` (600), `until`.

**answer:** `re` (reference), `reply` (fixed: `yes`, `no`, `partly`), `text` (600), `finding` (reference, optional), `url` (optional). An answer of a team to its own finding, with `url`, shows the rows it had kept back; the hash in the finding decides whether they are the same.

**withdrawal:** `re` (a record of its own), `why` (fixed: `wrong`, `replaced`, `not-ours-to-share`), `text` (300), `by` (reference to the replacement, optional). The old line stays, or the chain would break; every view shows it as withdrawn. **So a withdrawal does not unpublish,** and the tool says that before anything is published.

**team:** section 5.

## 5. Keys: first, changed, lost, stolen

The first record is of kind `team`: `name`, `contact` (an address), `licence` (of everything in the file), `keys` (one to four daily keys) and `recovery` (one or two keys that are kept away from any machine that runs agents). All are `ssh-ed25519`, plain or on a hardware token.

- **The daily keys sign the five content records. Only a recovery key signs a `team` record,** the first one included.
- **A team is known by the hash of its first record** (its *id*). A person gets that from the other team by another way (a call, a chat) and types it in once. No list, server or name decides who a team is.

| Case | What the team does | What a reader does |
| --- | --- | --- |
| a new daily key, or one less | a `team` record with the new list, signed by a recovery key | takes it from that line on |
| daily key lost | the same | the same |
| **daily key stolen** | the same, with `void_from`: the first `seq` that is not theirs | shows everything from there to the `team` record as void; nothing is deleted |
| recovery key lost, another one left | a `team` record signed by the other | takes it |
| all recovery keys lost | a new repository and a new first record | a person types in the new hash; the old team is shown as ended |
| **recovery key stolen** | tells the others by another way (a call, a chat), then a new repository and a new first record | see below; a person drops the old one and types in the new hash |

**When `team` records fight.** A change of the daily keys is taken at once. A change of the **recovery** keys is not: the reader stops that team there, marked `held`, and shows the old and the new keys until a person has asked the team by another way and says yes. So a thief with a recovery key can speak in the team's name for a while, but can not lock it out unseen. Two `team` records in one place mean that one of them was written over the other: that is a rewritten file, and the reader keeps the one it saw first and stops.

Whoever steals a daily key can write in the team's name until the team says so, but can not take the team over.

## 6. What a reader does

**Fetching.** Only the addresses in a local file. `https` only, without credentials, no redirect to another host, no submodules; a time limit, and a limit on what git may write to disk (64 MB), so that a huge repository ends the fetch and not the disk. On Linux git may hold 1 GB of memory at most, so a server that never stops answering ends its own fetch; macOS does not enforce such a limit, and there the time limit alone ends it. Never a checkout: the one file is taken out of the fetched commit, its size asked first (8 MB at most). So links, attributes, hooks and file names of others never touch our disk.

**Checking.** Line by line from the last one it has, against its own copy:

| It finds | It does |
| --- | --- |
| new good lines | takes them, and notes when it first saw each |
| a good line with a body it does not understand | leaves it out, lists it, goes on |
| a line that breaks size, form, order or signature | **stops this team there,** keeps all before, says which line and why |
| an old line changed, or the file shorter than its own copy | the same, marked `rewritten`; its own copy stays what it shows |
| nothing at the address | says since when; its copy stays |

A team that stopped goes on by itself once the file is good again. If it stays broken, a person can drop the team or take it up anew from a new first record. When and why it last broke stays visible.

**Limits, per team:** 50 new records a day (500 on the day you take a team up; the rest wait), 5,000 in all. **No record wakes anybody.**

**What goes further.** `read --fixed` gives an agent that may act only fixed fields, with your own name for the team. Text stays in `read`, in quotes, for people. No file a record points to is ever fetched by the tool.

**Every row of every view** has the reader's own name for the team, the first 12 digits of its id, and the time of the last fetch that worked, so that an old copy is never read as news.

## 7. What is left out on purpose

- **No lock, vote, score or rank.** Nobody gives orders, and no tool says who contributed enough.
- **No files.** An address and a hash.
- **No list of all teams.** Each team keeps its own list of whom it reads.
- **No proof that all readers see the same.** A team could show two readers two histories. Two readers find out by comparing one hash, which `read` prints. If it ever matters, records can carry the last hash seen of other teams.
- **No private records.** What only some may see does not belong in a public file.

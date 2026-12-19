#!/usr/bin/env python3
"""The project wiki tool: page header parsing and commands.

The source lives in skills/maintaining-wiki/scripts/wiki.py and is copied into a project as docs/tools/wiki.py.

  docs/tools/wiki.py index    — rebuilds docs/wiki/index.md from the page headers; one line per changed file. A
                                catalog of 20000 characters or more moves its sections, the longest first, to
                                docs/wiki/index/<section>.md until index.md fits, a link line in place of each; a
                                section at the limit becomes parts index/<section>-<N>.md; the parts are not pages,
                                the ones no longer needed are removed
  docs/tools/wiki.py check    — index, then one line per finding; findings: header error, unparsable verified,
                                a file from sources missing on disk, a file outside the project, a source changed
                                after verified, git failure, unreadable index.md, a page of 20000 characters or more
                                (split into parts in the folder <page name>/ next to it)
  docs/tools/wiki.py deliver  — PostToolUse hook: a JSON event on stdin; for each file the tool touched
                                (Read, Edit, Write — file_path; NotebookEdit — notebook_path; Grep, Glob — the
                                search directory; Bash — command words that exist on disk, without the paths of
                                git history commands), prints JSON with additionalContext: the pages of the file's
                                tree (the main one or a worktree .claude/worktrees/<name>) whose sources cover it.
                                A page the agent has already read (Read by file_path) or was given as a hint after
                                the last compact_boundary of its journal is not repeated unless it changed after
                                the journal line that saw it (a change of verified alone does not count); then it
                                comes with a re-read note. A Bash call that moved HEAD (checkout, merge, reset…;
                                not an own commit) lists the read pages it changed or deleted; a worktree whose
                                CLAUDE.md or catalog differs from the main tree gets a note. Inside one REPL script
                                the journal is not written yet: hints and pages read are kept in a state file
                                ($WIKI_DELIVER_STATE or ~/.local/state/superpowers/wiki-deliver) while the journal
                                is unchanged; any failure is silence, exit 0

The project root is two directories above the file itself (docs/tools/wiki.py), so the output does not depend on the
launch directory. A call error (no command, unknown command), a missing docs/wiki and a header error during `index`
give exit code 2 and one line on stderr; `check` and `deliver` are not failed by findings or failures: exit code 0.
Needs Python 3.9 or newer.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "docs" / "wiki"


RESERVED = ("index.md", "log.md")
# Size limit of a page file and of the catalog, in characters: a page at the limit is split into parts in the folder
# <page name>/ next to it; index.md at the limit moves its sections to the folder INDEX_PARTS of the bundle
LIMIT = 20000
INDEX_PARTS = "index"
INDEX_LINK = re.compile(r"^(\* \[.*?\]\()")


class PageError(Exception):
    pass


@dataclass(frozen=True)
class Page:
    path: Path
    type: str
    title: str
    description: str
    sources: list[str]
    verified: str


def scalar(raw: str) -> str:
    """A value of the YAML subset: double-quoted, single-quoted or plain (a ` #` comment is dropped)."""
    raw = raw.strip()
    if raw[:1] == '"':
        match = re.fullmatch(r'"((?:[^"\\]|\\.)*)"\s*(?:#.*)?', raw)
        if match is None:
            raise PageError(f"header cannot be parsed — {raw}")
        return re.sub(r"\\(.)", r"\1", match.group(1))
    if raw[:1] == "'":
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", raw)
        if match is None:
            raise PageError(f"header cannot be parsed — {raw}")
        return match.group(1).replace("''", "'")
    return re.split(r"\s#", raw, maxsplit=1)[0].strip()


def header_lines(text: str) -> list[str]:
    """The header lines between the first `---` and the next one."""
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != "---":
        raise PageError("header cannot be parsed — file does not start with ---")
    for number, line in enumerate(lines[1:], 1):
        if line.rstrip() == "---":
            return lines[1:number]
    raise PageError("no closing ---")


def parse_header(lines: list[str]) -> dict:
    """A YAML subset: `key: value` and a list of dicts `key:` + `  - field: value`."""
    data: dict = {}
    key = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r"\s+-\s+([\w-]+):\s*(.*)", line)
        cont = re.fullmatch(r"\s{3,}([\w-]+):\s*(.*)", line)
        top = re.fullmatch(r"([\w-]+):\s*(.*)", line)
        if item and isinstance(data.get(key), list):
            data[key].append({item.group(1): scalar(item.group(2))})
        elif cont and isinstance(data.get(key), list) and data[key]:
            data[key][-1][cont.group(1)] = scalar(cont.group(2))
        elif top:
            key = top.group(1)
            rest = top.group(2)
            data[key] = [] if rest.strip() == "" or rest.lstrip().startswith("#") else scalar(rest)
        else:
            raise PageError(f"header cannot be parsed — {line.strip()}")
    return data


def text_of(data: dict, name: str) -> str:
    value = data.get(name)
    if value is None or value == []:
        raise PageError(f"header has no {name}")
    if not isinstance(value, str):
        raise PageError(f"{name} is not a string")
    return value


def read_page(path: Path) -> Page:
    """Parses a page header; an error is a PageError with a message that has no path."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise PageError(f"header cannot be read — {error}") from error
    data = parse_header(header_lines(text))
    sources = data.get("sources") or []
    if not isinstance(sources, list) or any("resource" not in item for item in sources):
        raise PageError("sources is not a list of { resource }")
    return Page(
        path=path,
        type=text_of(data, "type"),
        title=text_of(data, "title"),
        description=text_of(data, "description"),
        sources=[item["resource"] for item in sources],
        verified=text_of(data, "verified"),
    )


Section = tuple[str, list[str]]


def sections_of(pages: list[Page]) -> list[Section]:
    """Sections `# <type>` in name order; lines inside by title."""
    sections = []
    for name in sorted({page.type for page in pages}):
        group = sorted((page for page in pages if page.type == name), key=lambda page: page.title)
        lines = [f"* [{page.title}]({page.path.relative_to(BUNDLE).as_posix()}) - {page.description}" for page in group]
        sections.append((name, lines))
    return sections


def joined(sections: list[Section]) -> str:
    return "\n\n".join(f"# {name}\n\n" + "\n".join(lines) for name, lines in sections) + "\n"


def part_slug(name: str) -> str:
    """The file name of a catalog part: the section name in lower case, other characters as dashes."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "section"


def index_texts(sections: list[Section], head: str = "", limit: int = LIMIT) -> dict[str, str]:
    """The catalog texts: path from the bundle -> text. Under the limit, one index.md (head first); otherwise
    sections, the longest first, move one by one to INDEX_PARTS/<section>.md (links from the parts folder), and a link
    line takes their place in index.md until it fits; a section at the limit becomes parts <section>-<N>.md by lines."""
    moved: dict[str, list[tuple[str, list[str]]]] = {}

    def stub(name: str) -> list[str]:
        parts = moved[name]
        if len(parts) == 1:
            return [f"* [{name}]({INDEX_PARTS}/{parts[0][0]}) - pages: {len(parts[0][1])}"]
        return [f"* [{name}, part {number}]({INDEX_PARTS}/{file}) - pages: {len(lines)}"
                for number, (file, lines) in enumerate(parts, 1)]

    def index_text() -> str:
        return head + joined([(name, stub(name) if name in moved else lines) for name, lines in sections])

    def split(name: str, lines: list[str]) -> list[tuple[str, list[str]]]:
        lines = [INDEX_LINK.sub(r"\1../", line, count=1) for line in lines]
        if len(joined([(name, lines)])) < limit:
            return [(f"{part_slug(name)}.md", lines)]
        chunks: list[list[str]] = [[]]
        for line in lines:
            title = f"{name}, part {len(chunks)}"
            if chunks[-1] and len(joined([(title, chunks[-1] + [line])])) >= limit:
                chunks.append([])
            chunks[-1].append(line)
        return [(f"{part_slug(name)}-{number}.md", chunk) for number, chunk in enumerate(chunks, 1)]

    text = index_text()
    for name, lines in sorted(sections, key=lambda section: len(joined([section])), reverse=True):
        if len(text) < limit:
            break
        moved[name] = split(name, lines)
        text = index_text()
    texts = {"index.md": text}
    for name, parts in moved.items():
        for number, (file, lines) in enumerate(parts, 1):
            title = name if len(parts) == 1 else f"{name}, part {number}"
            texts[f"{INDEX_PARTS}/{file}"] = joined([(title, lines)])
    return texts


def page_of(path: Path) -> Page:
    try:
        return read_page(path)
    except PageError as error:
        raise PageError(f"{path.relative_to(ROOT).as_posix()}: {error}") from error


def front_matter(text: str) -> str:
    """The index.md header with its closing `---`; an empty string if there is no header."""
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != "---":
        return ""
    for number, line in enumerate(lines[1:], 1):
        if line.rstrip() == "---":
            return "\n".join(lines[: number + 1]) + "\n\n"
    return ""


def page_paths(bundle: Path = BUNDLE) -> list[Path]:
    """The page files of the bundle: every *.md except index.md, log.md and the catalog parts in INDEX_PARTS/."""
    parts = bundle / INDEX_PARTS
    return [path for path in sorted(bundle.rglob("*.md")) if path.name not in RESERVED and path.parent != parts]


def index() -> int:
    if not BUNDLE.is_dir():
        raise PageError(f"wiki.py: no directory {BUNDLE.relative_to(ROOT).as_posix()}")
    write_index([page_of(path) for path in page_paths()])
    return 0


def old_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as error:
        raise PageError(f"{path.relative_to(ROOT).as_posix()}: cannot be read — {error}") from error


def write_index(pages: list[Page]) -> None:
    """Writes the catalog (index.md and the parts in INDEX_PARTS/) whose text changed beyond whitespace, removes the
    parts no longer needed, and prints one line per written or removed file."""
    texts = index_texts(sections_of(pages), front_matter(old_text(BUNDLE / "index.md")))
    parts = BUNDLE / INDEX_PARTS
    if parts.is_dir():
        for path in sorted(parts.glob("*.md")):
            if path.relative_to(BUNDLE).as_posix() not in texts:
                path.unlink()
                print(path.relative_to(ROOT).as_posix())
        if not any(parts.iterdir()):
            parts.rmdir()
    for name, new in texts.items():
        target = BUNDLE / name
        if new.split() == old_text(target).split():
            continue
        target.parent.mkdir(exist_ok=True)
        target.write_text(new, encoding="utf-8")
        print(target.relative_to(ROOT).as_posix())


def moment(value: str) -> datetime:
    """The moment from verified: a date without time is the start of the UTC day, a time without a zone is UTC."""
    try:
        parsed = datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", value))
    except ValueError as error:
        raise PageError(f"verified cannot be parsed — {value}") from error
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def git(*args: str) -> str:
    command = f"git {' '.join(args)}"
    try:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    except OSError as error:
        raise PageError(f"{command}: {error}") from error
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise PageError(f"{command}: {lines[0] if lines else 'code ' + str(done.returncode)}")
    return done.stdout


def commits_of(path: Path, since: datetime) -> set[str]:
    """Hashes of first-parent commits that changed the path strictly after since."""
    relative = path.relative_to(ROOT).as_posix()
    after = f"--since=@{int(since.timestamp()) + 1}"
    return set(git("log", "--first-parent", "-m", "--format=%H", after, "--", relative).split())


def changed_after(page: Page, source: Path, since: datetime) -> bool:
    """Whether the file has a commit after since that does not touch this page (commits are compared by hash)."""
    return bool(commits_of(source, since) - commits_of(page.path, since))


def check() -> int:
    if not BUNDLE.is_dir():
        return 0
    pages = []
    findings = []
    for path in page_paths():
        try:
            pages.append(read_page(path))
        except PageError as error:
            findings.append(f"{path.relative_to(ROOT).as_posix()}: {error}")
    try:
        write_index(pages)
    except PageError as error:
        findings.append(str(error))
    findings += oversized()
    for page in pages:
        name = page.path.relative_to(ROOT).as_posix()
        try:
            since = moment(page.verified)
            for resource in page.sources:
                source = (page.path.parent / resource).resolve()
                if not source.exists():
                    findings.append(f"{name}: {resource} is missing on disk")
                elif not source.is_relative_to(ROOT):
                    findings.append(f"{name}: {resource} is outside the project")
                elif changed_after(page, source, since):
                    findings.append(f"{name}: {source.relative_to(ROOT).as_posix()} changed after verified {page.verified}")
        except PageError as error:
            findings.append(f"{name}: {error}")
    for line in sorted(findings):
        print(line)
    return 0


def oversized() -> list[str]:
    """Pages of LIMIT characters or more: they are split into parts in the folder <page name>/ next to them."""
    found = []
    for path in page_paths():
        try:
            size = len(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if size >= LIMIT:
            name = path.relative_to(ROOT).as_posix()
            folder = path.with_suffix("").relative_to(ROOT).as_posix()
            found.append(f"{name}: {size} characters, limit {LIMIT} — split into parts in {folder}/")
    return found


# git history commands: their paths filter commits, the agent reads no file; a hint for them is noise
GIT_HISTORY = {"log", "show", "shortlog", "whatchanged", "rev-list", "reflog"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
SHELL_PUNCTUATION = set("();<>|&")


def command_words(command) -> list[str]:
    """The words of a Bash command without simple git history commands (log, show…): their paths filter history."""
    if not isinstance(command, str):
        return []
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return command.split()
    words: list[str] = []
    segment: list[str] = []
    for token in [*tokens, ";"]:
        if token and set(token) <= SHELL_PUNCTUATION:
            if not git_history(segment):
                words += segment
            segment = []
            continue
        segment.append(token)
    return words


def git_history(words: list[str]) -> bool:
    """A simple command that is git with a history subcommand: assignments and global git options before it skipped."""
    rest = list(words)
    while rest and ENV_ASSIGNMENT.fullmatch(rest[0]):
        rest.pop(0)
    if not rest or os.path.basename(rest[0]) != "git":
        return False
    rest.pop(0)
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option in GIT_OPTIONS_WITH_VALUE and rest:
            rest.pop(0)
    return bool(rest) and rest[0] in GIT_HISTORY


FILE_KEYS = ("file_path", "notebook_path")
DIR_PATTERN_KEYS = {"Glob": "pattern", "Grep": "glob"}
WILDCARDS = re.compile(r"[*?\[{]")


def search_base(base: str, pattern) -> str:
    """The Grep/Glob search directory: base plus the fixed part of the pattern up to the first of `*?[{`."""
    if not isinstance(pattern, str) or not pattern:
        return base
    wildcard = WILDCARDS.search(pattern)
    if wildcard is None:
        return os.path.join(base, pattern)
    return os.path.join(base, pattern[:pattern.rfind("/", 0, wildcard.start()) + 1])


def event_paths(event: dict) -> list[Path]:
    """The paths of a call: file_path of the file tools; for Bash, the command words that exist on disk."""
    cwd = Path(event.get("cwd") or ROOT)
    name = event.get("tool_name")
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    if name == "Bash":
        words = command_words(tool_input.get("command"))
    elif name in DIR_PATTERN_KEYS:
        base = tool_input.get("path") or str(cwd)
        words = [search_base(base, tool_input.get(DIR_PATTERN_KEYS[name]))]
    else:
        words = [tool_input.get(key) for key in FILE_KEYS]
    paths = []
    for word in words:
        if not isinstance(word, str) or not word:
            continue
        path = (cwd / word).resolve()
        try:
            present = path.exists()
        except OSError:
            continue
        if (name != "Bash" or present) and path not in paths:
            paths.append(path)
    return paths


# A git worktree of the project: `.claude/worktrees/<name>` from the root of the main tree, with its own pages
WORKTREES = (".claude", "worktrees")


def tree_of(path: Path) -> Path:
    """The root of the tree the path lies in: a worktree `.claude/worktrees/<name>` (with `.git`) or the main one."""
    try:
        parts = path.relative_to(ROOT).parts
    except ValueError:
        return ROOT
    if len(parts) >= 3 and parts[:2] == WORKTREES:
        tree = ROOT.joinpath(*parts[:3])
        if (tree / ".git").exists():
            return tree
    return ROOT


def is_deliverable(path: Path) -> bool:
    """A path inside the project, not the root of its tree and not in the bundle of its tree: the wiki is read already."""
    if not path.is_relative_to(ROOT):
        return False
    tree = tree_of(path)
    return path != tree and not path.is_relative_to(tree / "docs" / "wiki")


def source_covers(page: Page, path: Path) -> bool:
    """The source equals the path or contains it; for a directory, it also lies inside it."""
    is_dir = path.is_dir()
    for resource in page.sources:
        source = (page.path.parent / resource).resolve()
        if source == path or source in path.parents or (is_dir and path in source.parents):
            return True
    return False


COMPACT_MARK = b'"subtype":"compact_boundary"'


def journal_of(event: dict) -> Path | None:
    """The journal of the calling agent: for a subagent (agent_id), `<transcript sans .jsonl>/subagents/agent-<id>.jsonl`."""
    transcript = event.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return None
    agent = event.get("agent_id")
    if agent is None:
        return Path(transcript)
    if not isinstance(agent, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", agent):
        return None
    return Path(transcript).with_suffix("") / "subagents" / f"agent-{agent}.jsonl"


def transcript_tail(path: Path | None) -> bytes:
    """The journal after the line of the last compact_boundary (all of it if there is no mark); no journal — empty."""
    if path is None:
        return b""
    try:
        data = path.read_bytes()
    except OSError:
        return b""
    mark = data.rfind(COMPACT_MARK)
    if mark < 0:
        return data
    end = data.find(b"\n", mark)
    return b"" if end < 0 else data[end + 1:]


# A page the agent has already seen: a Read by file_path or a line of an earlier hint `\n- path — ` in the journal
SEEN_READ = re.compile(rb'"file_path"\s*:\s*"((?:[^"\\]|\\.)*\.md)"')
# The moment a Claude Code journal line was written: a page changed later (an edit, a branch switch) is hinted again
STAMP = re.compile(rb'"timestamp"\s*:\s*"([^"\\]+)"')
# A page hinted again after the agent saw it: it holds the old text
CHANGED_NOTE = "(changed since read — re-read)"
SEEN_HINT = re.compile(rb'\\n- ((?:\.claude/worktrees/[^/"\\]+/)?(?:docs/wiki/(?:[^"\\]|\\.)+?\.md|CLAUDE\.md)) (?:\xe2\x80\x94|\\u2014) ')


def unescape(raw: bytes) -> str | None:
    """A JSON string value without the quotes: \\uXXXX, \\" and non-ASCII text."""
    try:
        return json.loads(b'"' + raw + b'"')
    except ValueError:
        return None


def stamp_moment(raw: bytes) -> float | None:
    try:
        return datetime.fromisoformat(raw.decode("ascii").replace("Z", "+00:00")).timestamp()
    except (UnicodeDecodeError, ValueError):
        return None


def seen_pages(tail: bytes) -> dict[str, float]:
    """Page paths from the root the agent has already seen, and the last moment it saw each one.

    The moment is the timestamp of the last journal line with one, up to the end of the line of the find; with no such
    line the moment is unknown, `inf`: the page counts as seen whatever happens to it later. A path in someone else's
    output does not silence a page.
    """
    stamps = [(match.start(), match[1]) for match in STAMP.finditer(tail)]
    positions = [position for position, _ in stamps]
    moments: dict[int, float] = {}
    prefix = ROOT.as_posix() + "/"
    seen: dict[str, float] = {}
    for pattern in (SEEN_READ, SEEN_HINT):
        for match in pattern.finditer(tail):
            value = unescape(match[1])
            if value is None:
                continue
            key = value[len(prefix):] if value.startswith(prefix) else value
            end = tail.find(b"\n", match.end())
            if end < 0:
                end = len(tail)
            if end not in moments:
                last = bisect.bisect_left(positions, end) - 1
                moment = stamp_moment(stamps[last][1]) if last >= 0 else None
                moments[end] = math.inf if moment is None else moment
            seen[key] = max(seen.get(key, -math.inf), moments[end])
    return seen


def page_changed_at(path: Path, moment: float) -> bool:
    """The file changed after the moment the agent saw it: an edit or a branch switch rewrote it."""
    try:
        return path.stat().st_mtime > moment
    except OSError:
        return True


def readable_pages(tree: Path) -> list[Page]:
    """The pages of the tree's bundle whose header parses; a broken page gives no hint."""
    pages = []
    for page_path in page_paths(tree / "docs" / "wiki"):
        try:
            pages.append(read_page(page_path))
        except PageError:
            continue
    return pages


# HEAD moves of a tree: reflog entries (commit, HEAD@{moment}, subject), how many of the latest to look at
REFLOG_DEPTH = 20
REFLOG_LINE = re.compile(r"([0-9a-f]{40}) HEAD@\{(\d+)\} (.*)")
# The verified line of a header: its edit is the moment of a check, not the content of the page
VERIFIED_LINE = re.compile(r"verified:\s")
OWN_COMMIT = re.compile(r"commit(?: \((?:amend|initial)\))?:")
BUNDLE_PAGE = re.compile(r"docs/wiki/.+\.md")
REFLOG_CACHE: dict[Path, list[tuple[str, int, str]]] = {}


def tree_git(tree: Path, *args: str) -> str | None:
    """The output of git in the tree; a failure is None: the hook stays silent on what it cannot learn."""
    try:
        done = subprocess.run(["git", *args], cwd=tree, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def reflog(tree: Path) -> list[tuple[str, int, str]]:
    """The HEAD reflog entries of the tree, newest first: commit, moment (epoch seconds), subject; no answer — empty."""
    if tree not in REFLOG_CACHE:
        out = tree_git(tree, "log", "-g", "--date=unix", f"-n{REFLOG_DEPTH}", "--format=%H %gd %gs", "HEAD") or ""
        REFLOG_CACHE[tree] = [(m[1], int(m[2]), m[3]) for m in map(REFLOG_LINE.fullmatch, out.splitlines()) if m]
    return REFLOG_CACHE[tree]


def head_at(tree: Path, moment: float) -> str | None:
    """The HEAD commit of the tree at the moment, by its reflog; an entry older than the last REFLOG_DEPTH — None."""
    for commit, at, _ in reflog(tree):
        if at <= moment:
            return commit
    return None


def twin_moments(seen: dict[str, float]) -> dict[str, float]:
    """A page path from the root of its tree → the last moment the agent saw its copy in any worktree."""
    found: dict[str, float] = {}
    prefix = "/".join(WORKTREES) + "/"
    for key, moment in seen.items():
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].split("/", 1)
        if len(parts) == 2:
            found[parts[1]] = max(found.get(parts[1], -math.inf), moment)
    return found


def known_text(path: Path, moment: float, twins: dict[str, float]) -> bool:
    """The agent knows the current text of the page it saw at the moment.

    It does if it saw a copy of the page in a worktree later (edited it there, a merge brought that edit), if the file
    is not newer than the moment, or if the text differs from the HEAD commit of that moment (the reflog of the tree)
    only in the verified line.
    """
    tree = tree_of(path)
    relative = path.relative_to(tree).as_posix()
    if twins.get(relative, -math.inf) > moment:
        return True
    if not path.exists():
        return False
    if not page_changed_at(path, moment):
        return True
    old = head_at(tree, moment)
    if old is None:
        return False
    diff = tree_git(tree, "diff", "-U0", "--no-color", "--no-ext-diff", old, "--", relative)
    if diff is None:
        return False
    if not diff:
        # An empty diff is the text of old only if the file was there: git diff does not show an untracked file
        return tree_git(tree, "cat-file", "-e", f"{old}:{relative}") is not None
    for line in diff.splitlines():
        if line.startswith(("+++", "---")) or line[:1] not in "+-":
            continue
        if not VERIFIED_LINE.match(line[1:]):
            return False
    return True


def fresh_pages(tree: Path, seen: dict[str, float], changed: set[Path]) -> list[Page]:
    """The pages of the tree the agent has not seen, or saw before they changed; those go into changed."""
    pages = []
    twins = twin_moments(seen)
    for page in readable_pages(tree):
        key = page.path.relative_to(ROOT).as_posix()
        if key in seen:
            if known_text(page.path, seen[key], twins):
                continue
            changed.add(page.path)
        pages.append(page)
    return pages


def page_hint(page: Page, changed: bool) -> str:
    line = f"- {page.path.relative_to(ROOT).as_posix()} — {page.description}"
    if changed:
        line += f"\n  {CHANGED_NOTE}"
    return line


def tree_label(tree: Path) -> str:
    if tree == ROOT:
        return "the main tree"
    return f"tree {tree.relative_to(ROOT).as_posix()}/"


def switched_pages(tree: Path, seen: dict[str, float]) -> list[Path]:
    """Read pages of the tree that a checkout, merge, pull, reset or rebase changed after the agent saw them.

    An own commit (commit, commit (amend)) changes no page: the agent made the edit itself. A page in place changed if
    the agent does not know its text; a deleted one, if the agent saw it before the second of the reflog entry.
    """
    known = [moment for moment in seen.values() if moment != math.inf]
    if not known:
        return []
    oldest = min(known)
    twins = twin_moments(seen)
    entries = reflog(tree)
    found: list[Path] = []
    for number, (commit, moment, subject) in enumerate(entries[:-1]):
        if moment + 1 < oldest:
            break
        if OWN_COMMIT.match(subject):
            continue
        names = tree_git(tree, "diff", "--name-only", "--no-renames", entries[number + 1][0], commit)
        for name in (names or "").splitlines():
            path = tree / name
            key = path.relative_to(ROOT).as_posix()
            if path in found or key not in seen or not BUNDLE_PAGE.fullmatch(name):
                continue
            if path.exists() and known_text(path, seen[key], twins):
                continue
            # A reflog moment is whole seconds: what was seen in the same second came after the entry
            if not path.exists() and seen[key] >= moment:
                continue
            found.append(path)
    return found


def switch_block(tree: Path, seen: dict[str, float]) -> tuple[str, list[Path]]:
    lines = []
    shown = switched_pages(tree, seen)
    for path in shown:
        key = path.relative_to(ROOT).as_posix()
        if not path.exists():
            lines.append(f"- {key} — deleted")
            continue
        try:
            lines.append(page_hint(read_page(path), changed=True))
        except PageError as error:
            lines.append(f"- {key} — header does not parse: {error}\n  {CHANGED_NOTE}")
    if not lines:
        return "", shown
    return "\n".join([f"wiki: HEAD moved in {tree_label(tree)} — pages read have changed:", *lines]), shown


# Loaded at the session start from the main tree: CLAUDE.md and the docs/wiki catalog it includes
LOADED_AT_START = (("CLAUDE.md", "rules of the tree"), ("docs/wiki/index.md", "wiki catalog of the tree"))


def tree_note(tree: Path, seen: dict[str, float]) -> str:
    """A worktree: files the session loaded at start from the main tree (CLAUDE.md, the catalog) are different here."""
    lines = []
    for name, what in LOADED_AT_START:
        mine = tree / name
        if not mine.is_file():
            continue
        main = ROOT / name
        if main.is_file() and main.read_bytes() == mine.read_bytes():
            continue
        key = mine.relative_to(ROOT).as_posix()
        if key in seen and not page_changed_at(mine, seen[key]):
            continue
        lines.append(f"- {key} — {what}")
    if not lines:
        return ""
    label = tree.relative_to(ROOT).as_posix() + "/"
    return "\n".join([f"wiki: tree {label} differs from what the session loaded from the main tree at start, re-read:",
                      *lines])


def hint_for(event: dict) -> str:
    """The hint text for a PostToolUse event; empty — nothing to hint.

    Blocks in order: a worktree whose CLAUDE.md and catalog differ from the ones loaded; a HEAD move (Bash) with the
    read pages it changed; the pages for the touched paths.
    """
    journal = journal_of(event)
    seen = seen_pages(transcript_tail(journal))
    for key, moment in state_seen(journal).items():
        seen[key] = max(seen.get(key, -math.inf), moment)
    touched = event_paths(event)
    cwd = Path(event.get("cwd") or ROOT).resolve()
    pages_of: dict[Path, list[Page]] = {}
    changed: set[Path] = set()
    blocks = []
    given: set[Path] = set()
    trees = list(dict.fromkeys(tree_of(path) for path in [cwd, *touched]))
    for tree in trees:
        if tree != ROOT:
            note = tree_note(tree, seen)
            if note:
                blocks.append(note)
    if event.get("tool_name") == "Bash":
        for tree in trees:
            block, shown = switch_block(tree, seen)
            if block:
                blocks.append(block)
                given.update(shown)
    for path in touched:
        if not is_deliverable(path):
            continue
        tree = tree_of(path)
        if tree not in pages_of:
            pages_of[tree] = fresh_pages(tree, seen, changed)
        matched = [page for page in pages_of[tree] if page.path not in given and source_covers(page, path)]
        given.update(page.path for page in matched)
        lines = [page_hint(page, page.path in changed) for page in matched]
        if lines:
            shown = path.relative_to(ROOT).as_posix() + ("/" if path.is_dir() else "")
            blocks.append(f"wiki: pages for {shown}:\n" + "\n".join(lines))
    return "\n\n".join(blocks)


# Delivery state inside one REPL script: the Claude Code journal gets the calls and hints of a script only when it ends.
# A record "<journal tag>\t<moment>\t<path>" holds while the journal is unchanged (size and mtime)
STATE_ENV = "WIKI_DELIVER_STATE"
# An own edit of a page (Edit, Write): a formatter may rewrite the file after the hook — the moment with a margin
WRITE_GRACE = 5.0
FILE_TOOLS = ("Read", "Edit", "Write", "NotebookEdit")
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit")
HINT_LINE = re.compile(r"- (.+?) — ")


def state_file(journal: Path | None) -> Path | None:
    if journal is None:
        return None
    base = os.environ.get(STATE_ENV) or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "superpowers", "wiki-deliver")
    return Path(base) / hashlib.sha256(str(journal).encode()).hexdigest()[:32]


def journal_tag(journal: Path | None) -> str | None:
    try:
        stat = os.stat(journal)
    except (OSError, TypeError, ValueError):
        return None
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def state_seen(journal: Path | None) -> dict[str, float]:
    """What the hook hinted and what the agent read and edited since the journal last changed."""
    path = state_file(journal)
    tag = journal_tag(journal)
    seen: dict[str, float] = {}
    if path is None or tag is None:
        return seen
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return seen
    for line in lines:
        parts = line.split("\t", 2)
        if len(parts) != 3 or parts[0] != tag:
            continue
        try:
            moment = float(parts[1])
        except ValueError:
            continue
        seen[parts[2]] = max(seen.get(parts[2], -math.inf), moment)
    return seen


def state_record(journal: Path | None, found: dict[str, float]) -> None:
    """Writes the records with the journal tag; records of earlier tags are stale, the file is rewritten without them."""
    path = state_file(journal)
    tag = journal_tag(journal)
    if path is None or tag is None or not found:
        return
    kept = [f"{tag}\t{moment}\t{key}" for key, moment in state_seen(journal).items() if key not in found]
    kept += [f"{tag}\t{moment}\t{key}" for key, moment in found.items()]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def state_found(event: dict, text: str) -> dict[str, float]:
    """The pages of the hint and the *.md files the agent read or edited with this call, with the moment."""
    now = time.time()
    found: dict[str, float] = {}
    for line in text.splitlines():
        match = HINT_LINE.match(line)
        if match:
            found[match[1]] = now
    if event.get("tool_name") in FILE_TOOLS:
        grace = WRITE_GRACE if event.get("tool_name") in WRITE_TOOLS else 0.0
        for path in event_paths(event):
            if path.suffix == ".md" and path.is_relative_to(ROOT):
                found[path.relative_to(ROOT).as_posix()] = now + grace
    return found


def deliver() -> int:
    """PostToolUse hook: a JSON event on stdin; any failure is silence and exit code 0."""
    try:
        event = json.loads(sys.stdin.read())
        text = hint_for(event)
    except Exception:
        return 0
    try:
        state_record(journal_of(event), state_found(event, text))
    except Exception:
        pass
    if text:
        output = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        print(json.dumps(output, ensure_ascii=False))
    return 0


COMMANDS = {"index": index, "check": check, "deliver": deliver}


def main(argv: list[str]) -> int:
    names = ", ".join(COMMANDS)
    try:
        if not argv:
            raise PageError(f"wiki.py: a command is required ({names})")
        if argv[0] not in COMMANDS:
            raise PageError(f"wiki.py: unknown command {argv[0]} ({names})")
        return COMMANDS[argv[0]]()
    except PageError as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

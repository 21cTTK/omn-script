"""Normalize an Obsidian note for conversion. Usage: python normalize.py [all.md] [-o output.md]."""

import argparse
import re
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple


ALERT_TYPES = {
    "NOTE": "note info abstract summary tldr quote cite example",
    "TIP": "tip hint success check done",
    "IMPORTANT": "important todo question help faq",
    "WARNING": "warning attention",
    "CAUTION": "caution failure fail missing danger error bug",
}
ALERT = {alias: kind for kind, aliases in ALERT_TYPES.items() for alias in aliases.split()}
CALLOUT = re.compile(r"^((?:[ \t]*>[ \t]*)+)\[!([\w-]+)\]")
LIST_TAG = re.compile(r"^((?:[ \t]*>[ \t]*)*[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+)(?:!|udst/)(?:[ \t]+|$)")
FENCE = re.compile(r"^(?:[ \t]*>[ \t]*)*[ \t]*(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^( {0,3})(#{1,5})([ \t]+)(.*)$")


class Heading(NamedTuple):
    index: int
    start: int
    title: str
    parents: tuple[str, ...]


def qualify_duplicates(lines: list[str], headings: list[Heading]) -> None:
    """Use the shortest distinguishing ancestor path; number same-parent duplicates."""
    counts = Counter(h.title for h in headings)
    pending = [h for h in headings if counts[h.title] > 1]
    occupied = set(counts)

    def qualify(h: Heading, name: str) -> None:
        line = lines[h.index]
        lines[h.index] = line[:h.start] + name + line[h.start + len(h.title):]
        occupied.add(name)

    for depth in range(1, max((len(h.parents) for h in pending), default=0) + 1):
        names = {h: " - ".join((*h.parents[-depth:], h.title)) for h in pending}
        occurrences = Counter(names.values())
        pending = []
        for h, name in names.items():
            if occurrences[name] == 1 and name not in occupied:
                qualify(h, name)
            else:
                pending.append(h)

    serials = Counter()
    for h in pending:
        name = " - ".join((*h.parents, h.title))
        while True:
            serials[name] += 1
            numbered = f"{serials[name]} - {name}"
            if numbered not in occupied:
                qualify(h, numbered)
                break


def normalize(text: str) -> str:
    """Apply only the four normalization rules, retaining the input's line endings."""
    lines = text.splitlines(keepends=True)
    headings = []
    ancestors = []
    fence = ""
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        marker = FENCE.match(body)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker and not (marker[1][0] == "`" and "`" in marker[2]):
            fence = marker[1]
            continue

        if re.fullmatch(r"_{3,}\s*", body):
            body = "---"
        else:
            body = LIST_TAG.sub(r"\1", body)
            body = CALLOUT.sub(lambda m: f"{m[1]}[!{ALERT.get(m[2].lower(), 'NOTE')}]", body)
        lines[index] = body + ending

        # ATX level six is a Point in this note's format, outside the heading tree.
        match = HEADING.match(body)
        if match:
            level = len(match[2])
            title = re.sub(r"[ \t]+(?:#+|\^[\w-]+)$", "", match[4].rstrip())
            while ancestors and ancestors[-1][0] >= level:
                ancestors.pop()
            if title:
                headings.append(Heading(index, match.start(4), title, tuple(t for _, t in ancestors)))
            ancestors.append((level, title))

    qualify_duplicates(lines, headings)
    return "".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=Path(__file__).with_name("all.md"))
    parser.add_argument("-o", "--output", type=Path, help="write to this path (default: standard output)")
    args = parser.parse_args()
    data = args.source.read_bytes()
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    result = bom + normalize(data.decode("utf-8-sig")).encode("utf-8")
    if args.output:
        args.output.write_bytes(result)
    else:
        sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()

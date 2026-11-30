"""Convert an Obsidian note to an article and PDF with XeLaTeX.

    python convert.py                         # normalizes all.md in memory and builds tex/main.pdf
    python convert.py other.md --out-dir out
    python convert.py normalized.md --tex-only
    python convert.py --no-card-images        # compact definitions, clickable link icons
    python convert.py --attachment-dir "Note Images"

Requires Python 3.10+, markdown-it-py, Pillow, Pygments, and the XeLaTeX
packages used in tex/preamble.tex. Keep img/ beside the Markdown source.
Older exports with only attachment/ are also supported.
SVG attachments additionally use resvg-py (python -m pip install resvg-py).
The folder option selects an existing directory beside the note. Links starting
with img/, attachment/, or the selected name work without editing the Markdown.
The first build creates an editable preamble if the output folder has none.
"""

import argparse
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from unicodedata import east_asian_width
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from PIL import Image, ImageOps
from PIL.PngImagePlugin import PngInfo

from pygments import highlight
from pygments.formatters.latex import LatexFormatter
from pygments.lexer import RegexLexer
from pygments.lexers import get_lexer_by_name
from pygments.style import Style
from pygments.token import Comment, Generic, Keyword, Name, Number, Operator, Punctuation, String, Text
from pygments.util import ClassNotFound

sys.dont_write_bytecode = True
from normalize import normalize


class NoteCodeStyle(Style):
    """Light, print-friendly colors for the token groups Obsidian highlights."""

    styles = {
        Comment: "#66737f",
        Keyword: "#754ba5",
        Keyword.Type: "#176e78",
        String: "#277442",
        String.Escape: "#a34b18",
        Number: "#aa4c19",
        Operator: "#365c80",
        Name.Builtin: "#176e78",
        Name.Function: "#89530d",
        Name.Class: "#176e78",
        Name.Tag: "#9e3350",
        Name.Attribute: "#805296",
        Name.Variable: "#8a3d52",
        Name.Constant: "#92551f",
        Generic.Inserted: "#247443",
        Generic.Deleted: "#ab3344",
        Generic.Heading: "bold #754ba5",
        Generic.Subheading: "#365c80",
        Generic.Strong: "bold",
        Generic.Emph: "italic",
    }


class StateDiagramLexer(RegexLexer):
    """Mermaid state diagrams used by the note."""

    tokens = {"root": [
        (r"%%[^\n]*", Comment.Single),
        (r"\b(?:stateDiagram(?:-v2)?|state|direction|note|end|as)\b", Keyword),
        (r"-->|<--|\[\*\]", Operator),
        (r'"[^"\n]*"', String),
        (r":", Punctuation),
        (r"\b\d+\b", Number),
        (r"[A-Za-z_]\w*", Name.Class),
        (r"\s+|.", Text),
    ]}


class PatternLexer(RegexLexer):
    """Highlight escapes, character classes, anchors and quantifiers."""

    tokens = {"root": [
        (r"\\.", String.Escape),
        (r"\[(?:\\.|[^]\\\n])*\]", String.Regex),
        (r"\{\d+(?:,\d*)?\}|[.^$*+?()|]", Operator),
        (r"/", Punctuation),
        (r"[^\\[\n.{^$*+?()|/]+|\n|.", Text),
    ]}


def code_style_tex():
    """Pygments token commands shared by the highlighted blocks."""
    return CODE_FORMATTER.get_style_defs() + "\n" + r"\VerbatimPygments{\PY}{\PY}"


CODE_FORMATTER = LatexFormatter(
    style=NoteCodeStyle,
    # fvextra wraps long tokens to the actual line width, including inside lists.
    verboptions=r"fontsize=\footnotesize,breaklines,breakanywhere,breakanywheresymbolpre={},breaksymbolleft={},breakautoindent=false,breakindent=0pt",
)


def render_code(language, source):
    """Return a page-breakable highlighted block. The source is ordinary text."""
    label = language.strip().lower().split(maxsplit=1)
    name = label[0] if label else "text"
    aliases = {
        "ascii": "text", "ascii-art": "text", "txt": "text",
        "wsl": "ini", "vimrc": "vim", "shell": "bash",
    }
    options = {"stripnl": False, "ensurenl": True, "tabsize": 4}
    if name == "mermaid":
        lexer = StateDiagramLexer(**options)
    elif name == "regex":
        lexer = PatternLexer(**options)
    else:
        try:
            lexer = get_lexer_by_name(aliases.get(name, name), **options)
        except ClassNotFound:
            lexer = get_lexer_by_name("text", **options)
    body = highlight(source, lexer, CODE_FORMATTER)
    return "\\begin{mdcodeblock}\n" + body + "\\end{mdcodeblock}\n"


# Link-card preview images are embedded in def.tex, so XeLaTeX works offline.


_PREVIEW_CACHE = Path(tempfile.gettempdir()) / "ysyx-mdtex-thumbnail-cache-v1"
_PREVIEW_LIMIT = 12 * 1024 * 1024


def _preview_key(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _preview_jpeg(url):
    """Decode a supplied thumbnail. Optional CairoSVG enables SVG previews on a fresh build."""
    _PREVIEW_CACHE.mkdir(exist_ok=True)
    key = _preview_key(url)
    cached = _PREVIEW_CACHE / (key + ".source")
    raster = _PREVIEW_CACHE / (key + ".jpg")
    if raster.is_file():
        data = raster.read_bytes()
        with Image.open(io.BytesIO(data)) as image:
            return data, image.size
    if cached.is_file():
        data = cached.read_bytes()
    else:
        request = urllib.request.Request(url, headers={"Accept": "image/*",
                                                     "User-Agent": "Mozilla/5.0 (compatible; MarkdownPDF/1.0)"})
        with urllib.request.urlopen(request, timeout=8) as response:
            data = response.read(_PREVIEW_LIMIT + 1)
        if not data or len(data) > _PREVIEW_LIMIT:
            raise ValueError("Preview image is empty or exceeds the size limit")
    if b"<svg" in data[:2048].lower():
        import cairosvg
        data = cairosvg.svg2png(bytestring=data, output_width=246, unsafe=False)
    with Image.open(io.BytesIO(data)) as source:
        if min(source.size) < 2:
            raise ValueError("Spacer image")
        image = ImageOps.exif_transpose(source)
        image.thumbnail((246, 150), Image.Resampling.LANCZOS)
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", image.size, "white")
        flat.paste(rgba, mask=rgba.getchannel("A"))
        buffer = io.BytesIO()
        flat.save(buffer, format="JPEG", quality=85, optimize=True)
        raster.write_bytes(buffer.getvalue())
        return buffer.getvalue(), image.size


def _preview_definition(url):
    try:
        data, (width, height) = _preview_jpeg(url)
    except (OSError, ValueError, ImportError, Image.DecompressionBombError):
        return ""
    key = _preview_key(url)
    scale = min(82 / width, 50 / height)
    w, h = f"{width * scale:.3f}", f"{height * scale:.3f}"
    hexdata = data.hex().upper()
    # Percent-newline wraps the source without inserting spaces into the PDF data.
    wrapped = "%\n".join(hexdata[i:i + 100] for i in range(0, len(hexdata), 100))
    return (
        f"% card-preview {key}\n"
        rf"\expandafter\def\csname cardpreview{key}\endcsname{{%" "\n"
        rf"\hbox to 82bp{{\hfil\vbox to 50bp{{\vfil\hbox to {w}bp{{%"
        "\n"
        rf"\vrule width 0pt height {h}bp depth 0pt\special{{pdf:literal q {w} 0 0 {h} 0 0 cm "
        rf"BI /W {width} /H {height} /BPC 8 /CS /RGB /F [/ASCIIHexDecode /DCTDecode] ID %" "\n"
        + wrapped + "> EI Q}\\hss}\\vfil}\\hfil}}\n% end-card-preview\n"
    )


def preview_definitions(image_urls, existing_tex=None):
    """Reuse the previous document's previews before reading the cache or downloading any URLs."""
    urls = sorted({url for url in image_urls if url and url.startswith(("https://", "http://"))})
    saved = {}
    if existing_tex and Path(existing_tex).is_file():
        previous = Path(existing_tex).read_text(encoding="utf-8")
        for match in re.finditer(r"^% card-preview ([a-f0-9]{64})\n.*?^% end-card-preview\n", previous, re.M | re.S):
            saved[match[1]] = match[0]
    missing = [url for url in urls if _preview_key(url) not in saved]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for url, definition in zip(missing, pool.map(_preview_definition, missing)):
            if definition:
                saved[_preview_key(url)] = definition
    return "\n".join(saved[_preview_key(url)] for url in urls if _preview_key(url) in saved)


def preview_tex(image_url):
    """Return the TeX thumbnail or a small link icon. The caller provides the hyperlink."""
    if not image_url or not image_url.startswith(("https://", "http://")):
        return r"\cardfallback{}"
    return rf"\mdthumbnail{{{_preview_key(image_url)}}}"


def card_excerpt(text, limit):
    """Keep generated card arguments short; TeX fits the excerpt to its actual font and width."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    prefix = text[:limit].rstrip()
    boundary = prefix.rfind(" ")
    if boundary >= limit - 16 and not text[limit].isspace():
        prefix = prefix[:boundary]
    return prefix.rstrip(" .,;:") + "…"


def table_cell_width(inline):
    """Estimate visible widths without counting link targets or formatting marks."""
    parts = []
    for node in inline.walk():
        if node.type in {"text", "code_inline"}:
            parts.append(node.content)
        elif node.type in {"math", "display_math"}:
            math = re.sub(r"\\(?:text|overline|mathrm|left|right)\b", "", node.content)
            math = re.sub(r"\\[A-Za-z]+", "M", math)
            parts.append(re.sub(r"[{}^_]", "", math))
        elif node.type in {"softbreak", "hardbreak"} or (
            node.type == "html_inline" and node.content.lower().startswith("<br")
        ):
            parts.append("\n")
    return max((
        sum(2 if east_asian_width(ch) in "WF" else 1 for ch in line)
        for line in "".join(parts).splitlines()
    ), default=0)


def render_table(table, render_cell):
    """Make a breakable booktabs table with widths relative to available space."""
    rows = [node for node in table.walk() if node.type == "tr"]
    if not rows:
        return ""
    header = rows[0]
    count = len(header.children)
    fractions = []
    for col in range(count):
        longest = max(table_cell_width(row.children[col].children[0]) for row in rows)
        # Cap prose so a single long explanation leaves room for its neighbors.
        fractions.append(min(70, max(4, longest)) ** 0.72)
    total = sum(fractions)
    directions = {
        "text-align:center": r"\centering",
        "text-align:right": r"\raggedleft",
    }
    columns = []
    for cell, weight in zip(header.children, fractions):
        alignment = directions.get(cell.attrs.get("style", ""), r"\RaggedRight")
        fraction = weight / total
        # The @{} ends remove outside glue; only the internal gaps remain.
        width = rf"\dimexpr {fraction:.6f}\linewidth-{2 * (count - 1) * fraction:.6f}\tabcolsep\relax"
        columns.append(rf">{{{alignment}\arraybackslash}}p{{{width}}}")
    lines = [
        r"\par\begingroup\small",
        r"\setlength{\LTpre}{\mdTableGap}\setlength{\LTpost}{\mdTableGap}",
        r"\setlength{\tabcolsep}{4pt}\renewcommand{\arraystretch}{1.18}",
        r"\begin{longtable}{@{}" + "".join(columns) + r"@{}}",
        r"\toprule",
    ]
    for index, row in enumerate(rows):
        cells = [render_cell(cell.children[0]) for cell in row.children]
        if index == 0:
            cells = [r"{\bfseries " + cell + "}" for cell in cells]
        lines.append(" & ".join(cells) + r" \\[0pt]")
        if index == 0:
            # longtable repeats the labels on continuation pages.
            lines.extend([r"\midrule", r"\endhead", r"\bottomrule",
                          r"\noalign{\vskip\mdCaptionGap}",
                          rf"\multicolumn{{{count}}}{{c}}{{\mdcaptiontext{{Tab.}}{{\thetable}}}} \\",
                          r"\endlastfoot"])
    lines.extend([r"\end{longtable}", r"\endgroup", ""])
    return "\n".join(lines)


TEX_CHARS = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "&": r"\&", "%": r"\%",
    "$": r"\$", "#": r"\#", "_": r"\_", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}",
    "\u200b": r"\allowbreak{}", "\ufe0f": "", "\u00a0": "~",
}
BLOCK_ID = re.compile(r"(?:^|[ \t]+)\^([\w-]+)[ \t]*$")
CITATION = re.compile(r"^>\s\*\*[^*]+\*\*(?:\([^)]+\))?:\s.+$")
ALERT_LINE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][+-]?[ \t]*(.*)$", re.I)
SUBPOINT = re.compile(r"^\*[^*]+\*:.+")
BARE_URL = re.compile(r"""https?://[^\s<>"'）]+""")
SECTIONS = ("part", "section", "subsection", "subsubsection", "paragraph", "point")
ROOT = Path(__file__).resolve().parent
DEFAULT_ATTACHMENT_DIR = "img"
LEGACY_ATTACHMENT_DIR = "attachment"
SVG_ZOOM = 3
SVG_DIGEST_KEY = "mdtex-svg-sha256"
SVG_ZOOM_KEY = "mdtex-svg-zoom"


def attachment_folder_name(name):
    """Accept one portable folder name that can also appear in a TeX graphics path."""
    if (not name or name != name.strip() or name.endswith(".")
            or re.search(r'[<>:"/\\|?*%{}#\x00-\x1f]', name)
            or PureWindowsPath(name).is_reserved()):
        raise argparse.ArgumentTypeError(
            'choose one folder name beside the note, such as "img" or "Note Images"')
    return name


def attachment_folder(source_path, requested=None):
    folder = source_path.parent / (requested or DEFAULT_ATTACHMENT_DIR)
    if requested is None and not folder.exists():
        legacy = source_path.parent / LEGACY_ATTACHMENT_DIR
        if legacy.is_dir():
            return legacy
    return folder


def render_svg_attachment(svg):
    """Create a sibling PNG, refreshing only PNGs previously generated by this script."""
    png = svg.with_suffix(".png")
    if png.is_symlink():
        raise ValueError(f"PNG output is a symbolic link: {png}")
    digest = hashlib.sha256(svg.read_bytes()).hexdigest()
    if png.exists():
        with Image.open(png) as existing:
            previous = existing.info.get(SVG_DIGEST_KEY)
            if previous is None or (previous == digest and existing.info.get(SVG_ZOOM_KEY) == str(SVG_ZOOM)):
                return False
    try:
        from resvg_py import svg_to_bytes
    except ImportError as error:
        raise RuntimeError(f"Rendering {svg.name} requires resvg-py. Install it with "
                           "'python -m pip install resvg-py'.") from error
    try:
        pixels = svg_to_bytes(svg_path=str(svg), resources_dir=str(svg.parent), zoom=SVG_ZOOM)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot render {svg}: {error}") from error
    metadata = PngInfo()
    metadata.add_text(SVG_DIGEST_KEY, digest)
    metadata.add_text(SVG_ZOOM_KEY, str(SVG_ZOOM))
    with tempfile.NamedTemporaryFile(dir=png.parent, suffix=".tmp", delete=False) as stream:
        staged = Path(stream.name)
    try:
        with Image.open(io.BytesIO(pixels)) as image:
            image.save(staged, format="PNG", pnginfo=metadata)
        staged.replace(png)
    finally:
        staged.unlink(missing_ok=True)
    return True


def prepare_svg_attachments(folder):
    """Scan local subfolders, excluding linked files and junctions."""
    if folder.resolve() != folder:
        raise ValueError(f"Attachment folder must be a real directory beside the note: {folder}")
    converted = 0
    for directory, subdirs, files in os.walk(folder):
        parent = Path(directory)
        subdirs[:] = sorted(name for name in subdirs if (parent / name).resolve() == parent / name)
        for name in sorted(files):
            svg = parent / name
            if svg.suffix.lower() == ".svg" and not svg.is_symlink() and svg.is_file():
                converted += render_svg_attachment(svg)
    return converted


def escape(value, *, wrap=False):
    """Escape as TeX text. Add invisible wrap points within long paths and commands."""
    words = re.split(r"(\s+)", value)
    parts = []
    for word in words:
        for i, char in enumerate(word):
            parts.append(TEX_CHARS.get(char, char))
            if wrap and i + 1 < len(word) and (len(word) > 15 or char in "/_.-=:"):
                parts.append(r"\allowbreak{}")
    return "".join(parts)


def url_arg(url):
    # External links in hyperref's nested arguments need ordinary TeX escaping.
    url = quote(url, safe="/:?&=%#@+;()!*~$,-._")
    return re.sub(r"([%&#_$])", r"\\\1", url)


def extension_rule(state, silent):
    """Protect math, wikilinks, HTML code spans, and Obsidian inline footnotes while parsing."""
    start = state.pos
    src = state.src
    end = state.posMax
    if src.startswith("![[", start):
        close = src.find("]]", start + 3, end)
        if close < 0:
            return False
        filename, _, alt = src[start + 3:close].partition("|")
        if Path(filename).suffix.lower() not in (".svg", ".png"):
            return False
        if not silent:
            token = state.push("image", "img", 0)
            token.attrSet("src", filename)
            token.content = alt
            token.meta["wiki_attachment"] = True
        state.pos = close + 2
        return True
    if src.startswith("[[", start):
        close = src.find("]]", start + 2, end)
        if close < 0:
            return False
        kind, content, finish = "wikilink", src[start + 2:close], close + 2
    elif src.startswith("<code>", start):
        close = src.find("</code>", start + 6, end)
        if close < 0:
            return False
        kind, content, finish = "code_inline", src[start + 6:close], close + 7
    elif src[start] == "$":
        delim = "$$" if src.startswith("$$", start) else "$"
        opening = start + len(delim)
        match = re.search(r"(?<!\\)" + re.escape(delim), src[opening:end])
        if not match or "\n\n" in src[opening:opening + match.start()]:
            return False
        close = opening + match.start()
        kind = "display_math" if delim == "$$" else "math"
        content, finish = src[opening:close], close + len(delim)
    elif src.startswith("^[", start):
        # MarkdownIt's label parser understands nested wikilinks and code spans.
        close = state.md.helpers.parseLinkLabel(state, start + 1)
        if close < 0:
            return False
        kind, content, finish = "inline_note", src[start + 2:close], close + 1
    else:
        return False
    if not silent:
        state.push(kind, "", 0).content = content
    state.pos = finish
    return True


def parser():
    md = MarkdownIt("commonmark").enable(["table", "strikethrough"])
    md.inline.ruler.before("text", "obsidian", extension_rule)
    return md


def math_tex(source):
    # MathJax accepts pt in \mspace; TeX uses \hspace for physical lengths.
    source = re.sub(r"\\mspace\{(-?[\d.]+(?:pt|em|ex|mm|cm))\}", r"\\hspace{\1}", source)
    # XeTeX's math alphabet has no CJK glyphs. \text uses the document CJK font.
    source = re.sub(r"([_^])\{([\u3400-\u9fff]+)\}", r"\1{\\text{\2}}", source)
    return source


def card_fields(body):
    """The embed plug-in stores one quoted metadata value per line."""
    fields = {}
    for line in body.splitlines():
        name, sep, value = line.partition(":")
        if sep:
            value = value.strip()
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1].replace(r'\"', '"')
            fields[name.strip()] = value
    return fields


def anchor_key(title):
    return re.sub(r"\s+", " ", title.strip()).casefold()


def heading_words(title):
    """Match headings with a changed status marker, punctuation, or emphasis."""
    return re.sub(r"[^\w]+", "", title).casefold()


class Article:
    def __init__(self, md, source, normalized, source_path, output, attachment_dir=None):
        self.md, self.source_path, self.output = md, source_path, output
        self.attachments = attachment_folder(source_path, attachment_dir)
        self.attachment_prefixes = {Path(DEFAULT_ATTACHMENT_DIR), Path(LEGACY_ATTACHMENT_DIR),
                                    Path(self.attachments.name)}
        self.root = SyntaxTreeNode(md.parse(normalized))
        self.lines = normalized.splitlines()
        original_lines = source.splitlines()
        self.targets = defaultdict(list)
        self.heading_aliases = defaultdict(set)
        self.heading_anchors = {}
        self.point_paragraphs = set()
        in_point = False
        for block in self.root.children:
            if block.type == "heading":
                in_point = block.tag == "h6"
            elif in_point and block.type == "paragraph":
                self.point_paragraphs.add(block.map[0])
        self.unresolved = set()
        self.card_images = []
        for node in self.root.walk():
            if node.type == "heading":
                line = node.map[0]
                title = node.children[0].content
                anchor = f"md-{line + 1}"
                self.heading_anchors[line] = anchor
                block_id = BLOCK_ID.search(title)
                if block_id:
                    self.targets["^" + block_id[1]].append((line, anchor))
                    title = title[:block_id.start()]
                # An unqualified source link may still refer to a renamed heading.
                old = re.sub(r"^ {0,3}#{1,6}\s+", "", original_lines[line]).strip()
                names = {title, re.sub(r"[\x60*_]", "", title), old}
                for name in names:
                    self.targets[anchor_key(name)].append((line, anchor))
                    self.heading_aliases[heading_words(name)].add(anchor)
            elif node.type == "fence" and node.info.strip() == "embed":
                self.card_images.append(card_fields(node.content).get("image", ""))

        # The Markdown bundle includes the original notes in src/. Some Points
        # lost their block IDs on export. Only restore a link if the old block
        # title identifies a single heading in the article.
        for draft in sorted((source_path.parent / "src").glob("*.md")):
            for match in re.finditer(r"^\*\*(.+?)\*\*:[ \t]+\^([\w-]+)[ \t]*$",
                                     draft.read_text(encoding="utf-8-sig"), re.M):
                anchors = self.heading_aliases.get(heading_words(match[1]), set())
                if len(anchors) == 1 and "^" + match[2] not in self.targets:
                    self.targets["^" + match[2]].append((0, next(iter(anchors))))

    def local_target(self, target, line):
        candidates = self.targets.get(anchor_key(target), [])
        if candidates:
            return min(candidates, key=lambda candidate: abs(candidate[0] - line))[1]
        aliases = self.heading_aliases.get(heading_words(target), set())
        return next(iter(aliases)) if len(aliases) == 1 else None

    def inline_fragment(self, source, line, *, cell=False):
        node = SyntaxTreeNode(self.md.parseInline(source)).children[0]
        return self.spans(node.children, line, cell=cell)

    def wiki(self, value, line):
        target, _, alias = value.partition("|")
        caption = alias or target.lstrip("#")
        label = self.inline_fragment(caption, line)
        if target.startswith("#"):
            dest = self.local_target(target[1:], line)
            if dest:
                return rf"\internallink{{{dest}}}{{{label}}}"
        else:
            # The exporter replaced attachment names with their digest. SVGs
            # converted to PNG retain the digest of the original filename.
            digest = hashlib.md5(target.encode("utf-8")).hexdigest()
            candidates = []
            if Path(target).suffix.lower() in (".png", ".svg"):
                candidates.append(self.image_path(target, wiki=True))
            for ext in (".png", Path(target).suffix):
                candidates.append(self.attachments / (digest + ext))
            for image in candidates:
                if image.is_file():
                    path = Path(os.path.relpath(image, self.output)).as_posix()
                    return rf"\href{{run:{url_arg(path)}}}{{\obsidianlink{{{label}}}}}"
            uri = "obsidian://open?file=" + quote(target, safe="")
            return rf"\href{{{url_arg(uri)}}}{{\obsidianlink{{{label}}}}}"
        self.unresolved.add((line + 1, target))
        return rf"\obsidianlink{{{label}}}"

    def image_path(self, filename, *, wiki=False):
        parts = Path(filename).parts
        if parts and Path(parts[0]) in self.attachment_prefixes:
            parts = parts[1:]
        elif not wiki:
            local = (self.source_path.parent / filename).resolve()
            if len(parts) != 1 or local.exists() or Path(filename).suffix.lower() not in (".svg", ".png"):
                return local
        path = self.attachments.joinpath(*parts).resolve()
        if not path.is_relative_to(self.attachments):
            raise ValueError(f"Attachment link leaves {self.attachments.name}: {filename}")
        if path.suffix.lower() == ".svg":
            return path.with_suffix(".png")
        return path

    def attachment_href(self, url):
        """Open note-relative attachment links from the PDF's output directory."""
        parts = urlsplit(url)
        file = Path(unquote(parts.path))
        if (parts.scheme or parts.netloc or not file.parts
                or Path(file.parts[0]) not in self.attachment_prefixes):
            return url
        path = self.image_path(str(file))
        relative = Path(os.path.relpath(path, self.output)).as_posix()
        return "run:" + relative + ("#" + parts.fragment if parts.fragment else "")

    def image(self, node, link=None):
        wiki = node.meta.get("wiki_attachment", False)
        filename = node.attrs["src"] if wiki else unquote(node.attrs["src"])
        path = self.image_path(filename, wiki=wiki)
        alt = node.content.strip()
        specified = re.fullmatch(r"(\d+)(?:\s*[x×]\s*\d+)?", alt)
        if specified:
            width = int(specified[1])
            if not path.is_file():
                raise FileNotFoundError(path)
        else:
            with Image.open(path) as image:
                width = image.width
                if SVG_DIGEST_KEY in image.info:
                    width /= float(image.info[SVG_ZOOM_KEY])
        factor = f"{min(width / 680, 1):.5f}".rstrip("0").rstrip(".")
        relative = Path(os.path.relpath(path, self.output)).as_posix()
        if any(c in relative for c in "{}%\n\r"):
            raise ValueError(f"Unsupported TeX graphic filename: {relative}")
        args = "{" + factor + "}{\\detokenize{" + relative + "}}"
        return (r"\mdlinkedimage{" + url_arg(link) + "}" if link else r"\mdimage") + args

    def spans(self, nodes, line, *, cell=False, linked=False):
        result = []
        for n in nodes:
            typ = n.type
            if typ == "text":
                if linked:
                    result.append(escape(n.content, wrap=True))
                else:
                    start = 0
                    for m in BARE_URL.finditer(n.content):
                        result.append(escape(n.content[start:m.start()]))
                        url = m[0].rstrip(".,")
                        result.append(rf"\weblink{{{url_arg(url)}}}{{{escape(url, wrap=True)}}}")
                        start = m.start() + len(url)
                    result.append(escape(n.content[start:]))
            elif typ in ("strong", "em", "s"):
                command = {"strong": "textbf", "em": "emph", "s": "sout"}[typ]
                interior = self.spans(n.children, line, cell=cell, linked=linked)
                result.append(f"\\{command}{{{interior}}}")
            elif typ == "code_inline":
                result.append(r"\code{" + escape(n.content, wrap=True) + "}")
            elif typ == "image":
                result.append(self.image(n))
            elif typ == "link":
                url = self.attachment_href(n.attrs["href"])
                if len(n.children) == 1 and n.children[0].type == "image":
                    result.append(self.image(n.children[0], link=url))
                else:
                    interior = self.spans(n.children, line, cell=cell, linked=True)
                    dest = self.local_target(unquote(url[1:]), line) if url.startswith("#") else None
                    if dest:
                        result.append(rf"\internallink{{{dest}}}{{{interior}}}")
                    else:
                        result.append(rf"\weblink{{{url_arg(url)}}}{{{interior}}}")
            elif typ == "wikilink":
                result.append(self.wiki(n.content, line))
            elif typ == "inline_note":
                result.append(r"\footnote{" + self.inline_fragment(n.content, line) + "}")
            elif typ in ("math", "display_math"):
                math = math_tex(n.content)
                result.append(r"\[" + math + r"\]" if typ == "display_math" and not cell else r"\(" + math + r"\)")
            elif typ == "softbreak":
                result.append(" ")
            elif typ == "hardbreak" or (typ == "html_inline" and n.content.lower() in ("<br>", "<br/>", "<br />")):
                result.append(r"\newline{}" if cell else "\n\\par\n")
            elif typ == "html_inline":
                tags = {"<u>": r"\uline{", "</u>": "}"}
                result.append(tags.get(n.content, escape(n.content)))
            else:
                raise ValueError(f"Unsupported inline {typ} near line {line + 1}")
        return "".join(result)

    def card(self, body):
        fields = card_fields(body)
        url = fields.get("url", "")
        domain = urlsplit(url).netloc
        args = [url_arg(url), escape(card_excerpt(fields.get("title", ""), 110), wrap=True),
                escape(card_excerpt(fields.get("description", ""), 220), wrap=True),
                escape(domain), preview_tex(fields.get("image", ""))]
        return r"\mdembed" + "".join("{" + arg + "}" for arg in args) + "\n"

    def block(self, node):
        typ = node.type
        if typ == "paragraph":
            line = node.map[0]
            inline = node.children[0]
            prose = self.spans(inline.children, line)
            # Apply first-line indentation only to body prose. Lists and
            # special blocks retain their own indentation and margins.
            subpoint = node.parent.type == "root" and SUBPOINT.match(inline.content)
            if subpoint or line in self.point_paragraphs:
                indent = r"\mdSubpointIndent" if subpoint else r"\mdPointIndent"
                return rf"\begin{{mdprose}}{{{indent}}}" + "\n" + prose + "\n\\end{mdprose}\n\n"
            return prose + "\n\n"
        if typ == "heading":
            line = node.map[0]
            title = BLOCK_ID.sub("", node.children[0].content)
            content = self.inline_fragment(title, line)
            command = SECTIONS[int(node.tag[1:]) - 1]
            return f"\\{command}{{{content}}}\\label{{{self.heading_anchors[line]}}}\n\n"
        if typ in ("fence", "code_block"):
            if node.info.strip() == "embed":
                return self.card(node.content)
            return render_code(node.info, node.content) + "\n"
        if typ == "table":
            def cell(inline):
                return self.spans(inline.children, node.map[0], cell=True)
            return render_table(node, cell) + "\n"
        if typ in ("bullet_list", "ordered_list"):
            env = "itemize" if typ == "bullet_list" else "enumerate"
            start = node.attrs.get("start", 1)
            options = f"[start={start}]" if env == "enumerate" and int(start) != 1 else ""
            return f"\\begin{{{env}}}{options}\n{self.blocks(node.children)}\\end{{{env}}}\n\n"
        if typ == "list_item":
            return "\\item " + self.blocks(node.children).lstrip("\n")
        if typ == "blockquote":
            line = node.map[0]
            first, *others = node.children
            if first.type == "paragraph":
                marker, _, rest = first.children[0].content.partition("\n")
                match = ALERT_LINE.fullmatch(marker)
                if match:
                    kind, title = match.groups()
                    title_tex = self.inline_fragment(title or kind.capitalize(), line)
                    content = self.inline_fragment(rest, line + 1) + "\n\n" if rest else ""
                    return rf"\begin{{mdalert}}{{{kind.upper()}}}{{{title_tex}}}" + "\n" + content + self.blocks(others) + "\\end{mdalert}\n\n"
            env = "mdcitation" if CITATION.match(self.lines[line]) else "mdquote"
            return f"\\begin{{{env}}}\n{self.blocks(node.children)}\\end{{{env}}}\n\n"
        if typ == "hr":
            return "\\mdrule\n\n"
        if typ == "html_block" and node.content.lower().strip() in ("<br>", "<br/>", "<br />"):
            return "\\par\\medskip\n\n"
        raise ValueError(f"Unsupported block {typ} at {node.map}")

    def blocks(self, nodes):
        return "".join(self.block(node) for node in nodes)

    def render(self, previews):
        title = next((n.children[0].content for n in self.root.children if n.type == "heading"), self.source_path.stem)
        definitions = "\n".join([
            "% Generated by convert.py. Layout settings are in preamble.tex.",
            r"\documentclass[11pt,a4paper]{article}", r"\input{preamble.tex}",
            code_style_tex(), previews,
            r"\hypersetup{pdftitle={" + escape(title) + "}}",
            r"\renewcommand{\mdrunningtitle}{" + escape(title) + "}", "",
        ])
        head = "\n".join([
            "% Generated by convert.py. Compile this file with XeLaTeX.",
            r"\input{def.tex}",
            r"\begin{document}", r"\pagenumbering{roman}",
            r"{\LARGE\bfseries " + escape(title) + r"\par}\medskip",
            r"\tableofcontents", r"\clearpage", r"\pagenumbering{arabic}", "",
        ])
        return definitions, head + self.blocks(self.root.children) + "\\end{document}\n"


def run_tex(command, cwd):
    proc = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed:\n" + "\n".join(log.splitlines()[-35:]))
    return log


def compile_pdf(build, output):
    """Resolve page numbers/bookmarks before embedding the note's large images once."""
    args = ["xelatex", "-no-pdf", "-no-shell-escape", "-interaction=nonstopmode",
            "-halt-on-error", "-file-line-error", f"-output-directory={build}", str(build / "main.tex")]
    previous = None
    for turn in range(1, 6):
        print(f"XeLaTeX pass {turn}", flush=True)
        run_tex(args, output)
        state = {p.suffix: p.read_bytes() for ext in ("aux", "toc", "out")
                 if (p := build / f"main.{ext}").exists()}
        if state == previous:
            break
        previous = state
    else:
        raise RuntimeError("Cross-references did not stabilize after five passes.")
    print("Writing PDF", flush=True)
    run_tex(["xdvipdfmx", "-q", "-o", str(build / "main.pdf"), str(build / "main.xdv")], output)



def prepare_preamble(output):
    """Seed the output style once, preferring the project's editable layout."""
    target = output / "preamble.tex"
    if target.is_file() and target.stat().st_size:
        return
    template = ROOT / "tex" / "preamble.tex"
    if template.is_file() and template.stat().st_size:
        shutil.copyfile(template, target)
    else:
        target.write_text(DEFAULT_PREAMBLE, encoding="utf-8", newline="\n")


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("source", type=Path, nargs="?", default=ROOT / "all.md")
    cli.add_argument("--out-dir", type=Path, default=ROOT / "tex")
    cli.add_argument("--attachment-dir", type=attachment_folder_name, metavar="NAME",
                     help=f'attachment folder beside the Markdown file (default: "{DEFAULT_ATTACHMENT_DIR}")')
    cli.add_argument("--tex-only", action="store_true", help="generate TeX without running XeLaTeX")
    cli.add_argument("--no-card-images", action="store_true",
                     help="omit thumbnail data and use a clickable link icon on every card")
    args = cli.parse_args()
    source_path, output = args.source.resolve(), args.out_dir.resolve()
    folder = attachment_folder(source_path, args.attachment_dir)
    if (args.attachment_dir or folder.exists()) and not folder.is_dir():
        cli.error(f"Attachment folder does not exist or is not a directory: {folder}")
    try:
        converted = prepare_svg_attachments(folder)
    except (ValueError, OSError, RuntimeError) as error:
        cli.exit(1, f"SVG conversion failed: {error}\n")
    if converted:
        print(f"Converted {converted} SVG attachment(s) to PNG in {folder}", flush=True)
    output.mkdir(parents=True, exist_ok=True)
    prepare_preamble(output)
    source = source_path.read_text(encoding="utf-8-sig")
    article = Article(parser(), source, normalize(source), source_path, output, folder.name)
    existing = output / "main.tex"
    defs = output / "def.tex"
    # Older exports stored the previews in main.tex. Reuse them during migration.
    previews = "" if args.no_card_images else preview_definitions(
        article.card_images, defs if defs.is_file() else existing)
    definitions, latex = article.render(previews)
    build = Path(tempfile.gettempdir()) / ("md-article-" + uuid.uuid4().hex)
    build.mkdir()
    try:
        (build / "def.tex").write_text(definitions, encoding="utf-8", newline="\n")
        if not args.tex_only:
            # Keep cwd at the output directory for relative graphics, while
            # loading this build's definitions before replacing the previous set.
            staged_def = (build / "def.tex").as_posix()
            staged = latex.replace(r"\input{def.tex}", rf"\input{{\detokenize{{{staged_def}}}}}", 1)
            (build / "main.tex").write_text(staged, encoding="utf-8", newline="\n")
            compile_pdf(build, output)
        (build / "main.tex").write_text(latex, encoding="utf-8", newline="\n")
        shutil.copy2(build / "main.tex", existing)
        shutil.copy2(build / "def.tex", defs)
        if not args.tex_only:
            shutil.copy2(build / "main.pdf", output / "main.pdf")
    finally:
        shutil.rmtree(build)
    if article.unresolved:
        print("Source wikilinks without a destination in this article:", file=sys.stderr)
        for line, target in sorted(article.unresolved):
            print(f"  {source_path.name}:{line}  {target}", file=sys.stderr)
    print(output / ("main.tex" if args.tex_only else "main.pdf"))


# Initial layout for a portable copy containing only the scripts, note, and attachments.
DEFAULT_PREAMBLE = r"""% XeLaTeX. The article class is selected by the main document.
% Layout controls. Each block gap applies above and below the entire block.
% Use pt, em, or a multiple of the current \baselineskip.
\newcommand{\mdPointBefore}{.85\baselineskip}
\newcommand{\mdPointAfter}{.35\baselineskip}
\newcommand{\mdPointIndent}{1.5em}     % First line of prose under a Point
\newcommand{\mdSubpointIndent}{\mdPointIndent}
\newcommand{\mdCodeGap}{.70\baselineskip}
\newcommand{\mdImageGap}{.70\baselineskip}
\newcommand{\mdTableGap}{.75\baselineskip}
\newcommand{\mdCitationGap}{.60\baselineskip}
\newcommand{\mdQuoteGap}{.60\baselineskip}
\newcommand{\mdAlertGap}{.70\baselineskip}
\newcommand{\mdCardGap}{.70\baselineskip}
\newcommand{\mdCaptionGap}{3pt}       % Between the object and its caption
\newcommand{\mdCardHeight}{72bp}      % Includes padding and the 50bp thumbnail

\usepackage{fontspec}
\defaultfontfeatures{Ligatures=TeX}
\usepackage[UTF8,scheme=plain,fontset=fandol]{ctex}
\IfFontExistsTF{Consolas}{\setmonofont{Consolas}[Scale=MatchLowercase,Ligatures=NoCommon]}{}
\IfFontExistsTF{SimSun}{%
  \xeCJKsetup{AutoFallBack=true}
  \setCJKfallbackfamilyfont{\CJKrmdefault}{SimSun}
  \setCJKfallbackfamilyfont{\CJKsfdefault}{SimSun}
  \setCJKfallbackfamilyfont{\CJKttdefault}{SimSun}
}{}
\usepackage[a4paper,top=2.5cm,bottom=2.5cm,left=2.4cm,right=2.4cm,headheight=15pt]{geometry}
\usepackage{amsmath,amssymb,graphicx,array,longtable,tabularx,booktabs,ragged2e}
\usepackage{enumitem,fancyhdr,needspace,xcolor,etoolbox}
\usepackage[normalem]{ulem}
\usepackage{fvextra}
\usepackage{tcolorbox}
\tcbuselibrary{skins,breakable}
\usepackage{newunicodechar}
\usepackage[unicode]{hyperref}
\usepackage{bookmark}

% Palette and link treatment from the BOM reference.
\definecolor{obsPurple}{HTML}{7A4FBF}
\definecolor{obsPurpleBg}{HTML}{F6F1FD}
\definecolor{linkBlue}{HTML}{1B5FA8}
\definecolor{ruleGray}{HTML}{9AA0A6}
\definecolor{codeBg}{HTML}{F0F0F0}
\definecolor{mdInk}{HTML}{24292F}
\definecolor{mdQuiet}{HTML}{59636E}
\definecolor{mdBorder}{HTML}{D1D9E0}
\definecolor{mdCodeBg}{HTML}{F6F8FA}
\hypersetup{colorlinks=false,allbordercolors=obsPurple,pdfborder={0 0 0.8},
  bookmarksdepth=4,bookmarksnumbered=true,pdfcreator={XeLaTeX}}
\urlstyle{same}
\DeclareRobustCommand{\weblink}[2]{\href{#1}{\textcolor{linkBlue}{\uline{#2}}}}
\DeclareRobustCommand{\obsidianlink}[1]{\textcolor{obsPurple}{\uline{#1}}}
\DeclareRobustCommand{\internallink}[2]{\hyperref[#1]{\obsidianlink{#2}}}

% Layout and headings. Paragraph is the fifth heading level, displayed on its
% own line. A Point keeps the separate counter and typography of the reference.
\setcounter{tocdepth}{4}
\setcounter{secnumdepth}{4}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.35em plus 0.08em minus 0.05em}
\setlength{\emergencystretch}{2.5em}
\raggedbottom
\renewcommand{\contentsname}{目录}
\makeatletter
\renewcommand{\paragraph}{\@startsection{paragraph}{4}{\z@}%
  {-1.4ex plus -.4ex minus -.2ex}{.6ex}{\normalfont\normalsize\bfseries}}
\newcounter{point}
\renewcommand{\thepoint}{P\arabic{point}}
\newenvironment{mdprose}[1]{\par\setlength{\parindent}{#1}\@afterindenttrue}{\par}
\newcommand{\point}[1]{%
  \par\addvspace{\mdPointBefore}\Needspace{\dimexpr3\baselineskip+\mdPointAfter\relax}%
  \refstepcounter{point}\noindent\textbf{\thepoint\hspace{.45em}#1}%
  \par\nobreak\addvspace{\mdPointAfter}}
\makeatother
\pagestyle{fancy}
\fancyhf{}
\providecommand{\mdrunningtitle}{YSYX 学习笔记}
\fancyhead[L]{\small\mdrunningtitle}
\fancyfoot[C]{\small\thepage}
\renewcommand{\headrulewidth}{0.4pt}
\fancypagestyle{plain}{\fancyhf{}\fancyfoot[C]{\small\thepage}\renewcommand{\headrulewidth}{0pt}}

% GitHub-style compact lists, with disc / ring / square for nested bullets.
\setlist{nosep,topsep=0.3em,itemsep=0.12em,parsep=0.08em,leftmargin=1.65em,labelsep=0.55em}
\setlist[itemize,1]{label=\textbullet}
\setlist[itemize,2]{label=\(\circ\)}
\setlist[itemize,3]{label=\(\scriptscriptstyle\blacksquare\)}
\setlist[itemize,4]{label=\(\scriptscriptstyle\blacksquare\)}
\setlist[enumerate,1]{label=\arabic*.}
\setlist[enumerate,2]{label=\alph*.}
\setlist[enumerate,3]{label=\roman*.}
\newcolumntype{L}[1]{>{\RaggedRight\arraybackslash}p{#1}}
\renewcommand{\arraystretch}{1.25}
\setlength{\tabcolsep}{4pt}

% Small inline tokens use the reference's light grey background. Commands
% longer than a third of a line use ordinary text flow, including in tables.
\newsavebox{\mdcodesample}
\DeclareRobustCommand{\code}[1]{\begingroup
  \ttfamily\small\sbox{\mdcodesample}{#1}%
  \ifdim\wd\mdcodesample>.33\linewidth #1%
  \else\setlength{\fboxsep}{1.3pt}\colorbox{codeBg}{\usebox{\mdcodesample}}\fi
  \endgroup}
\newtcolorbox{mdcodeblock}{enhanced,breakable,frame hidden,
  colback=mdCodeBg,colupper=mdInk,arc=2pt,boxrule=0pt,boxsep=0pt,
  left=7pt,right=7pt,top=5pt,bottom=5pt,before skip=\mdCodeGap,after skip=\mdCodeGap}

% Each alert has a GitHub accent and a small line icon. Boxes repeat the
% vertical rule across page breaks. A custom callout title is supplied as #2.
\definecolor{alertNOTE}{HTML}{0969DA}
\definecolor{alertTIP}{HTML}{1A7F37}
\definecolor{alertIMPORTANT}{HTML}{8250DF}
\definecolor{alertWARNING}{HTML}{9A6700}
\definecolor{alertCAUTION}{HTML}{CF222E}
\tikzset{mdicon/.style={x=0.75em,y=0.75em,line width=0.72pt,line cap=round,line join=round,baseline=-0.1em}}
\newcommand{\mdiconNOTE}{\tikz[mdicon]{\draw (.5,.5) circle (.48);\draw (.5,.2)--(.5,.53);\fill (.5,.73) circle (.055);}}
\newcommand{\mdiconTIP}{\tikz[mdicon]{\draw (.32,.26)..controls (.32,.45) and (.12,.42)..(.13,.66) arc (180:0:.37)..controls (.87,.43) and (.67,.44)..(.67,.26)--cycle;\draw (.36,.11)--(.63,.11);}}
\newcommand{\mdiconIMPORTANT}{\tikz[mdicon]{\draw[rounded corners=.06em] (.06,.94)--(.94,.94)--(.94,.27)--(.39,.27)--(.13,.04)--(.13,.27)--(.06,.27)--cycle;\draw (.5,.78)--(.5,.58);\fill (.5,.43) circle (.045);}}
\newcommand{\mdiconWARNING}{\tikz[mdicon]{\draw[rounded corners=.06em] (.5,.97)--(.98,.08)--(.02,.08)--cycle;\draw (.5,.67)--(.5,.43);\fill (.5,.26) circle (.045);}}
\newcommand{\mdiconCAUTION}{\tikz[mdicon]{\draw (.3,.98)--(.7,.98)--(.98,.7)--(.98,.3)--(.7,.02)--(.3,.02)--(.02,.3)--(.02,.7)--cycle;\draw (.5,.78)--(.5,.46);\fill (.5,.26) circle (.05);}}
\tcbset{mdstripe/.style={enhanced,breakable,sharp corners,frame hidden,boxrule=0pt,boxsep=0pt,
  left=9pt,right=6pt,top=4pt,bottom=4pt}}
\newtcolorbox{mdalert}[2]{mdstripe,colback=white,borderline west={2.5pt}{0pt}{alert#1},
  before skip=\mdAlertGap,after skip=\mdAlertGap,
  before upper={\textcolor{alert#1}{\csname mdicon#1\endcsname\enspace\sffamily\bfseries #2}\par\nobreak\smallskip}}
\newtcolorbox{mdcitation}{mdstripe,colback=obsPurpleBg,borderline west={2.5pt}{0pt}{obsPurple},
  before skip=\mdCitationGap,after skip=\mdCitationGap}
\newtcolorbox{mdquote}{mdstripe,colback=white,colupper=mdQuiet,borderline west={3pt}{0pt}{mdBorder},
  before skip=\mdQuoteGap,after skip=\mdQuoteGap}
\newcommand{\mdcaptiontext}[2]{{\normalfont\footnotesize\sffamily\color{mdQuiet}#1~#2}}
\newcommand{\mdrule}{\par\addvspace{.55em}\noindent{\color{ruleGray}\rule{\linewidth}{.4pt}}\par\addvspace{.35em}}

% Keep the Markdown width even when a tall screenshot needs a second page.
\newsavebox{\mdimagebox}
\newdimen\mdfullheight
\newdimen\mdscaledheight
\newdimen\mdpanelheight
\newdimen\mdcliptop
\newdimen\mdclipbottom
\newcommand{\mdlinkedimage}[3]{%
  \par\addvspace{\mdImageGap}\begingroup\centering
  \sbox{\mdimagebox}{\includegraphics[width=#2\linewidth]{#3}}%
  \ifdim\ht\mdimagebox>\dimexpr\textheight-2\baselineskip-\mdCaptionGap\relax
    \mdscaledheight=\ht\mdimagebox
    \sbox{\mdimagebox}{\includegraphics{#3}}%
    \mdfullheight=\ht\mdimagebox
    \mdpanelheight=\mdfullheight
    \loop\ifdim\mdscaledheight>\dimexpr\textheight-2\baselineskip-\mdCaptionGap\relax
      \divide\mdpanelheight by 2\relax
      \divide\mdscaledheight by 2\relax
    \repeat
    \mdcliptop=0pt\relax
    \loop
      \mdclipbottom=\dimexpr\mdfullheight-\mdcliptop-\mdpanelheight\relax
      \ifdim\mdclipbottom<1sp\relax \mdclipbottom=0pt\relax\fi
      \edef\mdcrop{\noexpand\includegraphics[trim={0pt \the\mdclipbottom\space 0pt \the\mdcliptop},
        clip,width=#2\noexpand\linewidth]}%
      \noindent\mdcardlink{#1}{\mdcrop{#3}}\par
      \advance\mdcliptop by \mdpanelheight
    \ifdim\mdclipbottom>1sp \smallskip\repeat
  \else
    \mdcardlink{#1}{\usebox{\mdimagebox}}%
  \fi\par\nobreak\vskip\mdCaptionGap\relax
  \noindent\refstepcounter{figure}\mdcaptiontext{Fig.}{\thefigure}\par
  \endgroup\addvspace{\mdImageGap}}
\newcommand{\mdimage}[2]{\mdlinkedimage{}{#1}{#2}}

% Obsidian link preview. Both the thumbnail and the muted source link open the
% destination. Text-only previews expand to the full width of the card.
\newcommand{\mdcardlink}[2]{\ifstrempty{#1}{#2}{\href{#1}{#2}}}
\newcommand{\mdthumbnail}[1]{%
  \ifcsname cardpreview#1\endcsname\csname cardpreview#1\endcsname
  \else\cardfallback\fi}
\newcommand{\cardfallback}{%
  \begin{tikzpicture}[x=1bp,y=1bp,line cap=round,line join=round]
  \path[fill=mdCodeBg,draw=mdBorder,rounded corners=2bp] (0,0) rectangle (68,39);
  \begin{scope}[shift={(34,19.5)},rotate=40,draw=mdQuiet,line width=1.1bp]
    \draw[rounded corners=3bp] (-8,-3) rectangle (1,3);
    \draw[rounded corners=3bp] (-1,-3) rectangle (8,3);
  \end{scope}
  \end{tikzpicture}}
% Measure in the actual card font and column. A long excerpt keeps the
% longest prefix that fits its line allowance, followed by an ellipsis.
\ExplSyntaxOn
\box_new:N \l_md_excerpt_box
\int_new:N \l_md_low_int
\int_new:N \l_md_high_int
\int_new:N \l_md_mid_int
\cs_new_protected:Npn \md_measure_excerpt:n #1
  {
    \vbox_set:Nn \l_md_excerpt_box
      { \hsize=\linewidth \raggedright \parskip=0pt \noindent \strut #1\strut\par }
  }
\cs_new_protected:Npn \mdCardExcerpt #1#2
  {
    \par
    \md_measure_excerpt:n {#2}
    \dim_compare:nNnT { \box_ht:N \l_md_excerpt_box + \box_dp:N \l_md_excerpt_box }
      > { #1\baselineskip + 1pt }
      {
        \int_zero:N \l_md_low_int
        \int_set:Nn \l_md_high_int { \tl_count:n {#2} }
        \int_while_do:nNnn { \l_md_low_int } < { \l_md_high_int }
          {
            \int_set:Nn \l_md_mid_int
              { \int_div_truncate:nn { \l_md_low_int + \l_md_high_int + 1 } {2} }
            \md_measure_excerpt:n { \tl_range:nnn {#2}{1}{\l_md_mid_int} \ldots }
            \dim_compare:nNnTF { \box_ht:N \l_md_excerpt_box + \box_dp:N \l_md_excerpt_box }
              > { #1\baselineskip + 1pt }
              { \int_set:Nn \l_md_high_int { \l_md_mid_int - 1 } }
              { \int_set_eq:NN \l_md_low_int \l_md_mid_int }
          }
        \md_measure_excerpt:n { \tl_range:nnn {#2}{1}{\l_md_low_int} \ldots }
      }
    \box_use_drop:N \l_md_excerpt_box
  }
\ExplSyntaxOff
\newcommand{\mdcardtext}[4]{%
  \setlength{\parskip}{0pt}%
  {\sffamily\bfseries\color{mdInk}\mdCardExcerpt{1}{#2}}%
  \ifstrempty{#3}{}{{\small\mdCardExcerpt{2}{#3}}}%
  \ifstrempty{#4}{}{{\raggedright\footnotesize\sffamily\color{mdQuiet}%
    \noindent\mdcardlink{#1}{#4}\par}}}
\newcommand{\mdembed}[5]{%
  \begin{tcolorbox}[enhanced,colback=white,colframe=mdBorder,boxrule=.55pt,arc=3pt,boxsep=0pt,
    height=\mdCardHeight,valign=center,
    left=8pt,right=8pt,top=5pt,bottom=5pt,before skip=\mdCardGap,after skip=\mdCardGap]
  \ifstrempty{#5}{\mdcardtext{#1}{#2}{#3}{#4}}{%
    \begin{minipage}[c]{.71\linewidth}\mdcardtext{#1}{#2}{#3}{#4}\end{minipage}\hfill
    % XeTeX needs explicit link bounds for previews drawn by PDF literals.
    \begin{minipage}[c]{.26\linewidth}\raggedleft\setlength{\XeTeXLinkMargin}{0pt}%
      \mdcardlink{#1}{\XeTeXLinkBox{#5}}\end{minipage}}
  \end{tcolorbox}}

% A small set of status glyphs appears in the original note's lists and tables.
% Explicit vector marks also preserve their meanings on systems without emoji.
\DeclareRobustCommand{\mdstatus}[1]{\textcolor{#1}{\ensuremath{\bullet}}}
\newunicodechar{🟢}{\mdstatus{alertTIP}}
\newunicodechar{🔵}{\mdstatus{alertNOTE}}
\newunicodechar{🟡}{\mdstatus{orange}}
\newunicodechar{⚪}{\textcolor{mdQuiet}{\ensuremath{\circ}}}
\newunicodechar{✅}{\textcolor{alertTIP}{\ensuremath{\checkmark}}}
\newunicodechar{❌}{\textcolor{alertCAUTION}{\ensuremath{\times}}}
\newunicodechar{⚠}{\textcolor{alertWARNING}{\mdiconWARNING}}
\newunicodechar{️}{}% Emoji presentation selector
\newunicodechar{→}{\ensuremath{\rightarrow}}
\IfFontExistsTF{Segoe UI Symbol}{\newfontfamily\mdsymbols{Segoe UI Symbol}
  \newunicodechar{👽}{{\mdsymbols\symbol{"1F47D}}}}{}
\pdfstringdefDisableCommands{%
  \def\code#1{#1}\def\weblink#1#2{#2}\def\internallink#1#2{#2}\def\obsidianlink#1{#1}%
  \def\uline#1{#1}\def\sout#1{#1}%
  \def\mdstatus#1{}\def\allowbreak{}}
"""


if __name__ == "__main__":
    main()

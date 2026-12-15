"""The Markdown of an answer body (contract 9.1 `body`, 9.4, 9.5), read into a tree and written from it.

One structure for every path that touches a body: splitting it into claim units, building the answer from the claims
that passed and giving a stored answer again without what may not be shown. A body is never edited as a string: the
parser reads it, units are left out of the tree and the writer writes what is left, deciding every marker, indent,
blank line and escape itself. So leaving something out cannot change how the rest is read, and the positions of what
stays are known from the writing.

What the writer can write, and nothing else: paragraphs, headings, bullet, ordered and task lists, quotes, GFM
tables, code blocks (always fenced), thematic breaks; emphasis, strong, code spans and citations. A task list's
box is written as the text it is: its state is then part of what the item says, and is verified with it.
Anything else becomes text the reader sees, which is therefore verified like any text: a link is its label and its
address, an image its description, HTML and a reference definition the characters they are written with.
"""
import itertools
import re
import unicodedata
from dataclasses import dataclass, field, replace

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

# No reference definitions: a definition line is text the reader sees, and no `[1]` turns into a link to it.
_PARSER = MarkdownIt("commonmark", {"html": False}).enable("table").disable("reference")
# Addresses are written as text, exactly as the model wrote them.
_PARSER.normalizeLink = _PARSER.normalizeLinkText = lambda url: url
_PARSER.validateLink = lambda url: True

CITATION = re.compile(r'\[((?=[\d,\-\s]*\d)[\d,\-\s]+)\]')
# Not before a citation or a parenthesis: they belong to the sentence they follow.
_SENTENCE_END = re.compile(r'(?<=[.!?。])[ \t]+(?![\[(])|(?<=\d\])[ \t]+(?=[^\s(\[])')
_NUMBERING = re.compile(r"\d{1,3}[.)]")
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_QUOTES = re.compile(r"^(?:[ \t]*>)*")
_LANGUAGE = re.compile(r"[A-Za-z0-9+#.\-]{1,20}")
_MARKUP_ONLY = re.compile(r'^[\s|:\-*#>`_=~+.\\]*$')
# Characters of plain text that would be read as syntax anywhere in a line.
_INLINE_SYNTAX = re.compile(r"[\\`*\[]|(?<![^\W_])_|_(?![^\W_])|<(?!\s)|&(?=#|[A-Za-z0-9]|$)|~")
# What would open a block at the start of a line.
_LINE_SYNTAX = re.compile(r"#{1,6}(?=\s|$)|>|[-+](?=\s|$)|[-=]+[ \t]*$|[|:\-][|:\- \t]*$")
_LINE_NUMBER = re.compile(r"(\d{1,9})(?=[.)](?:\s|$))")


@dataclass(frozen=True)
class Atom:
    """A piece of inline text as written (`markdown`) and as read (`text`), or a citation marker."""
    markdown: str
    text: str
    cite: bool = False
    joined: bool = False  # inside formatting: a sentence is not split here
    code: bool = False  # a code span: its characters are the claim, not words
    synthetic: bool = False  # written by the reader of the model's text (a link's address), not found in it


@dataclass
class Unit:
    """What can be left out on its own: a sentence, a heading, a table row (or its header and rule), a code block."""
    index: int
    kind: str  # paragraph, heading, header, rule, row, code
    atoms: list[Atom] = field(default_factory=list)
    cells: list[list[Atom]] = field(default_factory=list)
    header: tuple[str, ...] | None = None  # a table row: the column labels of its table
    label_atoms: list[list[Atom]] = field(default_factory=list)  # and the same labels as the atoms they are made of
    level: int = 0
    newline: bool = False  # starts a line of its paragraph
    code: str = ""
    info: str = ""

    def every_atom(self) -> list[Atom]:
        return [*self.atoms, *(atom for cell in self.cells for atom in cell)]

    @property
    def marks(self) -> str:
        return "".join(atom.markdown for atom in self.every_atom() if atom.cite)

    @property
    def code_spans(self) -> list[str]:
        """The code spans written in the unit, its table's column labels included (their characters, the backticks
        aside)."""
        atoms = [*self.every_atom(), *(atom for label in self.label_atoms for atom in label)]
        return [atom.text.strip("`") for atom in atoms if atom.code]

    def _claim_parts(self) -> list[tuple[str, bool]]:
        """What the unit says, its citation markers aside, as (text, is code) pieces: a table row with its column
        labels, code as written. The claim the model is given and the key of its judgment are both made of these."""
        if self.kind == "code":
            return [(fenced(self.code), True)]
        if self.kind == "row":
            parts: list[tuple[str, bool]] = []
            for index, (label, cell) in enumerate(zip(self.label_atoms, self.cells, strict=False)):
                parts += [(", " if index else "", False), *_trimmed(label), (": ", False), *_trimmed(cell)]
            return parts
        return _trimmed(self.atoms)

    @property
    def claim(self) -> str:
        return "".join(text for text, _ in self._claim_parts())

    @property
    def key(self) -> str:
        """What makes two claims the same question for the model: the claim, its case, width and spacing aside, but
        never the characters of code, which mean what they are written as."""
        return f"{self.kind}:" + "".join(text if code else _fold(text) for text, code in self._claim_parts()).strip()


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold())


def _trimmed(atoms: list[Atom]) -> list[tuple[str, bool]]:
    parts = [(atom.text, atom.code) for atom in atoms if not atom.cite]
    if parts and not parts[0][1]:
        parts[0] = (parts[0][0].lstrip(), False)
    if parts and not parts[-1][1]:
        parts[-1] = (parts[-1][0].rstrip(), False)
    return parts


def _said(atoms: list[Atom]) -> str:
    return "".join(atom.text for atom in atoms if not atom.cite).strip()


@dataclass
class Block:
    kind: str  # paragraph, heading, code, table, list, quote, rule
    units: list[Unit] = field(default_factory=list)
    children: list["Block"] = field(default_factory=list)  # quote
    items: list["Item"] = field(default_factory=list)  # list
    ordered: bool = False
    tight: bool = True
    align: list[str] = field(default_factory=list)  # table: the delimiter of each column


@dataclass
class Item:
    number: int
    blocks: list[Block]


Line = list[tuple[str, int | None]]  # (text, the unit it is of; MARKER for a list item's marker)
MARKER = -1


@dataclass
class Chunk:
    """The written lines of a block (or of a part of a list)."""
    kind: str
    lines: list[Line]
    origin: int = 0  # which list


@dataclass
class Document:
    blocks: list[Block]
    units: list[Unit]

    def dependents(self, removed: set[int] | frozenset[int]) -> set[int]:
        """`removed` and what depends on it for its meaning. A heading gives the subject of everything under it (up
        to the next heading of its level or above), and a list item with text of its own that of its nested lists:
        without them, what is left would say the same words about another subject. Code cannot tell what still makes
        sense alone, so it does not decide that: the answer model is told to write each sentence with its own subject."""
        gone = set(removed)
        while True:
            before = len(gone)
            for scope in _scopes(self.blocks):
                _section(scope, gone)
            _nested(self.blocks, gone)
            if len(gone) == before:
                return gone

    def orphaned(self, claimed: set[int], removed: set[int] | frozenset[int]) -> set[int]:
        """The headings that title only removed content: the claims written under them, in the container the heading is
        in and up to the next heading of its level, subheadings included, are all in `removed`. `claimed`: the units
        that are claims; what is none (the questions appended to an answer) is no content of a section."""
        gone, found = set(removed), set()
        for scope in reversed(list(_scopes(self.blocks))):  # inner containers first: a heading in one may be left over nothing
            for position in range(len(scope) - 1, -1, -1):  # the last first: so may a subheading
                block = scope[position]
                if block.kind != "heading" or block.units[0].index in gone:
                    continue
                under = []
                for other in scope[position + 1:]:
                    if other.kind == "heading" and other.units[0].level <= block.units[0].level:
                        break
                    under += [unit.index for unit in _units_in(other) if unit.index in claimed]
                if under and gone.issuperset(under):
                    found.add(block.units[0].index)
                    gone.add(block.units[0].index)
        return found

    def locate(self, body: str) -> dict[int, tuple[int, int]] | None:
        """Where each unit is in `body`, a body that is not written as the writer writes it (an answer stored before):
        found by the characters the unit reads, in order. None when that cannot be done without a guess."""
        found, cursor = {}, 0
        for unit in self.units:
            atoms = unit.every_atom()
            if any(atom.synthetic for atom in atoms):
                return None
            needles = [unit.code] if unit.kind == "code" else [atom.text.strip() for atom in atoms if atom.text.strip()]
            start = None
            for needle in needles:
                at = body.find(needle, cursor)
                if at < 0:
                    return None
                start = at if start is None else start
                cursor = at + len(needle)
            if start is not None:
                found[unit.index] = (start, cursor)
        return found

    def write(self, removed: frozenset[int] | set[int] = frozenset(),
              mapping: dict[int, int] | None = None) -> tuple[str, dict[int, tuple[int, int]]]:
        """The body without the `removed` units and what depends on them (`dependents`), its citation numbers
        rewritten by `mapping` (numbers without one are left out), and where each written unit is in it."""
        gone = self.dependents(removed)
        body, spans = self._write(gone, mapping, plain=False)
        if parse(body)._write(set(), None, plain=False)[0] != body:
            # Formatting that would not read back as written (an emphasis left empty or unbalanced by what was
            # left out) is written as plain text.
            body, spans = self._write(gone, mapping, plain=True)
        return body, spans

    def _write(self, removed: set[int], mapping: dict[int, int] | None,
               plain: bool) -> tuple[str, dict[int, tuple[int, int]]]:
        lines = _Writer(removed, mapping, plain).sequence(self.blocks)
        body, spans, position = [], {}, 0
        for line in lines:
            for text, unit in line:
                if unit is not None and unit != MARKER:
                    start = spans.get(unit, (position, position))[0]
                    spans[unit] = (min(start, position), position + len(text))
                body.append(text)
                position += len(text)
            body.append("\n")
            position += 1
        return "".join(body[:-1]), spans


def _units_in(block: Block) -> list[Unit]:
    found = list(block.units)
    for child in block.children:
        found += _units_in(child)
    for item in block.items:
        for child in item.blocks:
            found += _units_in(child)
    return found


def _scopes(blocks: list[Block]):
    """The sequences of blocks that a heading's section is in: the body, a quote, a list item."""
    yield blocks
    for block in blocks:
        yield from _scopes(block.children)
        for item in block.items:
            yield from _scopes(item.blocks)


def _section(scope: list[Block], gone: set[int]) -> None:
    """What a removed heading of this container gives its subject to: the blocks after it, up to the next heading of its
    level or above, and the headings below it."""
    levels: list[int] = []
    for block in scope:
        if block.kind != "heading":
            if levels:
                gone.update(unit.index for unit in _units_in(block))
            continue
        unit = block.units[0]
        while levels and levels[-1] >= unit.level:
            levels.pop()
        if levels:
            gone.add(unit.index)
        if unit.index in gone:
            levels.append(unit.level)


def _nested(blocks: list[Block], gone: set[int]) -> None:
    """A list item whose own text is all gone takes its nested lists with it."""
    for block in blocks:
        _nested(block.children, gone)
        for item in block.items:
            own = [unit.index for child in item.blocks if child.kind != "list" for unit in _units_in(child)]
            if own and gone.issuperset(own):
                gone.update(unit.index for child in item.blocks if child.kind == "list"
                            for unit in _units_in(child))
            _nested(item.blocks, gone)


# --- reading ------------------------------------------------------------------------------------------------------


def parse(text: str) -> Document:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    reader = _Reader(text.split("\n"))
    blocks = reader.blocks(SyntaxTreeNode(_PARSER.parse(text)).children)
    return Document(blocks, reader.units)


def normalize(text: str) -> str:
    """An answer model's text as the writer writes it, and writes it again: the body that is verified and shown."""
    for _ in range(4):
        written = parse(text).write()[0]
        if written == text:
            break
        text = written
    return text


class _Reader:
    def __init__(self, lines: list[str]):
        self.lines = lines
        self.units: list[Unit] = []

    def unit(self, kind: str, **fields) -> Unit:
        unit = Unit(len(self.units), kind, **fields)
        self.units.append(unit)
        return unit

    def blocks(self, nodes) -> list[Block]:
        found: list[Block] = []
        for node in nodes:
            if node.type in ("paragraph", "heading"):
                atoms = _inline(node.children[0].children) if node.children else []
                if node.type == "heading":
                    if _said(atoms) or any(atom.cite for atom in atoms):
                        unit = self.unit("heading", atoms=_one_line(atoms), level=int(node.tag[1]))
                        found.append(Block("heading", [unit]))
                    continue
                lines = _lines(atoms)
                if lines and not _said(lines[0]) and found and found[-1].kind in ("code", "heading"):
                    # A line of citations right after a code block or a heading is the block's, whatever follows it
                    # in the same paragraph.
                    found[-1].units[-1].atoms += _cites(lines.pop(0))
                if units := self.sentences(lines):
                    found.append(Block("paragraph", units))
            elif node.type in ("fence", "code_block"):
                language = _LANGUAGE.match(node.info.strip()) if node.info else None
                if node.content.strip():
                    found.append(Block("code", [self.unit("code", code=node.content.rstrip("\n"),
                                                          info=language.group(0) if language else "")]))
            elif node.type in ("bullet_list", "ordered_list"):
                found.append(self.list_of(node))
            elif node.type == "blockquote":
                found.append(Block("quote", children=self.blocks(node.children)))
            elif node.type == "table":
                found.append(self.table(node))
            elif node.type == "hr":
                found.append(Block("rule"))
        return found

    def sentences(self, lines: list[list[Atom]]) -> list[Unit]:
        units: list[Unit] = []
        for line in lines:
            if units and not _said(line):  # a line of citations alone cites the sentence before it
                units[-1].atoms += _cites(line)
                continue
            for index, sentence in enumerate(_cited(_split(line))):
                units.append(self.unit("paragraph", atoms=sentence, newline=index == 0))
        return units

    def list_of(self, node) -> Block:
        ordered = node.type == "ordered_list"
        block = Block("list", ordered=ordered, tight=True)
        for number, item in enumerate(node.children, int(node.attrs.get("start", 1))):
            first = item.children[0] if item.children else None
            if first is not None and first.type == "paragraph":
                block.tight = block.tight and first.hidden
            block.items.append(Item(number, self.blocks(item.children)))
        return block

    def table(self, node) -> Block:
        head, *rest = node.children
        header = head.children[0]
        columns = [_one_line(_inline(cell.children[0].children if cell.children else [])) for cell in header.children]
        labels = tuple(_said(column) for column in columns)
        aligns = []
        for cell in header.children:
            style = str(cell.attrs.get("style", ""))
            aligns.append(":---:" if "center" in style else "---:" if "right" in style else
                          ":---" if "left" in style else "---")
        units = [self.unit("header", cells=columns), self.unit("rule", atoms=[])]
        for row in rest[0].children if rest else ():
            cells = [_one_line(_inline(cell.children[0].children if cell.children else []))
                     for cell in row.children]
            # Citations in a cell beyond the header's (after the last `|`) are dropped by the parser and the screen.
            written = _QUOTES.sub("", self.lines[row.map[0]]).strip().removeprefix("|")
            extra = re.split(r"(?<!\\)\|", written)[len(columns):]
            if cells:
                for inner in CITATION.findall(" ".join(extra)):
                    cells[-1] += [Atom(" ", " ", synthetic=True),
                                  Atom(f"[{inner}]", f"[{inner}]", cite=True, synthetic=True)]
            units.append(self.unit("row", cells=cells, header=labels, label_atoms=columns))
        return Block("table", units, align=aligns)


def _inline(nodes, joined: bool = False) -> list[Atom]:
    atoms: list[Atom] = []
    for node in nodes:
        if node.type == "text":
            atoms += _text(node.content, joined)
        elif node.type in ("softbreak", "hardbreak"):
            atoms.append(Atom("\n", "\n", joined=joined))
        elif node.type == "code_inline":
            pad = " " if node.content.startswith("`") or node.content.endswith("`") else ""
            written = f"{node.markup}{pad}{node.content}{pad}{node.markup}"
            atoms.append(Atom(written, f"`{node.content}`", joined=True, code=True))
        elif node.type in ("em", "strong"):
            mark = Atom(node.markup, "", joined=True)
            atoms += [mark, *_inline(node.children, True), mark]
        elif node.type == "link":
            label = _inline(node.children, True)
            address = str(node.attrs.get("href", ""))
            if _numbers(_said(label)):  # `[1](note)`: a citation followed by a parenthesis
                written = f"[{_said(label)}]"
                atoms.append(Atom(written, written, cite=True, joined=joined))
                atoms += [replace(atom, synthetic=True) for atom in _text(f"({address})", joined)]
                continue
            atoms += label
            if node.markup != "autolink" and address and address != _said(label):
                atoms += [Atom(" (", " (", joined=True, synthetic=True),
                          *[replace(atom, synthetic=True) for atom in _text(address, True)],
                          Atom(")", ")", joined=True, synthetic=True)]
        elif node.type == "image":
            atoms += [replace(atom, synthetic=True) for atom in _text(node.content, joined)]
    return atoms


def _text(text: str, joined: bool) -> list[Atom]:
    atoms, position = [], 0

    def plain(part: str) -> None:
        if not part:
            return
        written = _INLINE_SYNTAX.sub(lambda match: "\\" + match.group(0), part)
        atoms.append(Atom(written, part, joined=joined))

    for match in CITATION.finditer(text):
        plain(text[position:match.start()])
        atoms.append(Atom(match.group(0), match.group(0), cite=True, joined=joined))
        position = match.end()
    plain(text[position:])
    return atoms


def _cites(atoms: list[Atom]) -> list[Atom]:
    return [atom for atom in atoms if atom.cite]


def _lines(atoms: list[Atom]) -> list[list[Atom]]:
    lines: list[list[Atom]] = [[]]
    for atom in atoms:
        if atom.markdown == "\n" and not atom.joined:
            lines.append([])
        else:
            lines[-1].append(Atom(" ", " ", joined=True) if atom.markdown == "\n" else atom)
    return [line for line in lines if line]


def _one_line(atoms: list[Atom]) -> list[Atom]:
    return [Atom(" ", " ", joined=atom.joined) if atom.markdown == "\n" else atom for atom in atoms]


def _split(line: list[Atom]) -> list[list[Atom]]:
    """The sentences of a line: split where a sentence ends in its plain text, never inside formatting."""
    written = "".join(atom.markdown for atom in line)
    closed, position, depth = [], 0, []
    for atom in line:
        end = position + len(atom.markdown)
        if atom.joined:
            closed.append((position, end))
            if atom.markdown in ("*", "**", "_", "__") and not atom.text:  # an emphasis mark: a pair
                if depth and depth[-1][1] == atom.markdown:
                    closed.append((depth.pop()[0], end))
                else:
                    depth.append((position, atom.markdown))
        position = end
    cuts = [(0, 0)]
    for match in _SENTENCE_END.finditer(written):
        if any(start < match.end() and match.start() < end for start, end in closed):
            continue
        cuts.append(match.span())
    cuts.append((len(written), len(written)))
    pieces = [_slice(line, start, end) for (_, start), (end, _) in itertools.pairwise(cuts)]
    pieces = [piece for piece in pieces if "".join(atom.markdown for atom in piece).strip()]
    for index in range(len(pieces) - 2, -1, -1):  # a number alone ("2.") numbers what follows, it says nothing
        if _NUMBERING.fullmatch(_said(pieces[index])):
            pieces[index:index + 2] = [[*pieces[index], Atom(" ", " "), *pieces[index + 1]]]
    return pieces


def _cited(sentences: list[list[Atom]]) -> list[list[Atom]]:
    """A piece that says nothing of its own (citations, punctuation) belongs to the sentence before it, or, first of
    its line, to the one after."""
    found: list[list[Atom]] = []
    head: list[Atom] = []
    for sentence in sentences:
        if not is_markup_only(_said(sentence)):
            found.append([*head, *sentence])
            head = []
        elif found:
            found[-1] = [*found[-1], Atom(" ", " "), *sentence]
        else:
            head += [*sentence, Atom(" ", " ")]
    return found or ([head[:-1]] if head else [])


def _slice(atoms: list[Atom], start: int, end: int) -> list[Atom]:
    found, position = [], 0
    for atom in atoms:
        low, high = max(start - position, 0), min(end - position, len(atom.markdown))
        position += len(atom.markdown)
        if low >= high:
            continue
        if (low, high) == (0, len(atom.markdown)):
            found.append(atom)
        else:  # plain text, cut at a space (an escape and its character stay together)
            part = atom.markdown[low:high]
            found.append(Atom(part, _ESCAPE.sub(r"\1", part)))
    return found


# --- writing ------------------------------------------------------------------------------------------------------


class _Writer:
    def __init__(self, removed: set[int], mapping: dict[int, int] | None, plain: bool = False):
        self.removed = removed
        self.mapping = mapping
        self.plain = plain  # without emphasis marks

    def inline(self, atoms: list[Atom]) -> str:
        written = []
        cited = False  # after a marker, `(` would make a link of it and `:` a definition
        for atom in atoms:
            if self.plain and atom.joined and not atom.text and not atom.cite:
                continue  # an emphasis mark
            numbers = _numbers(atom.markdown[1:-1]) if atom.cite and self.mapping is not None else None
            if numbers is None:
                text = atom.markdown
                written.append("\\" + text if cited and text.startswith(("(", ":")) else text)
                cited = atom.cite
                continue
            kept = dict.fromkeys(self.mapping[number] for number in numbers if number in self.mapping)
            written += [f"[{number}]" for number in kept]
            cited = cited or bool(kept)
        return "".join(written).strip()

    def chunks(self, block: Block) -> list["Chunk"]:
        """(kind, lines) pieces of a block; none when nothing of it is left."""
        if block.kind == "rule":
            return [Chunk("rule", [[("---", None)]])]
        if block.kind == "quote":
            inner = self.sequence(block.children)
            return [Chunk("quote", [[(">" if not line else "> ", None), *line] for line in inner])] if inner else []
        if block.kind == "list":
            return self.listed(block)
        units = [unit for unit in block.units if unit.index not in self.removed]
        if block.kind == "table":
            return self.tabled(block, units)
        if block.kind == "paragraph":
            return self.paragraph(block)
        if not units:
            return []
        unit = units[0]
        if block.kind == "heading":
            text = self.inline(unit.atoms)
            text = re.sub(r"(?<=\s)#(?=#*$)", r"\\#", text)  # not a closing sequence
            return [Chunk("heading", [[("#" * unit.level + " ", None), (text, unit.index)]])] if text else []
        written = fenced(unit.code, unit.info).split("\n")
        cites = self.inline(unit.atoms)
        return [Chunk("code", [[(line, unit.index)] for line in [*written, *([cites] if cites else [])]])]

    def paragraph(self, block: Block) -> list["Chunk"]:
        lines: list[Line] = []
        newline = False
        for unit in block.units:
            newline = newline or unit.newline
            # Citations alone say nothing and cite nothing: not written (they would move to whatever is before).
            if unit.index in self.removed or not _said(unit.atoms) or not (text := self.inline(unit.atoms)):
                continue
            if newline or not lines:
                lines.append([(_line_start(text), unit.index)])
            else:
                lines[-1] += [(" ", None), (text, unit.index)]
            newline = False
        return [Chunk("paragraph", lines)] if lines else []

    def tabled(self, block: Block, units: list[Unit]) -> list["Chunk"]:
        rows = [unit for unit in units if unit.kind == "row"]
        if not rows:
            return []

        def line(cells: list[list[Atom]], index: int) -> Line:
            texts = [re.sub(r"(?<!\\)\|", r"\\|", self.inline(cell)) for cell in cells]
            return [("| " + " | ".join(texts) + " |", index)]

        header, rule = block.units[0], block.units[1]
        written = [line(header.cells, header.index), [("|" + "|".join(block.align) + "|", rule.index)]]
        return [Chunk("table", written + [line(unit.cells, unit.index) for unit in rows])]

    def listed(self, block: Block) -> list["Chunk"]:
        chunks: list[Chunk] = []
        items: list[Line] = []
        kind = "ordered" if block.ordered else "bullet"

        def flush() -> None:
            if items:
                chunks.append(Chunk(kind, list(items), id(block)))
                items.clear()

        rendered = []  # (item, its chunks, its lines; None when its own text is left out)
        for item in block.items:
            inner: list[Chunk] = []
            for child in item.blocks:
                inner += self.chunks(child)
            inner = _without_edge_rules(inner)
            if not inner:
                continue
            if any(child.kind != "list" for child in item.blocks) and not any(
                    chunk.kind not in ("bullet", "ordered", "rule") for chunk in inner):
                continue  # its own text is left out: what is under it would be about nothing
            rendered.append((item, inner, _join(inner, tight=True)))
        # What a reader takes the list to be from what is written: a blank line inside an item makes it loose, and
        # without a paragraph in it nothing else does.
        loose = any(body and [] in body for _, _, body in rendered) or not block.tight and any(
            chunk.kind == "paragraph" for _, inner, body in rendered if body for chunk in inner)
        number = None
        for item, inner, body in rendered:
            number = item.number if number is None else number + 1
            marker = f"{number}. " if block.ordered else "- "
            indent = " " * len(marker)
            if items and loose:
                items.append([])
            items.append([(marker, MARKER), *body[0]])
            items += [[(indent, None), *line] if line else [] for line in body[1:]]
        flush()
        return chunks

    def sequence(self, blocks: list[Block]) -> list[Line]:
        chunks: list[Chunk] = []
        for block in blocks:
            chunks += self.chunks(block)
        return _join(_without_edge_rules(chunks), tight=False)


def _without_edge_rules(chunks: list["Chunk"]) -> list["Chunk"]:
    """No rule at an edge or beside another: it separates nothing there (and after a marker reads as part of it)."""
    kept: list[Chunk] = []
    for chunk in chunks:
        if chunk.kind == "rule" and (not kept or kept[-1].kind == "rule"):
            continue
        kept.append(chunk)
    if kept and kept[-1].kind == "rule":
        kept.pop()
    return kept


def _join(chunks: list["Chunk"], tight: bool) -> list[Line]:
    """The lines of consecutive blocks: a blank line between, but not between the parts of one list, nor, inside a
    tight list item, before a list or code block that may follow text directly. Two lists of a kind that end up side
    by side are written with different markers, so they stay two lists with their own numbers."""
    lines: list[Line] = []
    previous: Chunk | None = None
    other = False  # the previous list is written with the other marker
    for chunk in chunks:
        listed = chunk.kind in ("bullet", "ordered")
        same = previous is not None and previous.kind == chunk.kind
        direct = listed and same and previous.origin == chunk.origin
        if listed and same and not direct:
            other = not other
        elif not direct:
            other = False
        block = [_other_marker(line) for line in chunk.lines] if other else chunk.lines
        direct = direct or tight and previous is not None and previous.kind == "paragraph" and (
            chunk.kind in ("bullet", "code") or chunk.kind == "ordered" and block[0][0][0].startswith("1. "))
        if lines and not direct:
            lines.append([])
        lines += block
        previous = chunk
    return lines


def _other_marker(line: Line) -> Line:
    if not line or line[0][1] != MARKER:
        return line
    marker = line[0][0]
    marker = "* " + marker[2:] if marker.startswith("- ") else marker.replace(". ", ") ", 1)
    return [(marker, MARKER), *line[1:]]


def _line_start(text: str) -> str:
    if found := _LINE_NUMBER.match(text):
        return found.group(1) + "\\" + text[found.end():]
    return "\\" + text if _LINE_SYNTAX.match(text) else text


def _numbers(value: str) -> list[int] | None:
    from indexer.agent.citation_text import parse_citation

    return parse_citation(value)


def fenced(code: str, info: str = "") -> str:
    """`code` as a fenced block, so that it reads as code wherever it is quoted."""
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", code))])
    return f"{fence}{info}\n{code}\n{fence}"


def is_markup_only(text: str) -> bool:
    return bool(_MARKUP_ONLY.match(text))

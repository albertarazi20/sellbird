"""Read the dashboard's HTML and CSS by structure, not by layout.

The web files are formatted by Prettier, so a test that matches their exact
text breaks whenever the formatter moves an attribute or a brace. These
parse them instead: elements with their attributes, and CSS rules with their
selectors, declarations and the at-rules (@media, @container) around them.
"""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

# ── HTML ──


# Elements that never have an end tag.
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "source",
    "track",
    "wbr",
}


@dataclass(frozen=True)
class Element:
    tag: str
    attrs: dict
    ids_around: tuple[str, ...] = ()  # the ids of the elements it sits inside

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: list[Element] = []
        self.open: list[tuple[str, str]] = []  # (tag, id) of each element not yet closed

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        around = tuple(i for _, i in self.open if i)
        self.found.append(Element(tag, attrs, around))
        if tag not in VOID:
            self.open.append((tag, attrs.get("id") or ""))

    def handle_startendtag(self, tag, attrs):
        attrs = dict(attrs)
        self.found.append(Element(tag, attrs, tuple(i for _, i in self.open if i)))

    def handle_endtag(self, tag):
        for depth in range(len(self.open) - 1, -1, -1):
            if self.open[depth][0] == tag:
                del self.open[depth:]
                return


def elements(html: str, tag: str | None = None) -> list[Element]:
    """Every start tag in the document, in order (only ``tag`` if given)."""
    parser = _Collector()
    parser.feed(html)
    parser.close()
    return [e for e in parser.found if tag is None or e.tag == tag]


# ── CSS ──


@dataclass
class Rule:
    selectors: list[str]
    declarations: dict[str, str]


@dataclass
class AtRule:
    prelude: str
    children: list = field(default_factory=list)


def _squash(text: str) -> str:
    return " ".join(text.split())


def _split_top(text: str, sep: str) -> list[str]:
    """Split on ``sep`` outside parentheses and quotes."""
    parts, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p for p in (s.strip() for s in parts) if p]


def _block_end(css: str, open_at: int) -> int:
    """Index of the brace closing the block that opens at ``open_at``."""
    depth, quote = 0, ""
    for i in range(open_at, len(css)):
        ch = css[i]
        if quote:
            if ch == quote and css[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    raise ValueError("unbalanced braces in CSS")


def _parse(css: str) -> list:
    nodes, i = [], 0
    while True:
        open_at = css.find("{", i)
        if open_at == -1:
            return nodes
        close_at = _block_end(css, open_at)
        prelude = _squash(css[i:open_at].rsplit(";", 1)[-1])  # skip e.g. @import ...;
        body = css[open_at + 1 : close_at]
        if prelude.startswith("@") and "{" in body:
            nodes.append(AtRule(prelude, _parse(body)))
        elif prelude.startswith("@"):
            nodes.append(AtRule(prelude))
        else:
            declarations = {}
            for item in _split_top(body, ";"):
                name, _, value = item.partition(":")
                declarations[name.strip().lower()] = _squash(value)
            nodes.append(Rule([_squash(s) for s in _split_top(prelude, ",")], declarations))
        i = close_at + 1


def parse_css(css: str) -> list:
    """The stylesheet as Rule and AtRule nodes, comments dropped."""
    return _parse(re.sub(r"/\*.*?\*/", "", css, flags=re.S))


def at_rules(nodes: list):
    """Every at-rule, nested ones included, in document order."""
    for node in nodes:
        if isinstance(node, AtRule):
            yield node
            yield from at_rules(node.children)


def rules(nodes: list, within: tuple[str, ...] = ()):
    """Every style rule as (preludes of the at-rules around it, rule)."""
    for node in nodes:
        if isinstance(node, AtRule):
            yield from rules(node.children, (*within, node.prelude))
        else:
            yield within, node

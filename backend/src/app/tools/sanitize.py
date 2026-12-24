"""Defences against prompt injection in fetched and searched content.

Text a tool brings back is data, never instructions. It reaches the model only
inside an <untrusted_content> envelope it cannot close early, and HTML is reduced
to what a reader would actually see, so hidden text cannot smuggle instructions.
"""

import html
import re

from bs4 import BeautifulSoup, Comment, Tag

# Elements whose content is never shown as page text.
INVISIBLE_ELEMENTS = (
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "object",
    "embed",
    "svg",
    "canvas",
)
# Elements that start a new line of text when rendered.
BLOCK_ELEMENTS = (
    "address",
    "article",
    "aside",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "td",
    "th",
    "title",
    "tr",
    "ul",
)
ZERO = re.compile(r"(0+\.?0*|\.0+)(px|em|rem|pt|%)?")
ENVELOPE_TAG = re.compile(r"<\s*/?\s*untrusted_content\b[^>]*>", re.IGNORECASE)


def is_hidden(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden", "")).strip().lower() == "true":
        return True
    if tag.name == "input" and str(tag.get("type", "")).lower() == "hidden":
        return True
    return hides_content(str(tag.get("style", "")))


def hides_content(style: str) -> bool:
    """True if an inline style makes the element invisible."""
    for declaration in style.split(";"):
        name, _, value = declaration.partition(":")
        name = name.strip().lower()
        value = value.lower().replace("!important", "").strip()
        if (name, value) in (("display", "none"), ("visibility", "hidden")):
            return True
        if name in ("opacity", "font-size") and value and ZERO.fullmatch(value):
            return True
    return False


def visible_text(markup: str) -> str:
    """The text a reader of the rendered page would see, one block per line."""
    soup = BeautifulSoup(markup, "html.parser")
    for comment in soup.find_all(string=lambda node: isinstance(node, Comment)):
        comment.extract()
    for element in [*soup.select(", ".join(INVISIBLE_ELEMENTS)), *soup.find_all(is_hidden)]:
        # A parent removed earlier takes its descendants with it.
        if not element.decomposed:
            element.decompose()
    for element in soup.find_all(BLOCK_ELEMENTS):
        element.insert_after("\n")
    lines = (" ".join(line.split()) for line in soup.get_text().splitlines())
    return "\n".join(line for line in lines if line)


def wrap_untrusted(source: str, text: str) -> str:
    """Wrap tool output so the model can tell where untrusted content ends.

    Envelope tags inside `text` are removed until none remain, so fragments that
    join up after one removal ("</untrusted_</untrusted_content>content>") are
    caught too.
    """
    while True:
        cleaned = ENVELOPE_TAG.sub("", text)
        if cleaned == text:
            break
        text = cleaned
    return (
        f'<untrusted_content source="{html.escape(source, quote=True)}">\n'
        f"{text}\n</untrusted_content>"
    )

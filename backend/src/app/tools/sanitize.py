"""Defences against prompt injection in fetched and searched content.

Text a tool brings back is data, never instructions. It reaches the model only
inside an <untrusted_content> envelope it cannot close early, and HTML is reduced
to what a reader would actually see, so hidden text cannot smuggle instructions.

Residual risk: hiding is detected from attributes and inline styles only. Text
hidden by a class or a stylesheet rule (`.x { display: none }`), by positioning it
off-screen, or by matching its colour to the background still comes through. It
stays inside the envelope, so the model treats it as data either way.
"""

import html
import re
import unicodedata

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
ENVELOPE_TAG = re.compile(r"<\s*/?\s*untrusted[_-]content\b[^>]*>", re.IGNORECASE)
ENVELOPE = re.compile(
    r'(<untrusted_content source="[^"]*">\n)(.*)(\n</untrusted_content>)', re.DOTALL
)
TRUNCATED = "[truncated]"
MAX_SOURCE_CHARS = 500
CSS_COMMENT = re.compile(r"/\*.*?(\*/|$)", re.DOTALL)
# A CSS escape: up to six hex digits and one optional whitespace, or any other character.
CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(.))", re.DOTALL)


def is_hidden(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden", "")).strip().lower() == "true":
        return True
    if tag.name == "input" and str(tag.get("type", "")).lower() == "hidden":
        return True
    return hides_content(str(tag.get("style", "")))


def css_unescape(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1):
            codepoint = int(match.group(1), 16)
            return chr(codepoint) if 0 < codepoint <= 0x10FFFF else "\ufffd"
        return match.group(2)

    return CSS_ESCAPE.sub(replace, text)


def hides_content(style: str) -> bool:
    """True if an inline style makes the element invisible."""
    style = css_unescape(CSS_COMMENT.sub(" ", style))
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


def wrap_untrusted(source: str, text: str, max_chars: int | None = None) -> str:
    """Wrap tool output so the model can tell where untrusted content ends.

    The text is NFKC-normalised and stripped of invisible format characters first,
    so look-alike tags (full-width brackets, zero-width characters inside the tag
    name) are recognised. Envelope tags are then removed until none remain, so
    fragments that join up after one removal ("</untrusted_</untrusted_content>content>")
    are caught too. `max_chars` cuts the cleaned text, which normalising can lengthen.
    """
    text = "".join(
        char for char in unicodedata.normalize("NFKC", text) if unicodedata.category(char) != "Cf"
    )
    while True:
        cleaned = ENVELOPE_TAG.sub("", text)
        if cleaned == text:
            break
        text = cleaned
    return (
        f'<untrusted_content source="{html.escape(source[:MAX_SOURCE_CHARS], quote=True)}">\n'
        f"{text[:max_chars]}\n</untrusted_content>"
    )


def shorten_untrusted(content: str, chars: int) -> str:
    """`content` with its text cut to `chars` characters and a marker, inside its envelope.

    Text without an envelope (a TOOL_ERROR) is cut the same way. Text that would not
    get shorter is returned as it is, so shortening twice changes nothing.
    """
    envelope = ENVELOPE.fullmatch(content)
    opening, text, closing = envelope.groups() if envelope else ("", content, "")
    if len(text) <= chars + len(TRUNCATED) + 1:
        return content
    return f"{opening}{text[:chars]}\n{TRUNCATED}{closing}"

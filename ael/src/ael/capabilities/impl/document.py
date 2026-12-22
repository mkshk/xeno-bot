"""Document text extraction: plain text formats, HTML, and PDF when pypdf is installed."""
from __future__ import annotations

import os
from html.parser import HTMLParser

from ...runtime.errors import CapabilityError

TEXT_FORMATS = {"txt", "md", "markdown", "rst", "csv", "tsv", "json", "log", "yaml", "yml", "toml", "xml", "ini"}
HTML_FORMATS = {"html", "htm"}


class _Text(HTMLParser):
    SKIP = {"script", "style", "head", "noscript"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        out, blank = [], False
        for line in lines:
            if line:
                out.append(line)
                blank = False
            elif not blank and out:
                out.append("")
                blank = True
        return "\n".join(out).strip()


def extract_text(args: dict, ctx) -> dict:
    shown = args["path"]
    path = ctx.resolve(shown)
    if not os.path.isfile(path):
        raise CapabilityError(f"file not found: {shown}", type="NotFound", retryable=False)
    size = os.path.getsize(path)
    limit = ctx.limits.get("max_file_bytes", 10 * 1024 * 1024)
    if size > limit:
        raise CapabilityError(f"{shown} is {size} bytes, over the limit of {limit}", type="TooLarge", retryable=False)
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext in TEXT_FORMATS or ext == "":
        with open(path, encoding="utf-8", errors="replace") as fh:
            return {"path": shown, "content": fh.read(), "pages": 1, "format": ext or "txt"}
    if ext in HTML_FORMATS:
        parser = _Text()
        with open(path, encoding="utf-8", errors="replace") as fh:
            parser.feed(fh.read())
        return {"path": shown, "content": parser.text(), "pages": 1, "format": "html"}
    if ext == "pdf":
        return _pdf(path, shown, args.get("max_pages", 200), ctx)
    raise CapabilityError(f"cannot extract text from .{ext} files; supported: "
                          f"{', '.join(sorted(TEXT_FORMATS | HTML_FORMATS | {'pdf'}))}",
                          type="UnsupportedFormat", retryable=False)


def _pdf(path: str, shown: str, max_pages: int, ctx) -> dict:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise CapabilityError("PDF support needs the optional pypdf package: pip install 'ael[pdf]'",
                              type="MissingDependency", retryable=False) from None
    try:
        reader = PdfReader(path)
        total = len(reader.pages)
        pages = reader.pages[:max_pages]
        text = "\n\n".join((page.extract_text() or "").strip() for page in pages)
    except PdfReadError as exc:
        raise CapabilityError(f"{shown} is not a readable PDF: {exc}", type="InvalidDocument",
                              retryable=False) from None
    if total > max_pages:
        ctx.log(f"read the first {max_pages} of {total} pages", pages=total)
    return {"path": shown, "content": text.strip(), "pages": total, "format": "pdf"}

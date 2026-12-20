"""A small Markdown renderer that cannot produce raw HTML, links or images.

Every piece of text is escaped with `html.escape` before it is placed in a tag the renderer itself chooses, so nothing a
ticket body contains can become markup (no script, no event attribute, no fetched image or link). It understands headings,
bullet and numbered lists, task-list checkboxes, fenced code, block quotes and paragraphs, which is what ticket bodies use.
The method is a line scan with a small state machine: one pass over the lines, tracking which block is open.
"""

import html
import re

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_TASK = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")


def _inline(text: str) -> str:
    """Escape a line of text, then turn `code` and **bold** into the matching tags. Links and images stay as plain text."""
    out = html.escape(text, quote=True)
    out = _CODE.sub(lambda m: f"<code>{m.group(1)}</code>", out)
    return _BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", out)


def checkbox_progress(body: str, heading: str = "Acceptance criteria") -> tuple[int, int]:
    """(done, total) of the task-list lines under a heading, or in the whole body when that heading is absent."""
    lines = (body or "").splitlines()
    scope = lines
    start = next((i for i, ln in enumerate(lines) if (m := _HEADING.match(ln)) and m.group(2).strip().lower() == heading.lower()), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if _HEADING.match(lines[i])), len(lines))
        scope = lines[start + 1:end]
    boxes = [m.group(1) for ln in scope if (m := _TASK.match(ln))]
    return sum(1 for b in boxes if b.lower() == "x"), len(boxes)


def render(body: str) -> str:
    """Render a body to safe HTML. Headings start at h3 because the page title is the h1 and its sections are h2."""
    out: list[str] = []
    para: list[str] = []
    open_list: str | None = None
    in_code = False
    code: list[str] = []

    def close_para() -> None:
        if para:
            out.append("<p>" + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    def close_list() -> None:
        nonlocal open_list
        if open_list:
            out.append(f"</{open_list}>")
            open_list = None

    def item(kind: str, inner: str) -> None:
        nonlocal open_list
        close_para()
        if open_list != kind:
            close_list()
            out.append(f"<{kind}>")
            open_list = kind
        out.append(f"<li>{inner}</li>")

    for ln in (body or "").splitlines():
        if ln.strip().startswith("```"):
            if in_code:
                out.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
                code.clear()
            else:
                close_para()
                close_list()
            in_code = not in_code
            continue
        if in_code:
            code.append(ln)
            continue
        if not ln.strip():
            close_para()
            close_list()
            continue
        if m := _HEADING.match(ln):
            close_para()
            close_list()
            level = min(len(m.group(1)) + 2, 6)
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
        elif m := _TASK.match(ln):
            done = m.group(1).lower() == "x"
            item("ul", f'<span class="box" aria-label="{"done" if done else "not done"}">{"[x]" if done else "[ ]"}</span> {_inline(m.group(2))}')
        elif m := _BULLET.match(ln):
            item("ul", _inline(m.group(1)))
        elif m := _NUMBERED.match(ln):
            item("ol", _inline(m.group(1)))
        elif ln.lstrip().startswith(">"):
            close_list()
            para.append(ln.lstrip()[1:].strip())
        else:
            close_list()
            para.append(ln.strip())
    if in_code:
        out.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
    close_para()
    close_list()
    return "\n".join(out)

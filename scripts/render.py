# SPDX-License-Identifier: GPL-3.0-or-later
"""Render text for the phone as images: a unified diff in colour, one image per page.

Used by `sig.py render-diff`. Needs Pillow and the DejaVu Sans Mono font.
"""
import os, re, textwrap, time
try:                                  # Pillow is optional: only diff images need it
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
EMOJI = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"   # bitmap font: only size 109 works
SIZE, LINE, PAD = 26, 36, 24      # font px, row height px, margin px
COLS = 64                          # text columns per row: readable on a phone held upright
GUTTER = 5                         # columns for the line number
ROWS_PER_PAGE = 70                 # keeps each image under ~2600 px tall

STYLE = {  # kind: (background, text colour, gutter colour, bold)
    "file": ("#24292f", "#ffffff", "#24292f", True),
    "hunk": ("#ddf4ff", "#0550ae", "#ddf4ff", False),
    "add": ("#dafbe1", "#116329", "#aceebb", False),
    "del": ("#ffebe9", "#82071e", "#ffcecb", False),
    "ctx": ("#ffffff", "#1f2328", "#f6f8fa", False),
    "note": ("#ffffff", "#656d76", "#f6f8fa", False),
}


_missing = {}


def has_glyph(font, ch):
    """DejaVu has no emoji: a missing glyph draws the same box as a surely-missing code point."""
    if ch not in _missing:
        box = bytes(font.getmask("\U0010FFFD"))
        _missing[ch] = ch.isspace() or bytes(font.getmask(ch)) != box
    return _missing[ch]


def draw_text(img, d, xy, text, font, fill, cw):
    """Draw text cell by cell in a fixed grid; characters the font lacks come from the emoji font."""
    x, y = xy
    emoji = None
    for ch in text:
        if has_glyph(font, ch) or ord(ch) < 0x2000:
            d.text((x, y), ch, font=font, fill=fill, anchor="lm")
        else:
            if ch in "\ufe0f\u200d":
                continue
            emoji = emoji or ImageFont.truetype(EMOJI, 109)
            g = Image.new("RGBA", (136, 128), (0, 0, 0, 0))
            ImageDraw.Draw(g).text((68, 64), ch, font=emoji, embedded_color=True, anchor="mm")
            if g.getbbox():
                s = int(SIZE * 1.05)
                g = g.resize((int(s * 136 / 128), s), Image.LANCZOS)
                img.paste(g, (int(x), int(y - s / 2)), g)
            else:
                d.text((x, y), "?", font=font, fill=fill, anchor="lm")
        x += cw


def parse(diff):
    """Yield (kind, line number or '', text) rows for a unified diff."""
    old = new = 0
    for raw in diff.expandtabs(4).splitlines():
        if raw.startswith("diff --git") or raw.startswith("index ") or raw.startswith("--- "):
            continue
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            yield "file", "", re.sub(r"^[ab]/", "", name)
        elif raw.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)", raw)
            if m:
                old, new = int(m.group(1)), int(m.group(2))
                yield "hunk", "", f"@@ line {new}" + (f"  {m.group(3)}" if m.group(3) else "")
            else:
                yield "hunk", "", raw
        elif raw.startswith("+"):
            yield "add", new, "+" + raw[1:]; new += 1
        elif raw.startswith("-"):
            yield "del", "", "-" + raw[1:]; old += 1
        elif raw.startswith("\\"):
            yield "note", "", raw
        else:
            yield "ctx", new, " " + raw[1:]; old += 1; new += 1


def rows(diff):
    """Wrap parsed lines to COLS; continuation rows get no line number."""
    for kind, num, text in parse(diff):
        parts = textwrap.wrap(text, COLS, drop_whitespace=False, replace_whitespace=False) or [""]
        for k, part in enumerate(parts):
            yield kind, (str(num) if k == 0 and num != "" else ""), part if k == 0 else "  " + part


def render_diff(diff, outdir):
    if Image is None:
        raise SystemExit("render-diff needs Pillow (pip install pillow): send the diff as a .txt file instead")
    missing = [f for f in (FONT, FONT_BOLD) if not os.path.exists(f)]
    if missing:
        raise SystemExit(f"render-diff needs the DejaVu Sans Mono font ({missing[0]} is missing): "
                         "send the diff as a .txt file instead")
    font, bold = ImageFont.truetype(FONT, SIZE), ImageFont.truetype(FONT_BOLD, SIZE)
    cw = font.getlength("M")
    gw = int(GUTTER * cw + 16)
    width = int(2 * PAD + gw + (COLS + 2) * cw)
    all_rows = list(rows(diff))
    if not all_rows:
        raise SystemExit("empty diff")
    pages = [all_rows[i:i + ROWS_PER_PAGE] for i in range(0, len(all_rows), ROWS_PER_PAGE)]
    os.makedirs(outdir, exist_ok=True)
    stamp, paths = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}", []
    for n, page in enumerate(pages, 1):
        img = Image.new("RGB", (width, 2 * PAD + LINE * len(page)), "#ffffff")
        d = ImageDraw.Draw(img)
        for r, (kind, num, text) in enumerate(page):
            bg, fg, gbg, is_bold = STYLE[kind]
            y = PAD + r * LINE
            d.rectangle([0, y, width, y + LINE], fill=bg)
            if kind not in ("file", "hunk"):
                d.rectangle([PAD, y, PAD + gw - 8, y + LINE], fill=gbg)
                d.text((PAD + gw - 16, y + LINE / 2), num, font=font, fill="#8c959f", anchor="rm")
            draw_text(img, d, (PAD + gw, y + LINE / 2), text, bold if is_bold else font, fg, cw)
        path = os.path.join(outdir, f"diff-{stamp}-{n}.png")
        img.save(path)
        paths.append(path)
    return paths


# ---------- tables as monospace text ----------

def _cells(line):
    line = line.strip()
    if "\t" in line:
        return [c.strip() for c in line.split("\t")]
    return [c.strip() for c in line.strip("|").split("|")]


def parse_table(text):
    """A markdown table (| a | b |, with or without the --- row) or tab-separated lines."""
    rows = [_cells(l) for l in text.strip().splitlines() if l.strip()]
    rows = [r for r in rows if not all(re.fullmatch(r":?-{2,}:?", c) for c in r if c)]
    if len(rows) < 2:
        raise SystemExit("table: give a header row and at least one data row on stdin")
    n = max(len(r) for r in rows)
    return [r + [""] * (n - len(r)) for r in rows]


def _w(s):  # display width: emoji and other wide characters take two cells
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if c in "\ufe0f\u200d" else 1 for c in s)


def _pad(s, w, right=False):
    gap = " " * (w - _w(s))
    return gap + s if right else s + gap


def box_table(text, max_width=36):
    """Plain-ASCII table, or None if it doesn't fit max_width columns. Box-drawing characters
    (─ │ ┼) are wider than letters in Signal's monospace font, so only ASCII is used."""
    rows = parse_table(text)
    widths = [max(_w(r[i]) for r in rows) for i in range(len(rows[0]))]
    if sum(widths) + 3 * (len(widths) - 1) > max_width:
        return None
    num = [all(re.fullmatch(r"[-+]?[\d.,]+%?", r[i]) for r in rows[1:] if r[i]) for i in range(len(widths))]
    fmt = lambda row: " | ".join(_pad(c, w, num[i]) for i, (c, w) in enumerate(zip(row, widths))).rstrip()
    out = [fmt(rows[0]), "-+-".join("-" * w for w in widths)]
    out += [fmt(r) for r in rows[1:]]
    return "\n".join(out)


def list_table(text):
    """Fallback for wide tables: one block per row, 'header: value' lines."""
    rows = parse_table(text)
    head, blocks = rows[0], []
    for r in rows[1:]:
        first = f"**{r[0]}**"
        rest = [f"{h}: {c}" for h, c in zip(head[1:], r[1:]) if c]
        blocks.append("\n".join([first] + rest))
    return "\n\n".join(blocks)

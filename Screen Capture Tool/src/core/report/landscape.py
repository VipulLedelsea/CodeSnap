"""Readability pass on the finished Word report: tables with many narrow columns, and wide diagrams, move to a landscape page.

The template keeps most tables on portrait pages. A table of eight or more columns (or seven with one very narrow column) leaves each
column under an inch, so words break mid-word and the page is unreadable; a wide diagram scaled to a portrait page has text under
5 points. Each such block is wrapped in its own landscape section, the columns or the picture are widened to the landscape page, and
the rest of the document is left alone. Blocks already in a landscape section, or that span a section break, are skipped.
"""
import copy

from docx.oxml.ns import qn

LAND_W, LAND_H = 15840, 12240            # twips, US Letter on its side
EMU = 914400
MIN_COLS_ALWAYS = 8
MIN_COLS_NARROW, NARROW_INCHES = 7, 0.6
FIGURE_RATIO, FIGURE_MIN_PX = 1.8, 1800


def _is_para(el):
    return el.tag == qn("w:p")


def _sect_in_para(el):
    ppr = el.find(qn("w:pPr")) if _is_para(el) else None
    return ppr.find(qn("w:sectPr")) if ppr is not None else None


def _grid(tbl):
    return [int(g.get(qn("w:w")) or 0) for g in tbl.findall(qn("w:tblGrid") + "/" + qn("w:gridCol"))]


def _wide_table(tbl) -> bool:
    cols = _grid(tbl)
    if len(cols) >= MIN_COLS_ALWAYS:
        return True
    return len(cols) >= MIN_COLS_NARROW and min(cols or [9999]) / 1440 < NARROW_INCHES


def _heading(el) -> bool:
    if not _is_para(el):
        return False
    style = el.find(qn("w:pPr") + "/" + qn("w:pStyle"))
    return style is not None and (style.get(qn("w:val")) or "").lower().startswith("heading")


def _wide_figure(doc, el):
    """The drawing in this paragraph when it is a wide, detailed picture, else None."""
    if not _is_para(el):
        return None
    extent = el.find(".//" + qn("wp:extent"))
    blip = el.find(".//" + qn("a:blip"))
    if extent is None or blip is None:
        return None
    cx, cy = int(extent.get("cx")), int(extent.get("cy"))
    try:
        from io import BytesIO

        from PIL import Image
        part = doc.part.related_parts[blip.get(qn("r:embed"))]
        px = Image.open(BytesIO(part.blob)).size[0]
    except Exception:  # noqa: BLE001
        return None
    return extent if cy and cx / cy >= FIGURE_RATIO and px >= FIGURE_MIN_PX else None


def _sections(body):
    """[(index of the element that ends each section, its sectPr)], the last being the body's own."""
    out = []
    for i, el in enumerate(body):
        s = _sect_in_para(el)
        if s is not None:
            out.append((i, s))
        elif el.tag == qn("w:sectPr"):
            out.append((i, el))
    return out


def _landscape(sect) -> bool:
    size = sect.find(qn("w:pgSz"))
    return size is not None and (size.get(qn("w:orient")) == "landscape" or int(size.get(qn("w:w")) or 0) > int(size.get(qn("w:h")) or 0))


def _break_para(sect, landscape):
    s = copy.deepcopy(sect)
    for tag in ("w:titlePg",):
        for x in s.findall(qn(tag)):
            s.remove(x)
    size = s.find(qn("w:pgSz"))
    if size is not None:
        w, h = (LAND_W, LAND_H) if landscape else (min(LAND_W, LAND_H), max(LAND_W, LAND_H))
        size.set(qn("w:w"), str(w))
        size.set(qn("w:h"), str(h))
        if landscape:
            size.set(qn("w:orient"), "landscape")
        elif qn("w:orient") in size.attrib:
            del size.attrib[qn("w:orient")]
    from docx.oxml import OxmlElement
    p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    ppr.append(s)
    p.append(ppr)
    return p


def _set_size(sect, landscape):
    size = sect.find(qn("w:pgSz"))
    if size is not None:
        size.set(qn("w:w"), str(LAND_W if landscape else LAND_H))
        size.set(qn("w:h"), str(LAND_H if landscape else LAND_W))
        if landscape:
            size.set(qn("w:orient"), "landscape")


def _usable_twips(sect) -> int:
    m = sect.find(qn("w:pgMar"))
    left = int(m.get(qn("w:left")) or 1080) if m is not None else 1080
    right = int(m.get(qn("w:right")) or 1080) if m is not None else 1080
    return LAND_W - left - right


def _widen_table(tbl, total):
    grid = _grid(tbl)
    old = sum(grid) or 1
    for g, w in zip(tbl.findall(qn("w:tblGrid") + "/" + qn("w:gridCol")), grid):
        g.set(qn("w:w"), str(round(w * total / old)))
    for tc in tbl.iter(qn("w:tc")):
        w = tc.find(qn("w:tcPr") + "/" + qn("w:tcW"))
        if w is not None and w.get(qn("w:type")) in (None, "dxa") and w.get(qn("w:w")):
            w.set(qn("w:w"), str(round(int(w.get(qn("w:w"))) * total / old)))
            w.set(qn("w:type"), "dxa")
    tw = tbl.find(qn("w:tblPr") + "/" + qn("w:tblW"))
    if tw is not None:
        tw.set(qn("w:w"), str(total))
        tw.set(qn("w:type"), "dxa")


def _widen_figure(para, extent, total_twips):
    cx, cy = int(extent.get("cx")), int(extent.get("cy"))
    new_cx = int(total_twips / 1440 * EMU)
    new_cy = round(cy * new_cx / cx)
    for ext in para.iter(qn("wp:extent")):
        ext.set("cx", str(new_cx)); ext.set("cy", str(new_cy))
    for ext in para.iter(qn("a:ext")):
        if ext.get("cx"):
            ext.set("cx", str(new_cx)); ext.set("cy", str(new_cy))


def apply(document) -> int:
    """Wrap each wide table and wide figure in a landscape section. Returns how many blocks moved."""
    body_el = document.element.body
    body = list(body_el.iterchildren())
    sects = _sections(body)
    if not sects:
        return 0

    def section_of(i):
        return next(s for end, s in sects if end >= i)

    targets = []                                   # (start index, end index, kind, element)
    for i, el in enumerate(body):
        if el.tag == qn("w:tbl") and _wide_table(el):
            start = i
            for j in range(i - 1, -1, -1):          # back to the heading it belongs to, never past a section break
                if _sect_in_para(body[j]) is not None:
                    start = j + 1
                    break
                start = j
                if _heading(body[j]):
                    break
            targets.append((start, i, "table", el))
        else:
            ext = _wide_figure(document, el)
            if ext is not None:
                start = i - 1 if i and _is_para(body[i - 1]) and _sect_in_para(body[i - 1]) is None and not _heading(body[i - 1]) else i
                end = i + 1 if i + 1 < len(body) and _is_para(body[i + 1]) and _sect_in_para(body[i + 1]) is None else i
                targets.append((start, end, "figure", ext))
    targets.sort(key=lambda t: t[0])
    blocks, moved = [], 0
    for start, end, kind, el in targets:           # merge touching blocks into one landscape section
        if blocks and start <= blocks[-1][1] + 2:
            blocks[-1][1] = max(blocks[-1][1], end)
            blocks[-1][2].append((kind, el))
        else:
            blocks.append([start, end, [(kind, el)]])
    for start, end, items in reversed(blocks):     # from the end, so earlier indices stay valid
        governing = section_of(start)
        if _landscape(governing) or any(_sect_in_para(body[k]) is not None for k in range(start, end + 1)):
            continue
        total = _usable_twips(governing)
        for kind, el in items:
            if kind == "table":
                _widen_table(el, total)
            else:
                _widen_figure(body[next(k for k in range(start, end + 1) if el in body[k].iter())], el, total)
        before = start > 0 and _sect_in_para(body[start - 1]) is None
        nxt = body[end + 1] if end + 1 < len(body) else None
        ends_section = nxt is not None and (_sect_in_para(nxt) is not None or nxt.tag == qn("w:sectPr"))
        portrait_break = _break_para(governing, False) if before else None    # copied before the section is turned on its side
        if ends_section:                                   # the block runs to the end of its section: turn that section itself
            _set_size(_sect_in_para(nxt) if _sect_in_para(nxt) is not None else nxt, True)
        else:
            body[end].addnext(_break_para(governing, True))
        if portrait_break is not None:
            body[start].addprevious(portrait_break)
        moved += len(items)
    return moved

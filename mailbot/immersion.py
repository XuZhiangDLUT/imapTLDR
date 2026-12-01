from __future__ import annotations
from bs4 import BeautifulSoup, NavigableString, Tag
import logging
from copy import deepcopy
from premailer import transform as inline_css

from .paper_links import _article_source_hint, _parts

# Immersive translation inspired by old-immersive-translate
# 1) Detect main content container (by words coverage)
# 2) Collect block nodes (p/li/h2/h3) in document order with strict filtering
# 3) Clone each node, replace text nodes with translated text (preserve inline structure)
# 4) Insert clone right after original, mark as notranslate to avoid re-processing

logger = logging.getLogger("mailbot")

MARK_ATTR = "data-translationmark"
MARK_ORIGINAL_DISPLAY = "data-translationoriginaldisplay"
NOTRANSLATE_CLASS = "notranslate"
# Balanced scope: include sub-headings; broaden for newsletter/table layouts
BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "ol", "ul"}
# Additional blocklike candidates to consider when they hold text directly
EXTRA_BLOCKLIKE = {"div", "section", "article"}


def _has_ancestor_with_keywords(tag, keywords: tuple[str, ...]) -> bool:
    cur = tag
    depth = 0
    while cur and depth < 20:
        classes = " ".join(cur.get("class", [])).lower()
        idv = str(cur.get("id", "")).lower()
        role = (cur.get("role") or "").lower()
        blob = f"{classes} {idv}".strip()
        if any(k in blob for k in keywords) or role in ("banner", "navigation", "contentinfo"):
            return True
        cur = cur.parent
        depth += 1
    return False


def _ancestor_has_colored_bg(tag) -> bool:
    # Heuristic: hero/banner often have non-white backgrounds
    cur = tag.parent
    depth = 0
    while cur is not None and depth < 20:
        bgc = (cur.get('bgcolor') or '').strip().lower()
        if bgc and bgc not in ('#fff', '#ffffff', 'white', 'transparent', 'none'):
            return True
        style = (cur.get('style') or '').lower()
        if 'background' in style or 'background-color' in style:
            val = style
            # any non-white/transparent background
            if not any(y in val for y in ('#fff', '#ffffff', 'white', 'transparent')):
                return True
            if any(x in val for x in ('#000', '#111', '#222', '#333', '#444', '#555', '#666', '#777', 'black')):
                return True
            if 'rgb(' in val and 'transparent' not in val and ('255, 255, 255' not in val and '255,255,255' not in val):
                return True
        if cur.name in ('table', 'td') and (bgc or ('background' in (cur.get('style') or '').lower())):
            return True
        cur = cur.parent
        depth += 1
    return False


def _is_valid_node(tag) -> bool:
    if not getattr(tag, 'name', None):
        return False
    if tag.get(MARK_ATTR) == 'copiedNode':
        return False
    if tag.find_parent(attrs={MARK_ATTR: 'copiedNode'}):
        return False
    if tag.has_attr('translate') and str(tag.get('translate')).lower() == 'no':
        return False
    classes = set(tag.get('class', []) or [])
    if NOTRANSLATE_CLASS in classes:
        return False
    if tag.find_parent('blockquote'):
        return False
    # avoid heavy/non-textual
    if tag.find(["script", "style", "textarea", "svg", "iframe", "video", "form", "button"]):
        return False
    # header/footer/nav/legal etc.
    if _has_ancestor_with_keywords(tag, (
        "header", "footer", "nav", "menu", "banner", "masthead", "logo", "brand",
        "unsubscribe", "privacy", "copyright", "legal", "terms", "support", "help",
        "social", "share"
    )):
        return False
    # hero-like background
    if _ancestor_has_colored_bg(tag):
        return False
    # image-only paragraph heuristic
    if tag.name.lower() == 'p' and tag.find('img') and len(list(tag.children)) < 3:
        inner = tag.get_text(strip=True)
        if len(inner) < 80:
            return False
    # final text check
    txt = tag.get_text(" ", strip=True)
    return bool(txt) and len(txt) >= 3


def _find_content_container(soup: BeautifulSoup):
    body = soup.body or soup
    total_words = len((body.get_text(" ", strip=True) or "").split()) or 1
    ps = body.find_all("p")
    if not ps:
        ps = body.find_all("div")
    best = None
    best_words = 0
    for p in ps:
        txt = p.get_text(" ", strip=True)
        wc = len(txt.split()) if txt else 0
        if wc > best_words:
            best, best_words = p, wc
    if not best:
        return [body]
    cur = best
    covered = best_words
    steps = 0
    while cur and cur is not body and steps < 10:
        parent = cur.parent
        if not parent or not getattr(parent, 'get_text', None):
            break
        covered = len((parent.get_text(" ", strip=True) or "").split()) or covered
        if covered / total_words >= 0.35:
            cur = parent
            break
        cur = parent
        steps += 1
    return [cur or body]


def _has_block_children(el) -> bool:
    if not getattr(el, 'find', None):
        return False
    # any nested block-level elements imply el is a container, not a leaf to translate
    try:
        return bool(el.find(list(BLOCK_TAGS)))
    except Exception:
        return False


def _collect_candidates(root) -> list:
    # document order
    picked = []
    picked_set = set()
    for el in root.descendants:
        if not getattr(el, 'name', None):
            continue
        name = el.name.lower()
        consider = False
        if name in BLOCK_TAGS:
            consider = True
        elif name in EXTRA_BLOCKLIKE:
            # pick div/section/article only when they are textual leaves (no block children)
            if not _has_block_children(el):
                consider = True
        else:
            consider = False
        if not consider:
            continue
        if not _is_valid_node(el):
            continue
        # ensure non-trivial text
        txt = el.get_text(" ", strip=True) or ""
        if len(txt) < 3:
            continue
        # skip if ancestor already picked
        anc = el.parent
        dup = False
        while anc is not None:
            if id(anc) in picked_set:
                dup = True
                break
            anc = getattr(anc, 'parent', None)
        if dup:
            continue
        picked.append(el)
        picked_set.add(id(el))
    return picked


def _collect_text_nodes(node):
    nodes = []
    for ch in node.descendants:
        if isinstance(ch, NavigableString):
            s = str(ch)
            if s and s.strip():
                nodes.append(ch)
    return nodes


def _replace_clone_text_preserving_structure(clone, translated: str):
    tnodes = _collect_text_nodes(clone)
    if not tnodes:
        return
    tr = translated or ''
    if len(tnodes) == 1:
        tnodes[0].replace_with(tr)
        return
    orig_texts = [str(n) for n in tnodes]
    lengths = [len(s) for s in orig_texts]
    total = sum(lengths) or 1
    # proportional distribution
    sizes = [max(0, int(round(len(tr) * L / total))) for L in lengths]
    diff = len(tr) - sum(sizes)
    if diff != 0:
        sizes[0] = max(0, sizes[0] + diff)
    pos = 0
    for i, n in enumerate(tnodes):
        k = sizes[i]
        chunk = tr[pos:pos+k]
        pos += k
        n.replace_with(chunk)


def _safe_inline(html: str) -> str:
    try:
        return inline_css(html)
    except Exception as e:
        # Avoid network 403/timeout from external CSS; fall back to raw HTML
        try:
            logger.info(f"Inline CSS skipped due to error: {e}")
        except Exception:
            pass
        return html


def inject_bilingual_html(html: str, translate_batch):
    # inline css first to preserve styles across mail clients (but be resilient)
    soup = BeautifulSoup(_safe_inline(html), "html5lib")
    # detect main content container(s)
    roots = _find_content_container(soup)
    # collect candidates
    cands = []
    for r in roots:
        cands.extend(_collect_candidates(r))
    if not cands:
        return str(soup)

    # build segments
    segs = []
    useful = []
    for el in cands:
        txt = el.get_text(" ", strip=True)
        if txt:
            segs.append(txt)
            useful.append(el)
    if not segs:
        return str(soup)

    outs = translate_batch(segs)
    if not outs:
        return str(soup)

    # inject clones
    for el, tr in zip(useful, outs):
        name = (el.name or '').lower()
        if name in ('p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            # For headings/paragraphs, append a blocky span inside to stay on next line, avoid invalid div-in-p/heading
            holder = soup.new_tag('span')
            holder[MARK_ATTR] = 'copiedNode'
            cls = set(holder.get('class', []) or [])
            cls.add(NOTRANSLATE_CLASS)
            holder['class'] = list(cls)
            holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
            holder.string = tr or ''
            el.append(holder)
        elif name in ('td', 'th', 'li', 'div', 'section', 'article', 'blockquote'):
            # For containers/cells, append a div inside
            holder = soup.new_tag('div')
            holder[MARK_ATTR] = 'copiedNode'
            cls = set(holder.get('class', []) or [])
            cls.add(NOTRANSLATE_CLASS)
            holder['class'] = list(cls)
            holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
            holder.string = tr or ''
            el.append(holder)
        elif name == 'pre':
            # After pre blocks, insert sibling div (not inside <pre>)
            holder = soup.new_tag('div')
            holder[MARK_ATTR] = 'copiedNode'
            cls = set(holder.get('class', []) or [])
            cls.add(NOTRANSLATE_CLASS)
            holder['class'] = list(cls)
            holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
            holder.string = tr or ''
            el.insert_after(holder)
        else:
            clone = deepcopy(el)
            clone[MARK_ATTR] = 'copiedNode'
            # mark as notranslate to avoid further processing
            cls = set(clone.get('class', []) or [])
            cls.add(NOTRANSLATE_CLASS)
            clone['class'] = list(cls)
            # preserve display (optional)
            if el.has_attr('style'):
                clone[MARK_ORIGINAL_DISPLAY] = el.get('style')
            # preserve existing inline style as-is; do not change font/size/color
            _replace_clone_text_preserving_structure(clone, tr or '')
            el.insert_after(clone)
    return str(soup)

# --- Conservative fallback: line-by-line English detection ---
import re

def _looks_like_style_or_code(s: str) -> bool:
    # Heuristic: avoid CSS/HTML-like blobs in text nodes
    if not s:
        return False
    t = s.strip()
    if len(t) > 2 and t.lstrip().startswith(('/*','//','<!--')):
        return True
    # many semicolons/colons/braces -> looks like CSS/JSON/code
    punc = sum(t.count(ch) for ch in (';', ':', '{', '}', '<', '>', '/*', '*/'))
    if punc >= 4:
        return True
    # long camelCase tokens typical of code identifiers
    if re.search(r"[A-Za-z]+[A-Z][a-z]+", t) and len(t) > 50:
        return True
    return False

_ENG_RE = re.compile(r"[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://|www\\.")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}")
_UNIT_RE = re.compile(r"\\b(?:px|pt|em|rem|vh|vw|cm|mm|in)\\b", re.I)


def _is_probably_english_text(s: str) -> bool:
    if not s:
        return False
    t = s.strip()
    if len(t) < 2:
        return False
    if _looks_like_style_or_code(t):
        return False
    if not _ENG_RE.search(t):
        return False
    # ignore bare urls/emails
    if _URL_RE.search(t) and len(t) <= 60:
        return False
    if _EMAIL_RE.search(t) and len(t) <= 40:
        return False
    # ignore unit-only snippets
    if _UNIT_RE.search(t) and len(t) <= 8:
        return False
    return True

_CONSERVATIVE_TAGS = {
    # block-like and common containers
    'p','li','div','section','article','td','th','h1','h2','h3','h4','h5','h6','pre','blockquote','span','a'
}

_DEF_SKIP_PARENTS = { 'script','style','svg','form','button','noscript','textarea' }

def _has_translated_sibling(el) -> bool:
    try:
        nxt = el.next_sibling
        # skip over whitespace-only nodes
        while nxt is not None and isinstance(nxt, NavigableString) and not str(nxt).strip():
            nxt = nxt.next_sibling
        return getattr(nxt, 'get', lambda *a, **k: None)(MARK_ATTR) == 'copiedNode'
    except Exception:
        return False

def _nearest_block_container(el):
    names = set(['p','li','div','section','article','td','th','blockquote','pre','h1','h2','h3','h4','h5','h6'])
    cur = el
    steps = 0
    while cur is not None and steps < 12:
        try:
            n = (getattr(cur, 'name', None) or '').lower()
        except Exception:
            n = ''
        if n in names:
            return cur
        cur = getattr(cur, 'parent', None)
        steps += 1
    return None

def inject_bilingual_html_conservative(html: str, translate_batch):
    """
    Robust per-block injection: for typical text blocks (p/li/h*/td/th/div without nested blocks)
    append one next-line translation inside the same block.
    """
    soup = BeautifulSoup(_safe_inline(html), 'html5lib')
    elems = []
    picked_set = set()

    def consider(el) -> bool:
        if el.get(MARK_ATTR) == 'copiedNode' or el.find_parent(attrs={MARK_ATTR: 'copiedNode'}):
            return False
        if el.has_attr('translate') and str(el.get('translate')).lower() == 'no':
            return False
        clss = set(el.get('class', []) or [])
        if NOTRANSLATE_CLASS in clss:
            return False
        if el.find_parent('blockquote'):
            return False
        if el.find_parent(_DEF_SKIP_PARENTS) is not None:
            return False
        # avoid container-level blocks with nested blocks (use their child blocks instead)
        try:
            nm = (el.name or '').lower()
            if nm in ('div','section','article','td','th') and _has_block_children(el):
                return False
        except Exception:
            pass
        try:
            if el.find(attrs={MARK_ATTR: 'copiedNode'}):
                return False
        except Exception:
            pass
        txt = el.get_text(' ', strip=True) or ''
        if not _is_probably_english_text(txt):
            return False
        # if already has an injected sibling right after, skip
        if _has_translated_sibling(el):
            return False
        anc = el.parent
        while anc is not None:
            if id(anc) in picked_set:
                return False
            anc = getattr(anc, 'parent', None)
        return True

    tiers = [
        ['p','li','h1','h2','h3','h4','h5','h6','pre','blockquote'],
        ['div','section','article'],
        ['td','th'],
    ]

    seen = set()
    for tags in tiers:
        for el in soup.find_all(tags):
            if id(el) in seen:
                continue
            name = (el.name or '').lower()
            if name in ('td','th'):
                try:
                    if _has_block_children(el):
                        continue
                except Exception:
                    pass
            if not consider(el):
                continue
            elems.append(el)
            picked_set.add(id(el))
            seen.add(id(el))
    if not elems:
        return str(soup)

    segs = [e.get_text(' ', strip=True) for e in elems]
    outs = []
    CHUNK = 40
    for i in range(0, len(segs), CHUNK):
        part = translate_batch(segs[i:i+CHUNK])
        if not part:
            part = [''] * len(segs[i:i+CHUNK])
        outs.extend(part)
    if not outs:
        return str(soup)

    for el, tr in zip(elems, outs):
        try:
            name = (el.name or '').lower()
            if name in ('p','h1','h2','h3','h4','h5','h6'):
                # place as a sibling block to keep email-client layout robust
                holder = soup.new_tag('div')
                holder[MARK_ATTR] = 'copiedNode'
                cls = set(holder.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                holder['class'] = list(cls)
                holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
                holder.string = tr or ''
                el.insert_after(holder)
            elif name in ('td','th','li','div','section','article','blockquote'):
                holder = soup.new_tag('div')
                holder[MARK_ATTR] = 'copiedNode'
                cls = set(holder.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                holder['class'] = list(cls)
                holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
                holder.string = tr or ''
                el.append(holder)
            elif name == 'pre':
                holder = soup.new_tag('div')
                holder[MARK_ATTR] = 'copiedNode'
                cls = set(holder.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                holder['class'] = list(cls)
                holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
                holder.string = tr or ''
                el.insert_after(holder)
            else:
                clone = deepcopy(el)
                clone[MARK_ATTR] = 'copiedNode'
                cls = set(clone.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                clone['class'] = list(cls)
                if el.has_attr('style'):
                    clone[MARK_ORIGINAL_DISPLAY] = el.get('style')
                _replace_clone_text_preserving_structure(clone, tr or '')
                el.insert_after(clone)
        except Exception:
            continue
    return str(soup)

# Ultra-naive: per inline segment right-after placement
INLINE_TAGS = set(['a','span','em','strong','b','i','u','small','sup','sub','mark','code'])
BLOCK_CANDIDATES = set(['p','li','td','th','h1','h2','h3','h4','h5','h6','div','section','article','blockquote'])

def _is_inline_only(el) -> bool:
    try:
        return not _has_block_children(el)
    except Exception:
        return True

def inject_bilingual_html_linewise(html: str, translate_batch):
    """
    Simplest rule: iterate block containers, then iterate their inline/text children,
    whenever a child segment contains English, translate it and insert a new blocky span/div
    immediately after that segment (not at the end of the container).
    """
    soup = BeautifulSoup(_safe_inline(html), 'html5lib')
    segments = []  # list of (node, text, mode)

    def push_segment(node, text):
        if not _is_probably_english_text(text):
            return
        # skip if next sibling already our marker
        try:
            nxt = node.next_sibling
            while nxt is not None and isinstance(nxt, NavigableString) and not str(nxt).strip():
                nxt = nxt.next_sibling
            if getattr(nxt, 'get', lambda *a, **k: None)(MARK_ATTR) == 'copiedNode':
                return
        except Exception:
            pass
        segments.append((node, text))

    for el in soup.find_all(list(BLOCK_CANDIDATES)):
        # skip heavy areas / notranslate / already injected
        if el.get(MARK_ATTR) == 'copiedNode' or el.find_parent(attrs={MARK_ATTR:'copiedNode'}):
            continue
        if el.has_attr('translate') and str(el.get('translate')).lower() == 'no':
            continue
        clss = set(el.get('class', []) or [])
        if NOTRANSLATE_CLASS in clss:
            continue
        if el.find_parent('blockquote'):
            continue
        if el.find_parent(_DEF_SKIP_PARENTS) is not None:
            continue
        # Containers with nested blocks handled by their children; we only split pure inline containers
        if not _is_inline_only(el):
            continue
        # walk direct children as inline segments, break on <br>
        buf_text = ''
        buf_nodes = []
        def flush_buffer():
            if not buf_nodes:
                return
            text = ' '.join([n.get_text(' ', strip=True) if not isinstance(n, NavigableString) else str(n) for n in buf_nodes]).strip()
            if text:
                # place translation after the last node in buffer
                push_segment(buf_nodes[-1], text)
            buf_nodes.clear()
        for ch in el.contents:
            if getattr(ch, 'name', None) == 'br':
                flush_buffer()
                continue
            if isinstance(ch, NavigableString) or (getattr(ch, 'name', '').lower() in INLINE_TAGS):
                buf_nodes.append(ch)
            else:
                # unexpected child, flush current buffer
                flush_buffer()
        flush_buffer()

    if not segments:
        return str(soup)

    texts = [t for _, t in segments]
    outs = []
    CHUNK = 50
    for i in range(0, len(texts), CHUNK):
        part = translate_batch(texts[i:i+CHUNK])
        if not part:
            part = [''] * len(texts[i:i+CHUNK])
        outs.extend(part)

    for (node, _), tr in zip(segments, outs):
        try:
            # choose container tag based on ancestor block type
            parent = node.parent
            tname = (parent.name or '').lower() if hasattr(parent, 'name') else ''
            # for paragraph/heading containers, place a sibling div after the whole block
            if tname in ('p','h1','h2','h3','h4','h5','h6'):
                holder = soup.new_tag('div')
                holder[MARK_ATTR] = 'copiedNode'
                cls = set(holder.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                holder['class'] = list(cls)
                holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
                holder.string = tr or ''
                parent.insert_after(holder)
            else:
                tagname = 'div'
                holder = soup.new_tag(tagname)
                holder[MARK_ATTR] = 'copiedNode'
                cls = set(holder.get('class', []) or [])
                cls.add(NOTRANSLATE_CLASS)
                holder['class'] = list(cls)
                holder['style'] = 'margin-top:6px;display:block;clear:both;font:inherit;color:inherit;line-height:inherit;'
                holder.string = tr or ''
                node.insert_after(holder)
        except Exception:
            continue

    return str(soup)


# In-place rendering preserves title and link text as atomic units.
_TITLE_TAGS = frozenset(('h1', 'h2', 'h3', 'h4', 'h5', 'h6'))
_INPLACE_SKIP = frozenset(('head', 'script', 'style', 'svg', 'form', 'button', 'noscript', 'textarea', 'code', 'pre'))
_TITLE_MARK = 'data-translationunit'
_CJK = re.compile(r'[\u3400-\u9fff]')


def _inplace_blocked(tag, *, protect_titles=False):
    while getattr(tag, 'name', None):
        if (tag.name in _INPLACE_SKIP or tag.has_attr(MARK_ATTR) or tag.has_attr('hidden')
                or str(tag.get('translate', '')).lower() == 'no'
                or NOTRANSLATE_CLASS in (tag.get('class') or ())):
            return True
        if protect_titles and (tag.name == 'a' or tag.name in _TITLE_TAGS):
            return True
        tag = tag.parent
    return False


def skip_inplace_text(parent):
    """Protect titles and anchors from both ordinary and repeated-span injection."""
    return _inplace_blocked(parent, protect_titles=True)


def _adjacent_mark(node, kind, *, unit=None):
    sibling = node.next_sibling
    while isinstance(sibling, NavigableString) and not str(sibling).strip():
        sibling = sibling.next_sibling
    return (isinstance(sibling, Tag) and sibling.get(MARK_ATTR) == kind
            and (unit is None or sibling.get(_TITLE_MARK) == unit))


def _title_text(tag):
    if tag.find(attrs={MARK_ATTR: True}) or tag.find(_INPLACE_SKIP):
        return ''
    # Inline formatting (including sup/sub) must not create word boundaries.
    bits = (str(node) if type(node) is NavigableString else ' ' if getattr(node, 'name', None) == 'br' else ''
            for node in tag.descendants)
    return ' '.join(''.join(bits).split())


def _is_title_unit(tag, text):
    if tag.name in _TITLE_TAGS:
        return True
    p = _parts(tag.get('href'))
    if not p:
        return False
    if p.hostname == 'scholar.google.com' and p.path == '/scholar_url':
        return True
    # Typical two-word action labels such as "Read article" stay untouched.
    return len(text.split()) >= 3 and any(_article_source_hint(tag.get('href')))


def _translation_span(soup, text, *, title=False):
    span = soup.new_tag('span')
    span[MARK_ATTR] = 'copiedNode' if title else 'inplace'
    span['class'] = [NOTRANSLATE_CLASS]
    span['style'] = 'color:#16a34a;font:inherit;line-height:inherit;'
    if title:
        span[_TITLE_MARK] = 'title'
        span['style'] += 'display:block;margin-top:2px;'
        span['lang'] = 'zh-CN'
        span['translate'] = 'no'
    span.string = text
    return span


def translate_html_inplace(html: str, translate_batch):
    """Translate complete headings/paper titles separately; keep body in-place."""
    soup = BeautifulSoup(_safe_inline(html), 'html5lib')
    requests = []
    slots = []
    for node in soup.descendants:
        if isinstance(node, Tag) and (node.name in _TITLE_TAGS or node.name == 'a'):
            if _inplace_blocked(node) or node.find_parent(_TITLE_TAGS | {'a'}):
                continue
            title = _title_text(node)
            if (_is_title_unit(node, title) and _ENG_RE.search(title)
                    and not title.lower().startswith(('https://', 'http://', 'www.'))
                    and not _adjacent_mark(node, 'copiedNode', unit='title')):
                requests.append(title)
                slots.append((node, None, '', ''))
        elif type(node) is NavigableString:
            if skip_inplace_text(node.parent) or _adjacent_mark(node, 'inplace'):
                continue
            for idx, tok in enumerate(re.split(r'(\r?\n)', str(node))):
                core = tok.strip()
                if not _is_probably_english_text(core):
                    continue
                lead, tail = tok[:len(tok)-len(tok.lstrip())], tok[len(tok.rstrip()):]
                requests.append(core)
                slots.append((node, idx, lead, tail))

    per_node = {}
    for start in range(0, len(requests), 60):
        batch = requests[start:start+60]
        results = list(translate_batch(batch) or [])
        results = (results + [''] * len(batch))[:len(batch)]
        for src, tr, (node, idx, lead, tail) in zip(batch, results, slots[start:start+len(batch)]):
            tr = tr.strip() if isinstance(tr, str) else ''
            if not tr or tr == src:
                continue
            if idx is None:
                if _CJK.search(tr):
                    node.insert_after(_translation_span(soup, tr, title=True))
            else:
                _, pieces = per_node.setdefault(id(node), (node, {}))
                pieces[idx] = (lead, src, tail, tr)

    for node, pieces in per_node.values():
        for idx, tok in enumerate(re.split(r'(\r?\n)', str(node))):
            piece = pieces.get(idx)
            if not piece:
                if tok:
                    node.insert_before(NavigableString(tok))
                continue
            lead, src, tail, tr = piece
            node.insert_before(NavigableString(f'{lead}{src} '))
            node.insert_before(_translation_span(soup, tr))
            if tail:
                node.insert_before(NavigableString(tail))
        node.extract()
    return str(soup)

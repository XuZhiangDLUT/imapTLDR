"""Inline digest presentation shared by summary, weekly delivery and style-only replay.

Keep the source fields and links in the document (including in clients without CSS).
No remote assets, model calls or metadata lookups belong in the renderer.
"""
from html import escape
import re

from bs4 import BeautifulSoup, NavigableString, Tag

from .paper_links import display_journal, render_link_html, verified_venue

VERSION = 'reader-4'
HEADER = 'X-IMAPTLDR-Digest-Layout'
DECOR = 'data-imaptldr-decoration'
SANS = "'PingFang SC','Microsoft YaHei',Arial,sans-serif"
SERIF = "Georgia,'Times New Roman',serif"
INK = '#10264a'
THEMES = {'summary': ('#14675f', '#e9f5f1'), 'weekly': ('#31578d', '#ecf2fc')}
LINK_INKS = {'publisher': '#184890', 'open_access': '#12634d', 'researchgate': '#145c64', 'search': '#46566b'}
LABELS = ('中文标题：', 'English Title:', '期刊/来源：', 'Authors:', '相关性：', '来源：')


class CardFragment(str):
    """HTML created by the trusted paper-card renderer, not raw model text."""


def _esc(value):
    return escape(str(value or ''), quote=True)


def card_fragment(card, link=None, *, index=None, score=None, carry=False, provenance=()):
    """Semantic data first; apply styles when the entire message is assembled."""
    bits = []
    attrs = 'data-reader-card="1"'
    if score is not None:
        attrs += f' data-imaptldr-paper="1" data-paper-score="{score:.4f}"'
    if index is not None:
        badge = '<span>往期未读</span>' if carry else ''
        bits.append(f'<div><span>#{index:02d}</span>{badge}</div>')
    def field(label, value):
        if isinstance(value, str) and value.strip():
            bits.append(f'<div><span>{label}</span> {_esc(value.strip())}</div>')
    field(LABELS[0], card.get('title_zh'))
    field(LABELS[1], card.get('title_en'))
    field(LABELS[2], display_journal(card.get('journal'),link))
    field(LABELS[3], card.get('authors'))
    anchor = render_link_html(link)
    if anchor:
        anchor = anchor.replace('<a ', f'<a data-paper-link="{_esc(link.kind)}" data-paper-doi="{_esc(link.doi)}" '
                                f'data-paper-venue="{_esc(verified_venue(link.venue))}" ', 1)
        bits.append(f'<div>{anchor}</div>')
    bullets = ''.join(f'<li>{_esc(z)}</li>' for z in (card.get('bullets') or [])[:3] if z)
    if bullets: bits.append(f'<div><strong>研究要点</strong><ul>{bullets}</ul></div>')
    field(LABELS[4], card.get('relevance'))
    field(LABELS[5], '；'.join(provenance[:4]))
    return CardFragment(f'<div {attrs}>'+''.join(bits)+'</div>')


def _direct(tag):
    return tag.find_all(recursive=False)


def _lead(tag):
    for child in tag.contents:
        text = str(child).strip() if isinstance(child,NavigableString) else child.get_text(' ',strip=True)
        if text: return text
    return ''


def _decoration(soup, parent, name, text):
    tag = parent.find(attrs={DECOR:name}, recursive=False)
    if tag is None:
        tag = soup.new_tag('span'); tag[DECOR]=name; tag.string=text
        parent.insert(0, tag)
    return tag


def _style_card(soup, box, i, accent):
    box['style']=(f'margin:0 0 16px;padding:13px 16px 14px;background:#fff;border:2px solid #a4b7cf;'
                  f'border-left:5px solid {accent};border-radius:8px;word-wrap:break-word;overflow-wrap:anywhere;')
    box['data-reader-card']='1'
    rows=_direct(box)
    badge = next((r for r in rows if re.match(r'^#\d+',r.get_text(' ',strip=True))), None)
    if badge is None:
        badge=_decoration(soup,box,'paper',f'#{i:02d}')
    badge['style']=f'display:block;font:700 12px/1.4 {SANS};color:{accent};margin:0 0 5px;'
    if badge.get(DECOR)=='paper':
        badge['style']=f'display:inline-block;font:700 12px/1.4 {SANS};color:{accent};background:#edf1f7;padding:2px 6px;border-radius:3px;margin:0 0 5px;'
    for tag in _direct(badge):
        tag['style']='color:#405675;background:#edf1f7;padding:2px 6px;border-radius:3px;margin-right:6px;'
    styles=(f'font-family:{SANS};font-size:18px;line-height:1.48;font-weight:700;color:{INK};margin:0;',
            f'font-family:{SERIF};font-size:16px;line-height:1.5;color:#354d6e;margin:2px 0 0;',
            'font-size:13px;line-height:1.55;font-weight:600;color:#175949;margin:8px 0 0;',
            'font-size:13px;line-height:1.55;color:#455468;margin:2px 0 0;',
            'font-size:14px;line-height:1.6;color:#704417;margin:10px 0 0;padding:6px 9px;background:#fff7e9;border-left:3px solid #c38b3c;',
            'font-size:12px;line-height:1.55;color:#556579;margin:8px 0 0;overflow-wrap:anywhere;')
    # Older summary cards put relevance inside the bullet container, not beside it.
    for r in box.find_all(['div','p']):
        if r.find(['div','p','ul'],recursive=False): continue
        lead=_lead(r)
        for j,label in enumerate(LABELS):
            if not lead.startswith(label):continue
            r['style']=styles[j]
            # Preserve text and whitespace while giving unwrapped legacy labels their own style.
            first=next((x for x in r.contents if (not isinstance(x,NavigableString) or str(x).strip())),None)
            if isinstance(first,NavigableString):
                orig=str(first); left=orig.index(label); lbl=soup.new_tag('span');lbl.string=label
                if left:first.insert_before(NavigableString(orig[:left]))
                first.insert_before(lbl);first.replace_with(NavigableString(orig[left+len(label):]))
            for child in _direct(r):
                if child.get_text(strip=True)==label:
                    child['style']=(f'font:600 12px/1.5 {SANS};color:'+('#175949;background:#e8f4ed;padding:1px 4px;' if j==2 else '#53667c;'))
                elif child.name in ('span','strong','b','em'):
                    child['style']='font:inherit;color:inherit;'
            break
    for ul in box.find_all('ul'):
        ul['style']='list-style-type:disc;margin:4px 0 0;padding-left:21px;font-size:15px;line-height:1.62;color:#223649;'
        for li in ul.find_all('li',recursive=False):li['style']='margin:0 0 3px;padding-left:1px;'
        block=ul.parent
        if block is not box:
            block['style']='margin:11px 0 0;padding:8px 0 0;border-top:1px solid #d9e2ec;'
        title=ul.find_previous_sibling(['div','strong','b'])
        if title and title.get_text(strip=True) in ('要点','研究要点'):
            title['style']='font-size:13px;font-weight:700;color:#294b72;line-height:1.5;'
    for a in box.select('a[href]'):
        # Source/provenance can also contain links; highlight only the main paper CTA.
        text=a.get_text(' ',strip=True)
        kind=a.get('data-paper-link') or next((k for k,h in (('publisher','出版商'),('open_access','开放获取'),('researchgate','ResearchGate'),('search','Google Scholar')) if h in text),'')
        if kind not in LINK_INKS:continue
        a['style']=f'display:inline-block;font:600 13px/1.55 {SANS};color:{LINK_INKS[kind]};text-decoration:underline;'
        if a.parent is not box:a.parent['style']='margin:7px 0 0;'


def _summary_boxes(group):
    marked=group.select('[data-reader-card="1"]')
    if marked:return marked
    # All legacy card fields were direct divs of the card. Don't turn an empty
    # result, a source subject, or a free-text list into a paper card.
    seen=set(); boxes=[]
    for row in group.find_all('div'):
        if not _lead(row).startswith('English Title:') or row.find('div',recursive=False):continue
        parent=row.parent
        if parent is group or id(parent) in seen:continue
        if not any(_lead(s).startswith('中文标题：') for s in _direct(parent)):continue
        boxes.append(parent);seen.add(id(parent))
    return boxes


def style_digest(html, kind):
    """Style an existing generated document without rebuilding its bibliographic content."""
    accent,tint=THEMES[kind]
    soup=BeautifulSoup(html,'html.parser')
    body=soup.body; shell=body.find('div',recursive=False) if body else None
    banner=shell.find('div',recursive=False) if shell else None
    title=banner.find(['h2','div'],recursive=False) if banner else None
    if title is None or '机器'+('重整' if kind=='weekly' else '总结') not in title.get_text(' ',strip=True):
        raise ValueError('Unrecognized generated digest header')
    soup.html['lang']='zh-CN'
    if soup.head is None:soup.html.insert(0,soup.new_tag('head'))
    if not soup.head.find('meta',attrs={'name':'viewport'}):
        meta=soup.new_tag('meta',attrs={'name':'viewport','content':'width=device-width, initial-scale=1'});soup.head.append(meta)
    body['data-imaptldr-reader']=VERSION
    body['style']='margin:0;padding:0;background:#f2f5f8;'
    shell['style']=f'max-width:820px;margin:0 auto;padding:12px;font-family:{SANS};font-size:15px;line-height:1.6;color:#24364c;'
    banner['style']=f'margin:0 0 16px;padding:12px 15px;background:{tint};border-top:4px solid {accent};border-bottom:1px solid #c5d2df;border-radius:6px;'
    title['style']=f'margin:0;color:{INK};font-size:21px;font-weight:700;line-height:1.4;'
    subtitle=title.find_next_sibling()
    if subtitle:subtitle['style']='margin:3px 0 0;color:#435971;font-size:13px;line-height:1.6;'
    if kind=='weekly':
        boxes=shell.select('[data-imaptldr-paper="1"]')
        if not boxes:raise ValueError('Missing weekly paper cards')
    else:
        ol=shell.find('ol',recursive=False)
        if ol is None:raise ValueError('Missing summary source groups')
        ol['style']='list-style:none;margin:0;padding:0;'
        footer=ol.find_next_sibling(); boxes=[]
        if footer:footer['style']='margin:12px 0 4px;color:#58697a;font-size:12px;'
        for idx,g in enumerate(ol.find_all('li',recursive=False),1):
            source=g.find('div',recursive=False)
            if source is None:raise ValueError('Missing summary source label')
            g['style']='list-style:none;margin:0 0 18px;padding:0;'
            source['style']=f'font-size:14px;line-height:1.6;font-weight:600;color:#324a5a;margin:0 0 8px;overflow-wrap:anywhere;'
            label=_decoration(soup,source,'source',f'来源 {idx:02d}')
            label['style']=f'display:inline-block;background:{tint};color:{accent};font-size:12px;padding:1px 6px;margin-right:6px;border-radius:3px;'
            children=_summary_boxes(g);boxes.extend(children)
            if not children:
                for note in source.find_next_siblings():
                    note['style']='margin:4px 0 0;padding:8px 12px 8px 22px;color:#4a5b69;background:#fff;border-left:3px solid #a2b5bf;font-size:14px;line-height:1.6;'
    for i,box in enumerate(boxes,1):_style_card(soup,box,i,accent)
    # BeautifulSoup inserts its own LF after doctype; discard root-only whitespace on replay.
    for child in list(soup.contents):
        if type(child) is NavigableString and not child.strip():child.extract()
    return str(soup)

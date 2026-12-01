"""Rendering-only tests: no IMAP, web requests, model calls, or live records."""
from email.message import EmailMessage
import unittest

from bs4 import BeautifulSoup
from mailbot import digest_layout as layout, jobs, weekly_cards as weekly
from mailbot.paper_links import Link

TITLE='Mechanics of curved sandwich panels'
CARD=dict(title_en=TITLE,title_zh='曲面夹层板的力学响应',authors='A & B',journal='Journal of Testing',
          relevance='与壳结构相关',bullets=['一个要点','另一个要点'])
LINK=Link('https://doi.org/10.1234/test','publisher','doi','10.1234/test',TITLE,'Journal of Testing')


def message(subject='快讯'):
    msg=EmailMessage();msg['Subject']=subject;return msg


def old_summary(body):
    return f'<html><body><div><div><div>机器总结 · INBOX</div><div>生成时间：2026-12-01 08:00</div></div><ol><li><div>来源邮件</div>{body}</li></ol><div>自动生成</div></div></body></html>'


class LayoutTest(unittest.TestCase):
    def test_same_fields_and_geometry_for_both_digest_types(self):
        summary=jobs._render_summary_html([(message(),jobs._article_card_html(CARD,LINK))],'INBOX')
        card=weekly.PaperCard(**CARD,link=LINK,score=.82,provenance=['来源邮件'],carry=True)
        volume=weekly.mail_html([card],'INBOX',2,3,1,'2026-W49',start_index=26)
        for html in (summary, volume):
            doc=BeautifulSoup(html,'html.parser'); b=doc.select_one('[data-reader-card]')
            self.assertEqual(doc.body['data-imaptldr-reader'],layout.VERSION)
            self.assertIn('border:2px solid',b['style']);self.assertIn('border-left:5px',b['style'])
            self.assertIn('18px',b.find('span',string='中文标题：').parent['style'])
            self.assertIn('16px',b.find('span',string='English Title:').parent['style'])
            self.assertEqual(b.a['href'],LINK.url);self.assertEqual(b.a['data-paper-venue'],LINK.venue)
            self.assertTrue(doc.head.find('meta',attrs={'name':'viewport'}))
            self.assertFalse(doc.select('script,img,link[rel=stylesheet]'))
        self.assertIn('#01',summary);self.assertIn('#26',volume)
        self.assertEqual(weekly.parse_source(volume,None,'weekly','S1').cards[0].link.doi,LINK.doi)
        self.assertEqual(weekly.parse_source(summary,None,'summary','S1').cards[0].title_en,TITLE)

    def test_summary_indexes_continue_across_sources_and_no_match_is_retained(self):
        fragment=jobs._article_card_html(CARD,LINK)
        out=jobs._render_summary_html([(message(),fragment),(message(),'原邮件无推荐'),(message(),fragment)],'INBOX')
        d=BeautifulSoup(out,'html.parser')
        self.assertEqual([n.text for n in d.select(f'[{layout.DECOR}="source"]')],['来源 01','来源 02','来源 03'])
        self.assertEqual([n.text for n in d.select(f'[{layout.DECOR}="paper"]')],['#01','#02'])
        self.assertIn('原邮件无推荐',d.get_text());self.assertEqual(len(d.select('ol > li')),3)

    def test_untrusted_summary_text_subject_and_fields_are_not_html(self):
        d=BeautifulSoup(jobs._render_summary_html([(message('<b>subject</b>'),'<b>model answer</b>'),
                   (message(),jobs._article_card_html(dict(CARD,title_zh='<u>title</u>')))],'<u>folder</u>'),'html.parser')
        self.assertFalse(d.find('u'));self.assertFalse(d.find('b'))
        for text in ('<b>subject</b>','<b>model answer</b>','<u>title</u>','<u>folder</u>'):self.assertIn(text,d.get_text())

    def test_legacy_summary_is_styled_idempotently_without_changing_contents(self):
        body=('<div><div><span>中文标题：</span><span>曲面夹层板</span></div>'
              f'<div>English Title: {TITLE}</div><div>Authors: A &amp; B</div>'
              '<div><a href="https://doi.org/10.1234/test">出版商论文页</a></div>'
              '<div><div>要点</div><ul><li>旧版要点</li></ul><div>相关性：高</div></div></div>')
        orig=old_summary(body);once=layout.style_digest(orig,'summary');twice=layout.style_digest(once,'summary')
        self.assertEqual(once,twice)
        d=BeautifulSoup(once,'html.parser');self.assertEqual(len(d.select('[data-reader-card]')),1)
        for n in d.select(f'[{layout.DECOR}]'):n.decompose()
        self.assertEqual(d.body.get_text(),BeautifulSoup(orig,'html.parser').body.get_text())
        self.assertIn('旧版要点',d.get_text());self.assertEqual(d.a['href'],LINK.url)

    def test_chinese_only_and_bilingual_summary_cards_are_both_carried(self):
        rows=[dict(CARD,title_zh='仅中文的题名',title_en=''),CARD]
        fragment=layout.CardFragment(''.join(jobs._article_card_html(a) for a in rows))
        rendered=jobs._render_summary_html([(message(),fragment)],'INBOX')
        cards=weekly.parse_source(rendered,None,'summary','S1').cards
        self.assertEqual([c.title_zh for c in cards],[r['title_zh'] for r in rows])
        self.assertEqual([c.title_en for c in cards],['',TITLE])

    def test_unknown_source_structure_is_not_silently_rewritten(self):
        with self.assertRaises(ValueError):layout.style_digest('<html><body>unrelated</body></html>','summary')
        with self.assertRaises(ValueError):layout.style_digest(old_summary('nothing'),'weekly')

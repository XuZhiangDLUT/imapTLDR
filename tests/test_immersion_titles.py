"""Regression tests for bilingual title rendering, without mail or model access."""
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from mailbot import immersion as im, jobs, paper_links

WRAPPER = 'https://scholar.google.com/scholar_url?url=https%3A%2F%2Fdoi.org%2F10.1234%2Fpaper&amp;hl=en'
TITLE = 'CO2 capture in thin-walled tubular structures'
ZH = '\u8584\u58c1\u7ba1\u72b6\u7ed3\u6784\u4e2d\u7684\u4e8c\u6c27\u5316\u78b3\u6355\u96c6'
MARK = '[data-translationunit="title"]'


class TitleTranslationTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(im, '_safe_inline', lambda html: html)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scholar_title_is_one_request_and_english_link_is_preserved(self):
        source = f'<h3><a href="{WRAPPER}">CO<sup>2</sup> capture in <font color="red">thin-walled</font> tubular structures</a></h3>'
        requests = []

        def translate(parts):
            requests.extend(parts)
            return [ZH] * len(parts)

        rendered = im.translate_html_inplace(source, translate)
        root = BeautifulSoup(rendered, 'html5lib')
        original = BeautifulSoup(source, 'html5lib')
        self.assertEqual(requests, [TITLE])
        self.assertEqual(str(root.a), str(original.a))
        self.assertEqual(root.h3.find_next_sibling().get_text(), ZH)
        self.assertEqual([n.parent.name for n in root.select(MARK)], ['body'])
        self.assertEqual(root.select_one(MARK)['data-translationmark'], 'copiedNode')
        self.assertEqual(im.translate_html_inplace(rendered, lambda _: self.fail('Title was translated twice')), rendered)
        papers = paper_links._source_hints([paper_links.Paper(TITLE)], rendered)
        self.assertEqual(papers[0].doi, '10.1234/paper')

    def test_title_link_outside_heading_is_grouped_but_controls_are_not_changed(self):
        title = 'MetaPlates for elastic buckling and underwater vibration isolation'
        source = (f'<p><a href="{WRAPPER}"><b>MetaPlates</b> for elastic buckling and underwater vibration isolation</a></p>'
                  '<a href="https://scholar.google.com/scholar_alerts">Manage alerts</a>'
                  '<a href="https://doi.org/10.1234/paper">Read article</a>')
        requests = []
        parsed = BeautifulSoup(im.translate_html_inplace(source, lambda batch: requests.extend(batch) or [ZH]*len(batch)), 'html5lib')
        self.assertEqual(requests, [title])
        self.assertEqual(parsed.p.a.find_next_sibling().get_text(), ZH)
        self.assertEqual([a.get_text() for a in parsed.find_all('a')][1:], ['Manage alerts', 'Read article'])

    def test_postprocessing_will_not_insert_a_reused_fragment_into_title(self):
        source = (f'<h2><a href="{WRAPPER}"><b>Thin shell buckling</b> under bending loads</a></h2>'
                  f'<p>Thin shell buckling <span data-translationmark="inplace">{ZH}</span></p>'
                  '<p>Thin shell buckling</p><p><a href="https://example.invalid/">Thin shell buckling</a></p>')
        corrected = BeautifulSoup(jobs._fix_repeated_inplace_spans(source), 'html5lib')
        self.assertFalse(corrected.h2.select('[data-translationmark]'))
        self.assertFalse(corrected.find_all('a')[1].select('[data-translationmark]'))
        self.assertEqual(corrected.find_all('p')[1].span.get_text(), ZH)

    def test_identical_body_nodes_do_not_merge_and_failed_titles_leave_no_markup(self):
        source = '<h1>Elastic beams in a cavity</h1><p>Elastic beams in a cavity</p><p>Elastic beams in a cavity</p>'
        rendered = BeautifulSoup(im.translate_html_inplace(source, lambda b: [b[0], ZH, ZH]), 'html5lib')
        self.assertEqual(rendered.h1.get_text(), 'Elastic beams in a cavity')
        self.assertFalse(rendered.select(MARK))
        self.assertEqual([p.span.get_text() for p in rendered.find_all('p')], [ZH, ZH])

    def test_short_batch_cannot_shift_translation_onto_a_different_title(self):
        source = '<p>English phrase</p>' * 60 + '<h2>Elastic design for shells</h2>'
        calls = []
        def translate(batch):
            calls.append(batch)
            return [ZH] if len(calls) == 1 else [ZH + ZH]
        rendered = BeautifulSoup(im.translate_html_inplace(source, translate), 'html5lib')
        self.assertEqual(list(map(len, calls)), [60, 1])
        self.assertEqual(len(rendered.select('[data-translationmark="inplace"]')), 1)
        self.assertEqual(rendered.select_one(MARK).get_text(), ZH + ZH)

    def test_notranslate_headings_and_html_like_model_output_stay_plain(self):
        source = '<h2 translate="no">Original title with an exemption</h2><h3>Research title for testing</h3>'
        payload = '<b>literal text</b>' + ZH
        rendered = BeautifulSoup(im.translate_html_inplace(source, lambda b: [payload]), 'html5lib')
        self.assertFalse(rendered.select('b'))
        self.assertFalse(rendered.h2.select('[data-translationmark]'))
        self.assertEqual(rendered.h3.find_next_sibling().get_text(), payload)

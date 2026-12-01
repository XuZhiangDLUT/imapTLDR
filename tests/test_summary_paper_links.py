import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailbot import jobs, paper_links as links

CARD = {'title_en': 'Topology optimization for robust lattice structures', 'title_zh': '稳健晶格结构优化',
        'authors': 'H Fang', 'journal': 'Journal of Testing', 'bullets': ['A point about lattice geometry.']}


class SummaryLinkStagingTest(unittest.TestCase):
    def test_disabled_and_mock_modes_make_no_lookups(self):
        with patch.object(jobs, 'Resolver') as resolver:
            for cfg, mock_mode in (({}, False), ({'paper_links': {'enabled':True}}, True)):
                render = jobs._summary_paper_link_renderer(cfg, use_mock=mock_mode)
                html = render([CARD], '<p>source</p>')
                self.assertIn(CARD['title_en'], html)
                self.assertNotIn('<a href=', html)
            resolver.assert_not_called()

    def test_enabled_passes_source_to_resolver_and_escapes_fields(self):
        with tempfile.TemporaryDirectory() as d, patch.object(jobs, '_DATA_DIR', Path(d)), patch.object(jobs, 'Resolver') as resolver:
            link = links.Link('https://link.aps.org/doi/10.1103/physrevlett.103.205503','publisher','source_doi')
            resolver.return_value.resolve.return_value = [link]
            render = jobs._summary_paper_link_renderer({'paper_links': {'enabled':True,'web_search':False, 'summary_budget_seconds':5, 'per_group_seconds':4}}, use_mock=False)
            card = dict(CARD, title_zh='<script>unsafe()</script>')
            html = render([card], '<p>source</p>')
            args, kwargs = resolver.return_value.resolve.call_args
            self.assertEqual(args, ([card],))
            self.assertEqual(kwargs, {'source_html':'<p>source</p>', 'seconds':4.})
            self.assertIn('href="'+link.url+'"', html)
            self.assertIn('&lt;script&gt;unsafe()&lt;/script&gt;', html)
            self.assertNotIn('<script>', html)

    def test_error_still_returns_a_summary_card_with_search(self):
        with tempfile.TemporaryDirectory() as d, patch.object(jobs, '_DATA_DIR', Path(d)), patch.object(jobs, 'Resolver') as resolver:
            resolver.return_value.resolve.side_effect = TimeoutError()
            render = jobs._summary_paper_link_renderer({'paper_links': {'enabled':True,'web_search':False}}, use_mock=False)
            html = render([CARD], '')
            self.assertIn(CARD['title_en'], html)
            self.assertIn('https://scholar.google.com/scholar?', html)

    def test_summary_uses_the_verified_venue_not_the_truncated_fragment(self):
        card=dict(CARD,journal='文字截断：Journal of ...')
        link=links.Link('https://doi.org/10.1103/abc-xyz','publisher','source_doi',
                        venue='Mechanics & Materials')
        rendered=jobs._article_card_html(card,link)
        self.assertIn('Mechanics &amp; Materials',rendered)
        self.assertNotIn('Journal of ...',rendered)
        self.assertIn('未核验',jobs._article_card_html(card))

    def test_rendered_link_is_not_taken_from_model_card_field(self):
        card = dict(CARD, url='javascript:alert(1)', link='https://example.invalid/unverified')
        html = jobs._article_card_html(card)
        self.assertNotIn('javascript:', html)
        self.assertNotIn('https://example.invalid', html)

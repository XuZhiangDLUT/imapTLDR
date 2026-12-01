import json
import tempfile
import time
import unittest
from pathlib import Path
from html import escape
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock

from mailbot import paper_links as pl

TITLE = 'Programmable mechanical response in orthotropic lattice structures'
ARTICLE = {'title_en': TITLE, 'authors': 'H Fang, K Wang', 'journal': 'Journal of Testing, 2026'}
DOI = '10.1103/physrevlett.103.205503'
APS = 'https://link.aps.org/doi/' + DOI


def work(title=TITLE, doi=DOI, family='Fang', publisher='https://journals.aps.org/prl/abstract/' + DOI, year=2026, kind='journal-article'):
    return {'title': [title], 'DOI': doi, 'author': [{'family': family}], 'container-title': ['Journal of Testing'],
            'published': {'date-parts': [[year]]}, 'resource': {'primary': {'URL': publisher}}, 'type': kind}


class Bib(pl.Bibliography):
    def __init__(self, works=(), pages=None):
        self.works = {pl.normalize_doi(w['DOI']): w for w in works}
        self.pages = pages or {}
        self.requests = []

    def _crossref(self, suffix, deadline):
        self.requests.append(suffix)
        if suffix.startswith('?'):
            return {'items': list(self.works.values())}
        return self.works.get(suffix[1:])

    def read(self, url, deadline, cap):
        self.requests.append(url)
        if url not in self.pages:
            raise OSError()
        return self.pages[url]


class PaperLinksTest(unittest.TestCase):
    def test_container_title_from_exact_crossref_match_becomes_venue(self):
        data=work();data['container-title']=['Journal of the Mechanics and Physics of Solids']
        data['short-container-title']=['J. Mech. Phys. Solids']
        card=dict(ARTICLE,journal='邮件中显示截断：... of the Mechanics and Physics of ...',doi=DOI)
        result=pl.Resolver(Bib([data])).resolve([card])[0]
        self.assertEqual(result.venue,data['container-title'][0])
        self.assertEqual(pl.display_journal(card['journal'],result),result.venue)
        wrong=pl.Resolver(Bib([dict(data,author=[{'family':'Other'}])])).resolve([card])[0]
        self.assertEqual(wrong.kind,'search')
        self.assertEqual(pl.display_journal(card['journal'],wrong),'未核验')
        self.assertEqual(pl.display_journal('',wrong),'未核验')
        self.assertEqual(pl.display_journal('Science',wrong),'Science')

    def test_verified_publisher_citation_journal_ignores_site_name(self):
        url='https://www.sciencedirect.com/science/article/pii/S123456789'
        citation=f'<meta name="citation_title" content="{TITLE}"><meta property="og:site_name" content="ScienceDirect">'
        venue='<meta name="citation_journal_title" content="Composite Structures">'
        bib=Bib(pages={url:(citation+venue).encode()})
        card=dict(ARTICLE,journal='截断…',source_url=url)
        self.assertEqual(pl.Resolver(bib).resolve([card])[0].venue,'Composite Structures')
        res=pl.Resolver(Bib(pages={url:citation.encode()})).resolve([card])[0]
        self.assertEqual((res.kind,res.venue),('publisher',''))

    def test_researchgate_is_not_a_venue_and_arxiv_is_marked_as_preprint(self):
        rg='https://www.researchgate.net/publication/234567890_verified_paper'
        arxiv='https://arxiv.org/abs/2611.12345'
        page=(f'<meta name="citation_title" content="{TITLE}">'
              '<meta name="citation_journal_title" content="Fake publisher">').encode()
        bib=Bib(pages={rg:page,arxiv:page}); paper=pl.Paper(TITLE)
        self.assertEqual(bib.article(paper,rg,time.monotonic()+3,'x').venue,'')
        self.assertEqual(bib.article(paper,arxiv,time.monotonic()+3,'x').venue,'arXiv（预印本）')

    def test_old_link_cache_hydrates_once_without_changing_link(self):
        card=dict(ARTICLE,journal='J. Mech. Phys. Solids')
        original=pl.Link('https://doi.org/'+DOI,'publisher','cache',DOI,TITLE)
        record=work(); record['container-title']=['Journal of the Mechanics and Physics of Solids']
        bib=Bib([record]); calls=[]
        with tempfile.TemporaryDirectory() as d:
            cache=pl.LinkCache(Path(d)/'links.sqlite3')
            key=pl.Paper.from_card(card).key; cache.put(key,original)
            solver=pl.Resolver(bib,cache=cache)
            self.assertFalse(solver.resolve([card],seconds=0)[0].venue)
            recovered=solver.resolve([card])[0]
            self.assertEqual((recovered.url,recovered.venue),(original.url,record['container-title'][0]))
            self.assertEqual(solver.resolve([card])[0].venue,recovered.venue)
            self.assertEqual(bib.requests,['/'+DOI])

    def test_source_doi_has_priority_and_clears_tracking(self):
        bio = Bib([work()])
        html = f'<a href="https://doi.org/{DOI}?user=private"><b>{TITLE}</b></a>'
        r = pl.Resolver(bio).resolve([ARTICLE], source_html=html)[0]
        self.assertEqual((r.url, r.method, r.kind), (APS, 'source_doi', 'publisher'))
        self.assertEqual(bio.requests, ['/' + DOI])

    def test_google_scholar_alert_can_supply_a_verified_direct_publisher_link(self):
        canonical = 'https://www.sciencedirect.com/science/article/pii/S123456789'
        wrapped = 'https://scholar.google.com/scholar_url?' + urlencode({
            'url': canonical + '?utm_source=alert#abstract', 'hl': 'en', 'scisig': 'not-forwarded'})
        first, rest = TITLE.split(' ', 1)
        html = (f'<a href="{escape(wrapped)}"><b>{first}</b>'
                f'<span data-translationmark="inplace">translated title fragment</span> {rest}</a>')
        meta = f'<meta name="citation_title" content="{TITLE}">'.encode()
        bio = Bib(pages={canonical: meta})
        link = pl.Resolver(bio).resolve([ARTICLE], source_html=html)[0]
        self.assertEqual((link.url, link.kind, link.method), (canonical, 'publisher', 'source_page'))
        self.assertEqual(bio.requests, [canonical])
        bad = Bib(pages={canonical: meta.replace(TITLE.encode(), b'A Different Paper')})
        self.assertEqual(pl.Resolver(bad).resolve([ARTICLE], source_html=html)[0].kind, 'search')
        mismatched = pl.Resolver(bio).resolve([dict(ARTICLE, title_en=TITLE + ' other')], source_html=html)[0]
        self.assertEqual(mismatched.kind, 'search')
        self.assertEqual(bio.requests.count(canonical), 1)

    def test_google_scholar_can_supply_a_doi_but_not_a_search_or_untrusted_target(self):
        prefix = 'https://scholar.google.com/scholar_url?'
        url = prefix + urlencode({'url': f'https://doi.org/{DOI}?x=hidden'})
        bio = Bib([work()])
        link = pl.Resolver(bio).resolve([dict(ARTICLE, source_url=url)])[0]
        self.assertEqual((link.url, link.method), (APS, 'source_doi'))
        self.assertEqual(bio.requests, ['/' + DOI])
        for raw in (
            prefix + urlencode({'url': 'http://doi.org/' + DOI}),
            prefix + urlencode({'url': 'https://scholar.google.com/scholar?q=anything'}),
            prefix + urlencode({'url': 'https://doi.org.evil.invalid/' + DOI}),
            prefix + urlencode({'url': [APS, APS]}, doseq=True),
            url.replace('scholar.google.com/', 'scholar.google.com.evil.invalid/'),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(pl._article_source_hint(raw), ('', '', ''))

    def test_direct_source_article_needs_exact_verified_citation_title(self):
        canonical = 'https://www.sciencedirect.com/science/article/pii/S123456789'
        meta = f'<meta name="citation_title" content="{TITLE}"><meta name="citation_author" content="Hongbin Fang">'.encode()
        bio = Bib(pages={canonical: meta})
        html = f'<a href="https://linkinghub.elsevier.com/retrieve/pii/S123456789?private">{TITLE}</a>'
        r = pl.Resolver(bio).resolve([ARTICLE], source_html=html)[0]
        self.assertEqual((r.url, r.method, r.kind), (canonical, 'source_page', 'publisher'))
        self.assertEqual(bio.requests, [canonical])

    def test_unrelated_anchor_doi_not_used(self):
        bio = Bib([work()]); html = f'<a href="https://doi.org/{DOI}">Related reading</a>'
        r = pl.Resolver(bio).resolve([ARTICLE], source_html=html)[0]
        self.assertEqual(r.method, 'crossref_title')
        self.assertTrue(bio.requests[0].startswith('?'))

    def test_title_and_author_conflicts_do_not_link_similar_article(self):
        for w in [work(title=TITLE + ' in helium'), work(family='Smythe'), work(year=2022)]:
            with self.subTest(w=w['title'], author=w['author'], year=w['published']):
                r = pl.Resolver(Bib([w])).resolve([dict(ARTICLE, doi=DOI)])[0]
                self.assertEqual(r.kind, 'search')
                self.assertFalse(r.doi)
                self.assertEqual(parse_qs(urlsplit(r.url).query)['q'], [f'"{TITLE}"'])

    def test_exact_but_ambiguous_dois_require_more_evidence(self):
        bio = Bib([work(), work(doi='10.1016/j.xxx.1', publisher='')])
        self.assertEqual(pl.Resolver(bio).resolve([ARTICLE])[0].kind, 'search')

    def test_published_version_outranks_preprint(self):
        preprint = work(doi='10.48550/arxiv.2611.12345', publisher='', kind='posted-content')
        self.assertEqual(pl.Resolver(Bib([preprint, work()])).resolve([ARTICLE])[0].kind, 'publisher')
        self.assertEqual(pl.Resolver(Bib([preprint])).resolve([ARTICLE])[0].kind, 'open_access')

    def test_open_access_web_candidate_verified_against_repository(self):
        repo = 'https://arxiv.org/abs/2611.12345'
        html = f'<meta name="citation_title" content="{TITLE}"><meta name="citation_author" content="Hongbin Fang">'.encode()
        bio = Bib(pages={repo:html})
        lookup = lambda papers, deadline: {papers[0].key: {'url':repo + '?tracking=ignored'}}
        result = pl.Resolver(bio, lookup).resolve([ARTICLE])[0]
        self.assertEqual((result.kind, result.url), ('open_access', repo))
        self.assertIn(repo, bio.requests)

    def test_researchgate_requires_exact_bibliographic_page(self):
        rg = 'https://www.researchgate.net/publication/234567890_verified_paper'
        verify = lambda papers, deadline: {papers[0].key:{'url':rg}}
        bad = b'<meta property="og:title" content="Log in to ResearchGate">'
        ok = f'<meta property="og:title" content="{TITLE}">'.encode()
        self.assertEqual(pl.Resolver(Bib(pages={rg:bad}),verify).resolve([ARTICLE])[0].kind, 'search')
        self.assertEqual(pl.Resolver(Bib(pages={rg:ok}),verify).resolve([ARTICLE])[0].kind, 'researchgate')

    def test_wrong_web_doi_or_unapproved_url_can_only_give_search(self):
        bio = Bib([work(title=TITLE + ' different')])
        def lookup(papers, deadline):
            return {papers[0].key: {'doi':DOI, 'url':'https://journals.aps.org.evil.invalid/10.1103/abc'}}
        link = pl.Resolver(bio, lookup).resolve([ARTICLE])[0]
        self.assertEqual(link.kind, 'search')
        self.assertFalse(any('evil.invalid' in r for r in bio.requests))

    def test_html_render_rejects_non_https_and_script_like_url(self):
        for unsafe in ('javascript:alert(1)', 'https://journals.aps.org@127.0.0.1/10.1103/123', 'https://x.arxiv.org.invalid/abs/2611.12345', 'https://scholar.google.com/redirect'):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(pl.render_link_html(pl.Link(unsafe, 'publisher', 'untrusted')), '')
        q=pl.scholar_link(pl.Paper(TITLE + '<test> & topics'))
        self.assertIn('%3Ctest%3E', pl.render_link_html(q))
        self.assertNotIn('<test>', pl.render_link_html(q))
        self.assertEqual(pl.render_link_html(None), '')

    def test_verified_cache_reuses_links_but_unverified_failures_are_not_cached(self):
        with tempfile.TemporaryDirectory() as d:
            c=pl.LinkCache(Path(d)/'links.sqlite3'); bio = Bib([work()]); r=pl.Resolver(bio, cache=c)
            first=r.resolve([ARTICLE])[0]; second=r.resolve([ARTICLE])[0]
            self.assertEqual(first.url, second.url)
            self.assertEqual(second.method, 'cache'); self.assertEqual(len(bio.requests),1)
            none={'title_en':'A different fictitious subject of research'}
            self.assertEqual(r.resolve([none])[0].kind, 'search')
            self.assertIsNone(c.get(pl.Paper.from_card(none).key))

    def test_disabled_or_broken_web_does_not_prevent_link(self):
        bio = Bib()
        def crash(*a): raise TimeoutError()
        self.assertEqual(pl.Resolver(bio,crash).resolve([ARTICLE])[0].kind, 'search')
        bio.requests.clear()
        self.assertEqual(pl.Resolver(bio,crash).resolve([ARTICLE],seconds=0)[0].kind, 'search')
        self.assertFalse(bio.requests)

    def test_responses_sends_only_bibliographic_fields_and_checks_tool_call(self):
        query = pl.Paper.from_card(dict(ARTICLE, authors='H Fang fang@example.invalid', bullets=['secret context'], source_url='https://elsewhere.invalid/private'))
        resp = SimpleNamespace(output=[SimpleNamespace(type='web_search_call')],output_text=json.dumps({'papers':[{'id':'1','doi':DOI,'url':APS+'?utm_source=skip'}]}))
        events = [SimpleNamespace(type='response.completed',response=resp)]
        cm=Mock(); cm.__enter__=Mock(return_value=iter(events)); cm.__exit__=Mock(return_value=False)
        client=Mock(); client.with_options.return_value.responses.create.return_value=cm
        result=pl.ResponsesLookup(client)([query],time.monotonic()+12)
        self.assertEqual(result[query.key], {'doi': DOI, 'url': APS})
        kwargs=client.with_options.return_value.responses.create.call_args.kwargs
        data=json.loads(kwargs['input'])[0]
        self.assertEqual(set(data), {'id','title','authors','journal','year'})
        self.assertNotIn('@', data['authors']); self.assertNotIn('secret', kwargs['input'])
        resp.output = [SimpleNamespace(type='message')]; cm.__enter__.return_value=iter(events)
        self.assertEqual(pl.ResponsesLookup(client)([query],time.monotonic()+12),{})

    def test_duplicate_web_ids_not_trusted(self):
        p=pl.Paper.from_card(ARTICLE); adapter=pl.ResponsesLookup(Mock())
        adapter._request=Mock(return_value=[{'id':'1','doi':DOI},{'id':'1','doi':'10.1234/a'}])
        self.assertEqual(adapter([p],time.monotonic()+12),{})


if __name__ == '__main__':
    unittest.main()

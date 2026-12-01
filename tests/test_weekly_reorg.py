import json
from datetime import datetime
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from imapclient.exceptions import IMAPClientError
from mailbot import weekly_cards as w, weekly_reorg as q
from mailbot.imap_client import parse_message
from mailbot.paper_links import Link, Resolver

ACCOUNT='test@example.invalid'
TITLE='Topology optimization for robust lattice structures'
SETTINGS=dict(cards_per_volume=25,chunk_chars=3500,link_seconds=0,concurrency=6,timeout=15)
FROZEN=datetime(2026,12,1,8)
SUB='[机器总结] 三日重整（2026-07-10 ~ 2026-07-12）'


def make_card(title=TITLE,source='S1',score=.8,carry=False):
    return w.PaperCard(title, '晶格拓扑优化', 'J Fang', 'Science', ['一个要点'], '相关', score, {source}, carry=carry)


class FakeModel:
    def __init__(self, mode='none'):
        self.mode=mode
        self.calls=[]
    def extract(self,batches):
        self.calls.append(batches)
        if self.mode=='fail':
            raise RuntimeError('Test failure')
        if self.mode=='one':
            return [make_card(source=batches[0][0].source_id)]
        return []


class Mailbox:
    def __init__(self):
        self.boxes={}; self.epoch=55; self.active=''; self.readonly=False
        self.events=[]; self.rejected=0; self.lost=False; self.missing_receipt=False
        self.seen_remove_fails=False; self.partial=set()
    def folder(self,name):
        return self.boxes.setdefault(name,{})
    def seed(self,folder,subject,html=None,text=None,from_=ACCOUNT,auto=True,unseen=True):
        rows=self.folder(folder); uid=max(rows,default=0)+1
        msg=EmailMessage(policy=SMTP); msg['From']=from_; msg['Subject']=subject; msg['Message-ID']=f'<source-{uid}@example.invalid>'
        if auto:msg['Auto-Submitted']='auto-generated'
        msg.set_content(html or text or '', subtype='html' if html is not None else 'plain')
        rows[uid]=(msg.as_bytes(),set() if unseen else {q.SEEN})
        return uid
    def select_folder(self,folder,readonly=False):
        self.active=folder; self.readonly=readonly
        return self.folder_status(folder,[])
    def folder_status(self,f,x):
        return {b'UIDVALIDITY':self.epoch,b'UIDNEXT':max(self.folder(f),default=0)+1}
    def search(self,criteria):
        rows=self.folder(self.active)
        out=set(rows)
        if 'UNSEEN' in criteria:
            out={i for i in out if q.SEEN not in rows[i][1]}
        if 'UID' in criteria:
            ranges=criteria[criteria.index('UID')+1]; selected=set()
            for token in ranges.split(','):
                if ':' in token:
                    lo,hi=map(int,token.split(':')); selected.update(range(lo,hi+1))
                else:selected.add(int(token))
            out &= selected
        return sorted(out)
    def fetch(self,uids,fields):
        rows=self.folder(self.active); out={}
        for uid in uids:
            if uid not in rows:continue
            raw,fs=rows[uid]; d={}
            for field in fields:
                if field==b'FLAGS':d[field]=tuple(fs)
                elif field==b'BODY.PEEK[]':d[b'BODY[]']=raw
                elif field.startswith(b'BODY.PEEK[HEADER'):
                    data=raw.split(b'\r\n\r\n',1)[0]+b'\r\n\r\n' if b'\r\n\r\n' in raw else raw.split(b'\n\n',1)[0]+b'\n\n'
                    if field==q.HEAD and uid in self.partial:
                        data=data.rstrip()+b'\r\n'
                    d[field.replace(b'.PEEK',b'')]=data
                else:raise AssertionError(field)
            out[uid]=d
        return out
    def append(self,f,data,flags):
        assert not self.readonly
        self.events.append(('append',f))
        if self.rejected:
            self.rejected-=1
            raise IMAPClientError('append failed: System busy')
        if self.missing_receipt:
            raise TimeoutError('no observable delivery')
        rows=self.folder(f); uid=max(rows,default=0)+1
        rows[uid]=(data,{q.SEEN})
        if self.lost:
            self.lost=False
            raise TimeoutError('after server accepted it')
        return f'[APPENDUID {self.epoch} {uid}] append ok'.encode()
    def add_flags(self,uids,flags):
        assert not self.readonly
        self.events.append(('mark',self.active,tuple(uids)))
        for u in uids:self.folder(self.active)[u][1].update(flags)
    def remove_flags(self,uids,flags):
        assert not self.readonly
        self.events.append(('unread-output',self.active,tuple(uids)))
        if not self.seen_remove_fails:
            for u in uids:self.folder(self.active)[u][1].difference_update(flags)
    def outputs(self,f='INBOX'):
        return {u:parse_message(m) for u,(m,_) in self.folder(f).items() if parse_message(m).get(q.ID_HEADER)}
    def seen(self,uid,f='INBOX'):
        return q.SEEN in self.folder(f)[uid][1]


class ReorgTest(unittest.TestCase):
    def setUp(self):
        self.box=Mailbox(); self.model=FakeModel()
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dbpath=Path(self.tmp.name)/'state.sqlite3'; self.state=q.State(self.dbpath)
        self.addCleanup(self.state.close)
        self.resolver=Resolver()
    def structured(self,title=TITLE,folder='INBOX',kind='summary',auto=True,n=1):
        cards=[make_card(title if n==1 else title+' paper '+str(j)) for j in range(n)]
        html=w.mail_html(cards,folder,1,1,1,'2026-W40')
        return self.box.seed(folder,SUB if kind=='legacy' else '[机器总结] scholar...',html=html,auto=auto)
    def translated(self,text=TITLE,folder='INBOX'):
        return self.box.seed(folder,'[机器翻译] scholar...',text=text)
    def run_folder(self,folder='INBOX',deliver=True,limit=None):
        with patch.object(q,'deliver_plan',wraps=lambda *args,**kwargs:self._original(*args,**kwargs,sleep=lambda _:None)):
            return q.process_folder(self.box,self.state,folder,ACCOUNT,{},self.model,self.resolver,SETTINGS,deliver=deliver,limit=limit,now=FROZEN)
    def _original(self,*args,**kw):
        return DELIVER(*args,**kw)

    def test_historical_no_auto_is_included_and_normal_is_never_marked(self):
        old=self.structured(kind='legacy',auto=False); nonbot=self.box.seed('INBOX','Hello',text='personal')
        spoof=self.box.seed('INBOX',SUB,text='other',from_='other@example.invalid')
        r=self.run_folder()
        self.assertEqual(r['source_kinds'],{'legacy':1})
        self.assertTrue(self.box.seen(old)); self.assertFalse(self.box.seen(nonbot)); self.assertFalse(self.box.seen(spoof))
        out=[u for u in self.box.outputs()];self.assertEqual(len(out),1);self.assertFalse(self.box.seen(out[0]))
        self.assertEqual(self.run_folder()['skip'],'no new inputs')
        self.assertEqual(len(self.box.outputs()),1)

    def test_preview_exercises_cards_models_and_linking_without_writes(self):
        self.structured(kind='legacy'); self.translated()
        self.model.mode='one'
        r=self.run_folder(deliver=False)
        self.assertEqual(r['sources'],2); self.assertEqual(r['cards'],1); self.assertEqual(r['links'],{'search':1})
        self.assertEqual(self.box.events,[]); self.assertFalse(self.state.pending('INBOX'))
        self.assertEqual(len(self.model.calls),1)

    def test_no_match_never_emails_or_marks_and_unchanged_is_skipped(self):
        u=self.translated('No relevant papers in this update.')
        self.assertEqual(self.run_folder()['skip'],'no new matching papers')
        self.assertFalse(self.box.seen(u)); self.assertEqual(self.box.events,[])
        self.assertEqual(self.run_folder()['skip'],'only weekly or already checked unchanged')
        self.assertEqual(len(self.model.calls),1)

    def test_mixed_matching_and_zero_hit_only_marks_contributing_source(self):
        a=self.structured(); b=self.translated('Nothing useful this week')
        r=self.run_folder(); self.assertEqual(r['kept'],1)
        self.assertTrue(self.box.seen(a));self.assertFalse(self.box.seen(b))
        self.assertEqual(len(self.state.read_checks('INBOX',55)),1)

    def test_unread_weekly_is_carried_and_duplicate_only_does_not_reissue(self):
        self.structured(kind='legacy'); self.run_folder(); first=[u for u in self.box.outputs()][0]
        dupe=self.structured(); s=self.run_folder()
        self.assertIn('already covered',s['skip']); self.assertFalse(self.box.seen(first));self.assertFalse(self.box.seen(dupe))
        self.structured('A different approach for fracture modeling of graded beams')
        r=self.run_folder()
        self.assertEqual(r['cards'],2); self.assertTrue(self.box.seen(first));self.assertFalse(self.box.seen(dupe))
        newest=max(self.box.outputs()); self.assertFalse(self.box.seen(newest))
        self.assertEqual(len(self.box.outputs()),2)

    def test_25_per_volume_without_3_volume_cap_and_ordered_writes(self):
        uid=self.structured(n=81)
        r=self.run_folder(); self.assertEqual((r['cards'],r['volumes']),(81,4))
        counts=[]
        from mailbot.imap_client import pick_html_or_text
        for _,m in self.box.outputs().items():
            h,_=pick_html_or_text(m); counts.append(h.count('data-imaptldr-paper="1"'))
        self.assertEqual(counts,[25,25,25,6]);self.assertTrue(self.box.seen(uid))
        self.assertEqual([ev[0] for ev in self.box.events],['append','unread-output']*4+['mark'])

    def test_verified_doi_unifies_different_titles_before_volume_render(self):
        first=self.structured()
        second=self.structured('An alternative bibliographic title for the same lattice paper')
        same=Link('https://link.aps.org/doi/10.1103/abc-xyz','publisher','crossref','10.1103/abc-xyz')
        class Reporter:
            def resolve(self,cards,seconds):return [same for card in cards]
        self.resolver=Reporter()
        r=self.run_folder()
        self.assertEqual((r['cards'],r['volumes'],r['marked']),(1,1,2))
        self.assertTrue(self.box.seen(first) and self.box.seen(second))

    def test_link_budget_covers_all_groups_including_historical_tail(self):
        self.structured(n=54)
        groups=[]
        class Reporter:
            def resolve(self,cards,seconds):
                groups.append(len(cards)); return []
        self.resolver=Reporter()
        r=self.run_folder(deliver=False)
        self.assertEqual(groups,[16,16,16,6]); self.assertEqual(r['links'],{'search':54})

    def test_lost_ack_recovers_exact_volume_without_duplicating_it(self):
        uid=self.structured(n=28); self.box.lost=True
        with self.assertRaisesRegex(q.Hold,'outcome unknown'):
            self.run_folder()
        self.assertEqual(len(self.box.outputs()),1); self.assertFalse(self.box.seen(uid))
        r=self.run_folder(); self.assertEqual(r['resumed'],1); self.assertEqual(len(self.box.outputs()),2)
        self.assertEqual(sum(ev[0]=='append' for ev in self.box.events),2)
        self.assertTrue(self.box.seen(uid))

    def test_rejected_append_is_retriable_but_never_marks_input_early(self):
        uid=self.structured(); self.box.rejected=3
        with self.assertRaisesRegex(q.Hold,'server rejected'):
            self.run_folder()
        self.assertEqual(len(self.box.outputs()),0);self.assertFalse(self.box.seen(uid))
        self.assertEqual(self.state.pending('INBOX')[0]['parts'][0]['phase'],'queued')
        self.run_folder(); self.assertTrue(self.box.seen(uid))

    def test_unknown_absence_is_never_blindly_re_appended(self):
        uid=self.structured(); self.box.missing_receipt=True
        with self.assertRaisesRegex(q.Hold,'outcome unknown'):
            self.run_folder()
        self.box.missing_receipt=False
        with self.assertRaisesRegex(q.Hold,'no exact receipt'):
            self.run_folder()
        self.assertEqual(self.box.events,[('append','INBOX')]); self.assertFalse(self.box.seen(uid))

    def test_unread_flag_must_be_verified_and_epoch_is_checked(self):
        u=self.structured(); self.box.seen_remove_fails=True
        with self.assertRaisesRegex(q.Hold,'unread flag'):
            self.run_folder()
        self.assertFalse(self.box.seen(u)); self.assertEqual(len(self.box.outputs()),1)
        self.box.seen_remove_fails=False; self.box.epoch+=1
        with self.assertRaisesRegex(q.Hold,'UIDVALIDITY changed'):
            self.run_folder()
        self.assertFalse(self.box.seen(u)); self.assertEqual(len(self.box.outputs()),1)

    def test_source_no_match_never_uses_other_folder(self):
        f=w.JOURNAL_ROOT+'AFM'; other=w.JOURNAL_ROOT+'ResearchGate'
        a=self.structured(folder=f); b=self.structured(folder=other)
        self.run_folder(f)
        self.assertEqual(len(self.box.outputs(f)),1); self.assertEqual(len(self.box.outputs()),0)
        self.assertTrue(self.box.seen(a,f)); self.assertFalse(self.box.seen(b,other))

    def test_model_failure_does_not_consume_or_record_sources(self):
        u=self.translated();self.model.mode='fail'
        with self.assertRaises(RuntimeError):self.run_folder()
        self.assertFalse(self.box.seen(u));self.assertEqual(self.box.events,[])
        self.assertFalse(self.state.read_checks('INBOX',55))

    def test_literal_without_header_blank_line_uses_full_peek(self):
        u=self.structured();self.box.partial.add(u)
        epoch,c=q.read_sources(self.box,'INBOX',ACCOUNT,{})
        self.assertEqual((epoch,[s.uid for s in c]),(55,[u])); self.assertFalse(self.box.seen(u))

    def test_readonly_no_state_file_is_not_created(self):
        p=Path(self.tmp.name)/'never-created.sqlite3'; db=q.State(p,readonly=True)
        self.assertEqual(db.pending('INBOX'),[]); db.close(); self.assertFalse(p.exists())


DELIVER=q.deliver_plan


class CardTest(unittest.TestCase):
    def test_model_exact_sources_and_all_chunks(self):
        batches=w.plan_text_requests([w.TextSource('S1','x'*10000+' FINAL TAIL')],3500)
        self.assertGreater(len(batches),2); self.assertTrue(batches[-1][-1].text.endswith('FINAL TAIL'))
        self.assertTrue(all(len(xs)<=10 and sum(len(x.text) for x in xs)<=3500 for xs in batches))
        card={'title_en':TITLE,'title_zh':'', 'journal':'Science','authors':'','bullets':['X'],'score':.8,'relevance':'','source_ids':['S1']}
        raw={'articles':[card],'covered_source_ids':['S1']}; data=[w.TextSource('S1','Journal says: '+TITLE)]
        self.assertEqual(len(w.validate_model_output(raw,data)),1)
        raw['articles']=[dict(card,title_en='Unrelated fabricated article')]
        with self.assertRaisesRegex(ValueError,'cannot be traced'):w.validate_model_output(raw,data)
        with self.assertRaisesRegex(ValueError,'coverage'):w.validate_model_output({'articles':[],'covered_source_ids':[]},data)

    def test_translated_link_hint_is_title_specific_and_tracking_free(self):
        html='<a href="https://doi.org/10.1103/abc-xyz?private">'+TITLE+' <span data-translationmark="inplace">译文</span></a>'
        result=w.parse_source(html,None,'translation','S1')
        self.assertNotIn('译文',result.plain)
        self.assertEqual(result.source_hints,{w.title_key(TITLE):'https://doi.org/10.1103/abc-xyz'})

    def test_scholar_alert_hint_is_forwarded_as_the_direct_target(self):
        from html import escape
        from urllib.parse import urlencode
        target = 'https://onlinelibrary.wiley.com/doi/10.1002/adma.202610000'
        wrapped = 'https://scholar.google.com/scholar_url?' + urlencode({
            'url': target + '?utm_source=google', 'scisig': 'discarded'})
        html = f'<div><a href="{escape(wrapped)}">{TITLE}</a></div>'
        result = w.parse_source(html, None, 'translation', 'S1')
        self.assertIsNone(result.cards)
        self.assertEqual(result.source_hints, {w.title_key(TITLE): target})

    def test_old_verified_links_and_wording_are_carried_forward(self):
        old=make_card(source='S1',carry=True);old.link=Link('https://link.aps.org/doi/10.1103/abc-xyz','publisher','checked','10.1103/abc-xyz')
        html=w.mail_html([old],'INBOX',1,1,1,'2026-W01')
        p=w.parse_source(html,None,'weekly','S1');self.assertEqual(p.cards[0].link.url,old.link.url)
        same=make_card(source='S2',score=.98);same.bullets=['fresh text']
        both=w.merge_cards([same,p.cards[0]])
        self.assertEqual(len(both),1);self.assertEqual(both[0].source_ids,{'S1','S2'});self.assertEqual(both[0].bullets,old.bullets)

    def test_existing_weekly_link_can_gain_venue_and_survives_carry_forward(self):
        from dataclasses import replace
        from unittest.mock import Mock
        card=make_card(); card.journal='emails...'
        card.link=Link('https://link.aps.org/doi/10.1103/abc-xyz','publisher','checked','10.1103/abc-xyz')
        r=Mock(); r.resolve.return_value=[replace(card.link,venue='Physical Review Letters')]
        w.attach_links([card],r,5)
        self.assertEqual(r.resolve.call_args.args[0][0]['_verified_link'].url,card.link.url)
        html=w.mail_html([card],'INBOX',1,1,1,'2026-W49')
        self.assertIn('Physical Review Letters',html)
        self.assertNotIn('emails...',html)
        reread=w.parse_source(html,None,'weekly','S2').cards[0]
        self.assertEqual((reread.link.url,reread.link.venue,reread.journal),
                         (card.link.url,'Physical Review Letters','Physical Review Letters'))
        r.reset_mock();w.attach_links([reread],r,5);r.resolve.assert_not_called()

    def test_volume_subject_serializes_counter_as_rfc2047_without_ascii_gaps(self):
        from email import policy
        from email.header import decode_header
        from email.parser import BytesHeaderParser
        from bs4 import BeautifulSoup
        import re

        account='mail@example.invalid'
        for folder in ('INBOX', w.JOURNAL_ROOT+'复合材料及结构力学研究论文精选'*6):
            plan=q._make_plan(account,folder,1,[],[],[make_card()]*26,1,datetime(2026,12,1))
            for n in (1,13,26):
                part=plan['parts'][n-1]
                wire=q._part_message(plan,part,account).as_bytes()
                raw=BytesHeaderParser(policy=policy.compat32).parsebytes(wire)['Subject']
                decoded=decode_header(raw)
                expected=f'第 {n:02d}/26 封'
                self.assertRegex(raw, r'^=\?utf-8\?b\?[^?]+\?=(?:\r?\n =\?utf-8\?b\?[^?]+\?=)*$')
                self.assertTrue(all(len(word)<=75 for word in re.findall(r'=\?.*?\?=',raw)))
                first=re.split(r'\s+',raw)[0]
                self.assertIn(expected,decode_header(first)[0][0].decode('utf-8'))
                self.assertEqual(''.join(data.decode(charset) for data,charset in decoded),part['subject'])
                parsed=q.parse_message(wire)
                self.assertEqual(str(parsed['Subject']),part['subject'])
                self.assertTrue(q._same_output(parsed,part))
                html=BeautifulSoup(q.pick_html_or_text(parsed)[0],'html.parser')
                self.assertIn(expected,html.get_text(' ',strip=True))
                self.assertIn(f'#{n:02d}',html.get_text(' ',strip=True))

    def test_new_styles_and_legacy_rows_keep_full_card_data(self):
        from bs4 import BeautifulSoup
        card=make_card(carry=True)
        card.title_zh='结构力学 <示例>'
        card.authors='A & B';card.journal='Science & Mechanics'
        card.bullets=['保留要点 <示例>','另一个要点']
        card.relevance='相关性说明 & 适用范围'
        card.provenance=['第一封邮件','第二封邮件']
        card.link=Link('https://link.aps.org/doi/10.1103/abc-xyz','publisher','checked','10.1103/abc-xyz')
        html=w.mail_html([card],'INBOX',2,3,8,'2026-W49',start_index=26)
        soup=BeautifulSoup(html,'html.parser')
        self.assertEqual(soup.html['lang'],'zh-CN')
        self.assertIsNone(soup.find('示例'))
        self.assertIn('Georgia',html)
        box=soup.select_one('[data-imaptldr-paper]')
        self.assertIn('border:2px solid',box['style'])
        self.assertIn('border-left:5px solid',box['style'])
        self.assertIn('margin:0 0 16px',box['style'])
        self.assertIn('font-size:18px',box.find('div',style=lambda t:t and 'font-weight:700;color:#10264a' in t)['style'])
        self.assertIn('font-size:16px',box.find('div',style=lambda t:t and 'Georgia' in t)['style'])
        self.assertIn('研究要点',soup.get_text(' ',strip=True))
        self.assertIn('#26',soup.get_text(' ',strip=True))
        self.assertEqual(soup.a['href'],card.link.url)
        self.assertEqual(soup.a['data-paper-doi'],card.link.doi)
        for candidate in (html, """<div data-imaptldr-paper="1" data-paper-score="0.8000">
<div><strong>中文标题：</strong>结构力学 &lt;示例&gt;</div><div>English Title: {TITLE}</div>
<div>期刊/来源：Science &amp; Mechanics</div><div>Authors: A &amp; B</div>
<a href="https://link.aps.org/doi/10.1103/abc-xyz" data-paper-link="publisher" data-paper-doi="10.1103/abc-xyz">出版商论文页</a>
<ul><li>保留要点 &lt;示例&gt;</li><li>另一个要点</li></ul><div><div>相关性：相关性说明 &amp; 适用范围</div><div>来源：第一封邮件；第二封邮件</div></div></div>""".replace('{TITLE}',TITLE)):
            parsed=w.parse_source(candidate,None,'weekly','S1').cards[0]
            for name in ('title_zh','title_en','authors','journal','bullets','relevance','provenance','score'):
                self.assertEqual(getattr(parsed,name),getattr(card,name),name)
            self.assertEqual(parsed.link.url,card.link.url)

    def test_optional_fields_and_only_english_render_without_dupes_or_empty_labels(self):
        from bs4 import BeautifulSoup
        soup=BeautifulSoup(w.mail_html([w.PaperCard(TITLE)],'AFM',1,1,1,'2026-W49'),'html.parser')
        text=soup.get_text(' ',strip=True)
        self.assertEqual(text.count(TITLE),1)
        for label in ('中文标题：','Authors:','期刊/来源：','研究要点','相关性：'):
            self.assertNotIn(label,text)
        card=w.parse_source(str(soup),None,'weekly','S1').cards[0]
        self.assertEqual((card.title_en,card.title_zh),(TITLE,''))

    def test_weekly_header_without_marker_cannot_be_consumed(self):
        with self.assertRaises(ValueError):w.parse_source('<html><body>partial cache</body></html>',None,'weekly','S1')

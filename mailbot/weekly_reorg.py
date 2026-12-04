"""Weekly machine reorganization with an at-most-once IMAP delivery journal."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from email import policy
from email.charset import BASE64, Charset
from email.header import Header
from email.utils import parseaddr
from hashlib import sha256
import json
import logging
import re
import sqlite3
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from imapclient.exceptions import IMAPClientError

from . import digest_layout as layout
from .config import load_config
from .imap_client import build_email, connect, fetch_raw, parse_message, pick_html_or_text
from .paper_links import LinkCache, Resolver, ResponsesLookup
from .research_prompt import read_research_prompt
from .weekly_cards import (ID_HEADER, JOURNAL_ROOT, OUTPUT_PREFIX, PAPER_FOLDERS, STATE_VERSION, VERSION_HEADER,
                           TextSource, WeeklyModel, attach_links, mail_html, merge_cards, parse_source,
                           plan_text_requests, stable_digest_key, subject_kind, volume_number)

LOG = logging.getLogger('mailbot.weekly_reorg')
ROOT = Path(__file__).resolve().parents[1]
HEAD = b'BODY.PEEK[HEADER.FIELDS (SUBJECT FROM MESSAGE-ID AUTO-SUBMITTED X-IMAPTLDR-REORG-ID X-IMAPTLDR-REORG-VERSION)]'
SEEN = b'\\Seen'
_VOLUME_POLICY = policy.SMTP.clone(refold_source='none')
_SUBJECT_CHARSET = Charset('utf-8')
_SUBJECT_CHARSET.header_encoding = BASE64


class Hold(Exception):
    """Do not proceed when IMAP data or delivery state is uncertain."""


def chunks(xs,n):
    for j in range(0,len(xs),n):
        yield xs[j:j+n]


def header(m,name):
    return str(m.get(name) or '').strip()


@dataclass(frozen=True)
class Source:
    uid: int
    mid: str
    kind: str
    digest: str = ''
    subject: str = ''

    @property
    def id(self):
        return 'S'+str(self.uid)


class State:
    def __init__(self,path, *, readonly=False):
        self.db = None
        path = Path(path)
        if readonly and not path.is_file():
            return
        self.db=sqlite3.connect(path.as_uri()+'?mode=ro' if readonly else path,uri=readonly,timeout=5)
        if readonly:
            self.db.execute('PRAGMA query_only=ON')
            return
        self.db.execute('PRAGMA synchronous=FULL')
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS batches (key TEXT PRIMARY KEY, folder TEXT NOT NULL, pending INTEGER NOT NULL, payload TEXT NOT NULL, updated INTEGER NOT NULL)')
            self.db.execute('CREATE INDEX IF NOT EXISTS pending_folder ON batches(folder,pending)')
            self.db.execute('CREATE TABLE IF NOT EXISTS checked (folder TEXT NOT NULL, uidv INTEGER NOT NULL, uid INTEGER NOT NULL, mid TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(folder,uidv,uid,mid))')

    def close(self):
        if self.db is not None:
            self.db.close()

    def pending(self,folder):
        if self.db is None:
            return []
        return [json.loads(p) for p, in self.db.execute('SELECT payload FROM batches WHERE folder=? AND pending=1 ORDER BY updated,key',(folder,))]

    def read_checks(self,folder,uidv):
        if self.db is None:
            return {}
        rows=self.db.execute('SELECT uid,mid,digest FROM checked WHERE folder=? AND uidv=?',(folder,uidv))
        return {(u,m):d for u,m,d in rows}

    def save(self,plan, *, complete=False):
        # Completed plans retain IDs/receipts, not rendered card text.
        data=plan if not complete else dict(plan,parts=[{k:v for k,v in p.items() if k!='html'} for p in plan['parts']])
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO batches VALUES (?,?,?,?,?)',(plan['key'],plan['folder'],not complete,json.dumps(data,ensure_ascii=False),int(time.time())))

    def put_checks(self,folder,uidv,refs):
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO checked VALUES (?,?,?,?,?)',((folder,uidv,s['uid'],s['mid'],s['digest']) for s in refs))


def _num(d,name):
    n=d.get(name.encode()) or d.get(name)
    return n if isinstance(n,int) and n>0 else 0


def selected(client,folder,*,readonly):
    status=client.select_folder(folder,readonly=readonly)
    uidv,nxt=_num(status,'UIDVALIDITY'),_num(status,'UIDNEXT')
    if not uidv or not nxt:
        s=client.folder_status(folder,[b'UIDVALIDITY',b'UIDNEXT'])
        uidv,nxt=uidv or _num(s,'UIDVALIDITY'),nxt or _num(s,'UIDNEXT')
    if not uidv or not nxt:
        raise Hold('UIDVALIDITY or UIDNEXT unavailable')
    return uidv,nxt


def _complete_header(raw):
    return isinstance(raw,bytes) and bool(raw.strip()) and (b'\r\n\r\n' in raw or b'\n\n' in raw)


def headers(client,uids,*,strict=True):
    out={}
    for group in chunks(uids,60):
        if not group:
            continue
        result=client.fetch(group,[HEAD])
        for u in group:
            row=result.get(u) or {}
            raw=next((v for k,v in row.items() if isinstance(k,bytes) and k.startswith(b'BODY[')),None)
            if not _complete_header(raw):
                # QQ can omit the blank line for some HEADER.FIELDS literals.
                # Ask for the full raw header with PEEK rather than guessing completeness.
                full=client.fetch([u],[b'BODY.PEEK[HEADER]'])
                raw=(full.get(u) or {}).get(b'BODY[HEADER]')
            if _complete_header(raw):
                out[u]=parse_message(raw)
            elif strict:
                raise Hold('candidate MIME headers unavailable')
    return out


def uid_search(client, lower, upper, *, only_unseen=False):
    found=[]
    for a in range(lower,upper+1,600):
        b=min(a+599,upper)
        parts=['UID',f'{a}:{b}']
        if only_unseen:
            parts.append('UNSEEN')
        vals=client.search(parts)
        if not isinstance(vals,(list,tuple)) or any(not isinstance(v,int) or not a<=v<=b for v in vals):
            raise Hold('invalid UID search response')
        found.extend(vals)
        if b<upper:
            time.sleep(.04)
    return sorted(set(found))


def flags(client,uids):
    out={}
    for group in chunks(uids,60):
        received=client.fetch(group,[b'FLAGS'])
        for u in group:
            f=(received.get(u) or {}).get(b'FLAGS')
            if f is None:
                raise Hold('FLAGS unavailable')
            out[u]={v.encode() if isinstance(v,str) else v for v in f}
    return out


def _same_epoch(actual,expected):
    if actual != expected:
        raise Hold('mail folder UIDVALIDITY changed')


def read_sources(client,folder,email,prefix):
    uidv,nxt=selected(client,folder,readonly=True)
    ids=uid_search(client,1,nxt-1,only_unseen=True)
    candidates=[]
    for uid,m in headers(client,ids).items():
        subject=header(m,'Subject')
        address=parseaddr(header(m,'From'))[1].casefold()
        kind=subject_kind(subject,address==email.casefold(),header(m,'Auto-Submitted').casefold()=='auto-generated',
                          header(m,ID_HEADER),prefix.get('summarize','[机器总结]'),prefix.get('translate','[机器翻译]'))
        mid=header(m,'Message-ID')
        if kind and mid:
            candidates.append(Source(uid,mid,kind,subject=' '.join(subject.split())[:155]))
    return uidv,candidates


def _same_output(header_msg,part):
    return (header_msg is not None and header(header_msg,ID_HEADER)==part['id']
            and header(header_msg,VERSION_HEADER)==STATE_VERSION and header(header_msg,'Message-ID')==part['mid'])


def _part_message(plan,part,account):
    msg=build_email(part['subject'],account,account,part['html'],None)
    # Some webmail clients drop plain ASCII between encoded words in a mixed
    # Subject. Serialize all of it as UTF-8 Base64 encoded words instead.
    msg.policy = _VOLUME_POLICY
    encoded = Header(part['subject'], _SUBJECT_CHARSET, header_name='Subject', maxlinelen=76)
    del msg['Subject']
    msg.set_raw('Subject', encoded.encode(linesep=_VOLUME_POLICY.linesep))
    msg.replace_header('Message-ID',part['mid'])
    msg[ID_HEADER]=part['id']
    msg[VERSION_HEADER]=STATE_VERSION
    if f'data-imaptldr-reader="{layout.VERSION}"' in part['html']:
        msg[layout.HEADER]=layout.VERSION
    return msg


def _locate(client,plan,part):
    uidv,nxt=selected(client,plan['folder'],readonly=False)
    _same_epoch(uidv,plan['uidv'])
    hint=part.get('uid')
    if hint:
        m=headers(client,[hint],strict=False).get(hint)
        if _same_output(m,part):
            return hint
    lo=part.get('first_uid')
    if not isinstance(lo,int) or lo<1:
        raise Hold('no recorded APPEND seek boundary')
    matches=[u for u,m in headers(client,uid_search(client,lo,nxt-1)).items() if _same_output(m,part)]
    if len(matches)>1:
        raise Hold('multiple copies of a weekly volume found')
    return matches[0] if matches else None


def deliver_plan(client,state,plan,account,*,sleep=time.sleep):
    """Resume by exact identifiers; never send again after an ambiguous APPEND."""
    folder=plan['folder']
    for part in plan['parts']:
        for attempt in range(3):
            if part['phase']!='queued':
                break
            uidv,start=selected(client,folder,readonly=False)
            _same_epoch(uidv,plan['uidv'])
            # Flush send intent before the protocol write. Crash before/after is handled by recovery.
            part.update(phase='sending',first_uid=start)
            state.save(plan)
            try:
                response=client.append(folder,_part_message(plan,part,account).as_bytes(),flags=())
            except Exception as e:
                if type(e) is IMAPClientError and str(e).lower().startswith('append failed: '):
                    # IMAPClient's checked tagged non-OK response. Aborts and protocol errors are not this type.
                    part['phase']='queued'
                    state.save(plan)
                    if attempt<2:
                        sleep(1.5*(attempt+1))
                        continue
                    raise Hold('server rejected weekly volume') from None
                raise Hold('APPEND outcome unknown; await exact receipt recovery') from None
            if isinstance(response,bytes) and (m:=re.search(rb'\[APPENDUID\s+(\d+)\s+(\d+)\]',response,re.I)) and int(m[1])==uidv and int(m[2])>=start:
                part['uid']=int(m[2])
            part['phase']='submitted'
            state.save(plan)
        if part['phase']=='confirmed':
            continue
        uid=None
        for delay in (0,.6,1.5,3.0):
            if delay:
                sleep(delay)
            uid=_locate(client,plan,part)
            if uid is not None:
                break
        if uid is None:
            raise Hold('no exact receipt; no repeated APPEND or source changes')
        if SEEN in flags(client,[uid])[uid]:
            client.remove_flags([uid],[SEEN])
        if SEEN in flags(client,[uid])[uid]:
            raise Hold('weekly volume unread flag not confirmed')
        part.update(phase='confirmed',uid=uid)
        state.save(plan)

    # Recheck all output volumes together before making a single source write.
    uidv,_=selected(client,folder,readonly=False)
    _same_epoch(uidv,plan['uidv'])
    ids=[p['uid'] for p in plan['parts']]
    if len(ids)!=len(set(ids)):
        raise Hold('weekly volume UID collision')
    check=headers(client,ids)
    current_flags=flags(client,ids)
    if any(not _same_output(check.get(p['uid']),p) or SEEN in current_flags[p['uid']] for p in plan['parts']):
        raise Hold('one or more weekly volumes no longer present and unread')

    refs=plan['consume']
    wanted={s['uid']:s for s in refs}
    # SEARCH rather than accepting an empty FETCH for expected source UIDs.
    present=[]
    for group in chunks(sorted(wanted),60):
        if group:
            result=client.search(['UID',','.join(map(str,group))])
            if not isinstance(result,(list,tuple)) or any(u not in group for u in result):
                raise Hold('source UID search did not confirm its bounds')
            present.extend(result)
    source_headers=headers(client,present)
    if any(header(m,'Message-ID') != wanted[u]['mid'] for u,m in source_headers.items()):
        raise Hold('source identity changed before mark-read')
    before=flags(client,present)
    must_mark=[u for u in present if SEEN not in before[u]]
    for group in chunks(must_mark,60):
        client.add_flags(group,[SEEN])
        if any(SEEN not in f for f in flags(client,group).values()):
            raise Hold('source mark-read not confirmed')
    state.put_checks(folder,plan['uidv'],plan['keep'])
    plan['marked'],plan['source_missing']=len(must_mark),len(wanted)-len(present)
    state.save(plan,complete=True)
    return {'volumes':len(plan['parts']),'cards':plan['card_count'],'marked':len(must_mark),'source_missing':plan['source_missing']}


def _make_plan(account,folder,uidv,consume,keep,cards,width,now):
    key=stable_digest_key(account,folder,uidv,consume,cards,width)
    groups=list(chunks(cards,width))
    yr,wk,_=now.isocalendar()
    week=f'{yr}-W{wk:02d}'
    label='INBOX' if folder=='INBOX' else folder.removeprefix(JOURNAL_ROOT)
    parts=[]
    for i,contents in enumerate(groups,1):
        part_id=f'{key}.{i:04d}'
        # Place the volume first so it is visible even in a narrow inbox list.
        subject=f'{OUTPUT_PREFIX} 第 {volume_number(i,len(groups))} 封 · {label} · {week}'
        parts.append({'id':part_id,'mid':f'<reorg-{part_id}@imaptldr.local>', 'phase':'queued',
                      'subject':subject,
                      'html':mail_html(contents,label,i,len(groups),len(consume),week,start_index=(i-1)*width+1)})
    return {'key':key,'folder':folder,'uidv':uidv,'consume':consume,'keep':keep,'card_count':len(cards),'parts':parts}


def process_folder(client,state,folder,account,prefix,model,resolver,settings,*,deliver=False,limit=None,now=None,ensure_client=None):
    pending=state.pending(folder)
    if pending:
        if not deliver:
            return {'pending':len(pending),'sources':0}
        # Do not mix a resumed set with newly arrived messages in the same run.
        stats=Counter()
        for plan in pending:
            stats.update(deliver_plan(client,state,plan,account))
        return dict(stats,resumed=len(pending))
    uidv,candidates=read_sources(client,folder,account,prefix)
    if not candidates or all(s.kind=='weekly' for s in candidates):
        return {'sources':len(candidates),'skip':'no new inputs'}
    if limit is not None:
        candidates=sorted(candidates,key=lambda s:(s.kind=='weekly',-s.uid))[:limit]
    checks=state.read_checks(folder,uidv)
    refs={}; cards=[]; texts=[]; edges=set(); unparsed_old=set(); hints={}
    for source in candidates:
        raw=fetch_raw(client,source.uid)
        msg=parse_message(raw)
        if not raw or header(msg,'Message-ID')!=source.mid:
            raise Hold('raw source identity changed')
        digest=sha256(raw).hexdigest()
        if source.kind!='weekly' and checks.get((source.uid,source.mid))==digest:
            continue
        ref=asdict(Source(source.uid,source.mid,source.kind,digest,source.subject))
        html,text=pick_html_or_text(msg)
        result=parse_source(html,text,source.kind,source.id)
        refs[source.id]=ref
        if result.cards is None:
            texts.append(TextSource(source.id,result.plain))
            hints[source.id]=result.source_hints
            if source.kind=='legacy':
                unparsed_old.add(source.id)
        else:
            cards.extend(result.cards)
    if not refs or all(r['kind']=='weekly' for r in refs.values()):
        return {'sources':len(candidates),'skip':'only weekly or already checked unchanged'}
    requests=plan_text_requests(texts,settings['chunk_chars'])
    if requests:
        extracted=model.extract(requests)
        for card in extracted:
            card.carry=bool(card.source_ids & unparsed_old)
            urls={hints.get(i,{}).get(card.key) for i in card.source_ids} - {None}
            if len(urls)==1:
                card.source_url=next(iter(urls))
        cards.extend(extracted)
    for card in cards:
        for i in sorted(card.source_ids):
            src=refs[i]
            if src['kind']=='weekly' and card.provenance:
                continue
            if src['subject'] and src['subject'] not in card.provenance:
                card.provenance.append(src['subject'])
        edges.update(card.source_ids)
    new_edges={i for i in edges if refs[i]['kind']!='weekly'}
    if not new_edges:
        keep=[r for r in refs.values() if r['kind']!='weekly']
        if deliver:
            state.put_checks(folder,uidv,keep)
        return {'sources':len(refs),'cards':0,'kept':len(keep),'skip':'no new matching papers'}
    # If new relevant cards wholly duplicate the previously rolled-up cards, no new volume is necessary.
    weekly_titles={card.key for card in cards if any(refs[i]['kind']=='weekly' for i in card.source_ids)}
    relevant=[card for card in cards if card.source_ids & new_edges]
    if weekly_titles and all(card.key in weekly_titles for card in relevant) and not any(refs[i]['kind']=='legacy' for i in new_edges):
        keep=[r for r in refs.values() if r['kind']!='weekly']
        if deliver:
            state.put_checks(folder,uidv,keep)
        return {'sources':len(refs),'cards':0,'kept':len(keep),'skip':'already covered by unread weekly volumes'}
    final=merge_cards(cards)
    # Give each set of cards its own lookup budget, including the tail of historical backlogs.
    for link_group in chunks(final,16):
        attach_links(link_group,resolver,settings['link_seconds'])
    # Different title spellings can resolve to the same verified DOI.
    final=merge_cards(final)
    # Only source mails that actually contributed can be marked; zero-hit ones stay unread.
    consume=[refs[i] for i in refs if i in edges]
    keep=[refs[i] for i in refs if i not in edges and refs[i]['kind']!='weekly']
    plan=_make_plan(account,folder,uidv,consume,keep,final,settings['cards_per_volume'],now or datetime.now(ZoneInfo('Asia/Shanghai')))
    base={'sources':len(refs),'cards':len(final),'volumes':len(plan['parts']),'kept':len(keep),'model_requests':len(requests),
          'source_kinds':dict(Counter(r['kind'] for r in refs.values())),
          'links':dict(Counter(a.link.kind if a.link else 'none' for a in final))}
    if not deliver:
        return base
    state.save(plan)
    if ensure_client:
        client=ensure_client()  # The IMAP session may have gone idle during model/link lookups.
    return base | deliver_plan(client,state,plan,account)


@contextmanager
def _job_lock(path):
    import fcntl
    with path.open('a+b') as f:
        fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def _options(raw):
    def integer(k,default,lo,hi):
        return max(lo,min(hi,int(raw.get(k,default))))
    return {'cards_per_volume':integer('cards_per_volume',25,5,40),'chunk_chars':integer('chunk_chars',18000,3000,40000),
            'link_seconds':integer('link_seconds',65,0,90),'concurrency':integer('concurrency',6,1,16),
            'timeout':integer('timeout_seconds',90,15,180)}


def _task(cfg,name):
    from .jobs import _get_llm_task_config,_build_openai_for_task
    d=_get_llm_task_config(cfg,name,default_provider='openai',default_model='gpt-6-luna',global_timeout_key=None,
                          default_timeout=90.,default_enable_thinking=False,default_thinking_budget=0,
                          default_expect_json=True,default_prompt_file=None)
    return _build_openai_for_task(d),d


def _profile(path):
    text=read_research_prompt(path)
    start=text.find('我的核心研究方向')
    if start>=0:
        text=text[start:]
    return re.split(r'(?m)^#+\s*输出要求',text,maxsplit=1)[0][:22000]


def main(argv=None):
    p=argparse.ArgumentParser(description='Weekly imapTLDR machine reorganization')
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--inspect',action='store_true',help='read-only source counts; no model requests')
    mode.add_argument('--preview',action='store_true',help='read-only card/link plan, only for selected sample folders')
    mode.add_argument('--deliver',action='store_true',help='scheduled live delivery using explicit configuration')
    p.add_argument('--folder',action='append',help='INBOX or allowlisted journal names; repeatable for previews only')
    p.add_argument('--limit',type=int,help='sample per folder, preview only')
    args=p.parse_args(argv)
    if args.deliver and (args.limit is not None or args.folder):
        p.error('--deliver always uses the full configured scope')
    if args.preview and not args.folder:
        p.error('--preview needs at least one --folder')
    if args.limit is not None and (not args.preview or not 1<=args.limit<=30):
        p.error('--limit is only for previews; range 1..30')
    cfg=load_config(); raw=cfg.get('reorg') or {}; settings=_options(raw)
    if args.deliver and not raw.get('enabled',False):
        raise SystemExit('weekly machine reorganization is disabled')
    selected_folders=raw.get('folders',PAPER_FOLDERS)
    if not isinstance(selected_folders,(list,tuple)) or any(x not in PAPER_FOLDERS for x in selected_folders):
        raise SystemExit('invalid weekly journal folder allowlist')
    choices=['INBOX'] + list(dict.fromkeys(selected_folders))
    names=args.folder or choices
    if any(s not in choices for s in names):
        p.error('folder not in configured allowlist')
    folders=[s if s=='INBOX' else JOURNAL_ROOT+s for s in dict.fromkeys(names)]
    im=cfg['imap']; prefix=cfg.get('prefix') or {}
    data=ROOT/'data'
    model,resolver=None,None
    if not args.inspect:
        cli,task=_task(cfg,'reorg')
        if cli is None:
            raise SystemExit('weekly model client unavailable')
        path=ROOT/(raw.get('prompt_file') or 'Prompt.txt')
        model=WeeklyModel(cli,task['model'],_profile(path),concurrency=settings['concurrency'],timeout=settings['timeout'],effort=task.get('reasoning_effort') or 'high')
        web=None
        if (cfg.get('paper_links') or {}).get('web_search',True):
            try:
                link_cli,link_task=_task(cfg,'paper_links')
                web=ResponsesLookup(link_cli,link_task['model']) if link_cli is not None else None
            except Exception as exc:
                LOG.warning('Weekly link search unavailable; using metadata/search fallback: %s',type(exc).__name__)
        resolver=Resolver(web_search=web,cache=LinkCache(data/'paper_links.sqlite3') if args.deliver else None)
    def run():
        state=State(data/'weekly_reorg.sqlite3',readonly=not args.deliver)
        client=None; result={}; errors=0
        def disconnect():
            nonlocal client
            old,client=client,None
            if old is not None:
                try:
                    old.logout()
                except Exception:
                    pass
        def ensure_client():
            nonlocal client
            if client is not None:
                try:
                    client.noop()
                    return client
                except Exception:
                    disconnect()
            client=connect(im['server'],im['email'],im['password'],im.get('port',993),im.get('ssl',True))
            return client
        try:
            for f in folders:
                try:
                    ensure_client()
                    if args.inspect:
                        uidv,c=read_sources(client,f,im['email'],prefix)
                        result[f]={'sources':len(c),'kinds':dict(Counter(s.kind for s in c)),'pending':len(state.pending(f))}
                    else:
                        result[f]=process_folder(client,state,f,im['email'],prefix,model,resolver,settings,
                                                 deliver=args.deliver,limit=(args.limit or 8) if args.preview else None,
                                                 ensure_client=ensure_client)
                    LOG.info('%s: %s',f,result[f])
                except Exception as exc:
                    errors+=1
                    reason=str(exc) if isinstance(exc,Hold) else type(exc).__name__
                    result[f]={'held':reason}
                    LOG.warning('%s held: %s',f,reason)
                    # A dropped connection must not poison subsequent independent folders.
                    disconnect()
        finally:
            state.close()
            disconnect()
        print(json.dumps({'mode':'delivery' if args.deliver else ('inspect' if args.inspect else 'preview'),
                          'folders':result,'held_folders':errors},ensure_ascii=False),flush=True)
        return 1 if errors or len(result)!=len(folders) else 0
    if args.deliver:
        with _job_lock(data/'weekly_reorg.lock'):
            return run()
    return run()


if __name__=='__main__':
    sys.exit(main())

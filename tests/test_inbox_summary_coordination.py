"""Offline regression tests: no real IMAP, LLM, or production state writes."""
import json
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from mailbot import jobs

SUCCESS = json.dumps({'articles': [], 'no_match_reason': 'No matching paper.'})
FAILURE = '(summary timeout or error) simulated failure'


class Mailbox:
    def __init__(self):
        self.messages = {}
        self.originals = set()
        self.seen = set()
        self.folders = {}
        self.outputs = []
        self.archived = []
        self.selected = 'INBOX'
        self.searches = []

    def original(self, subject='学者相关研究汇总 audit', folder='INBOX', message_id=None):
        uid = max(self.messages, default=0) + 1
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['Message-ID'] = message_id or f'<original-{uid}@example.invalid>'
        msg.set_content('A paper alert with source text.')
        self.messages[uid] = msg
        self.originals.add(uid)
        self.folders[uid] = folder
        return uid

    def select_folder(self, folder, **kwargs):
        self.selected = folder
        return self.folder_status(folder, [])

    def folder_status(self, folder, fields):
        return {b'UIDNEXT': max(self.messages, default=0) + 1, b'UIDVALIDITY': 1}

    def search(self, criteria):
        self.searches.append(list(criteria))
        uids = [uid for uid in self.messages if self.folders[uid] == self.selected]
        if criteria[0] == 'HEADER' and criteria[1] == 'Message-ID':
            return []  # QQ silently fails even when the target message exists.
        if criteria[0] == 'UID':
            lower, upper = criteria[1].split(':')
            lower = int(lower)
            upper = max(uids, default=0) if upper == '*' else int(upper)
            lower, upper = min(lower, upper), max(lower, upper)
            return [uid for uid in uids if lower <= uid <= upper]
        return uids

    def fetch(self, uids, fields):
        return {uid: {b'BODY[HEADER]': self.messages[uid].as_bytes()} for uid in uids if uid in self.messages}

    def get_flags(self, uids):
        return {uid: (b'\\Seen',) if uid in self.seen else () for uid in uids
                if self.folders.get(uid) == self.selected}

    def add_flags(self, uids, flags, silent=False):
        assert flags == [b'\\Seen']
        for uid in uids:
            assert self.folders.get(uid) == self.selected
            self.seen.add(uid)

    def append(self, client, folder, msg):
        uid = max(self.messages, default=0) + 1
        self.messages[uid] = jobs.parse_message(msg.as_bytes())
        self.folders[uid] = folder
        self.outputs.append(uid)

    def mark_seen(self, client, folder, uid):
        self.seen.add(uid)

    def mark_unseen(self, client, folder, uid):
        self.seen.discard(uid)

    def move(self, client, folder, uid):
        self.folders[uid] = 'Junk'
        self.archived.append(uid)
        return 'Junk'

    def unseen_originals(self, client, folder, **kwargs):
        return [uid for uid in sorted(self.originals) if self.folders[uid] == folder and uid not in self.seen]

    def translate_targets(self, *args):
        for uid in sorted(self.originals):
            if uid not in self.seen and self.folders[uid] != 'Junk':
                yield self.folders[uid], uid, self.messages[uid]

    def logout(self):
        pass


class InboxSummaryCoordinationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'summarized_inbox.json'
        self.pending = self.root / 'summarized_inbox_pending.json'
        self.box = Mailbox()
        self.uid = self.box.original()
        self.cfg = {
            'imap': {'server': 'example.invalid', 'email': 'audit@example.invalid', 'password': 'placeholder'},
            'summarize': {'folders': [], 'inbox_keywords': ['学者相关研究汇总'],
                          'save_summary_json': False, 'main_attempts': 2},
            'translate': {'inplace_replace': True, 'delete_translated_email': True},
        }
        replacements = {
            '_DATA_DIR': self.root, '_SUMMARIZED_INBOX_PATH': self.state,
            '_SUMMARIZED_INBOX_PENDING_PATH': self.pending,
            'connect': lambda *a, **kw: self.box,
            '_get_llm_task_config': self.task_config,
            '_build_openai_for_task': lambda *a: object(),
            'search_unseen_without_prefix': self.box.unseen_originals,
            'fetch_raw': lambda client, uid: self.box.messages[uid].as_bytes(),
            'scan_translate_targets': self.box.translate_targets,
            'append_unseen': self.box.append,
            'mark_seen': self.box.mark_seen, 'mark_unseen': self.box.mark_unseen,
            'move_to_junk': self.box.move,
            '_render_summary_html': lambda pairs, folder: '<html>' + ''.join(s for m, s in pairs) + '</html>',
            'translate_html_inplace': lambda html, translator: '<html>译文</html>',
        }
        for name, replacement in replacements.items():
            self.start_patch(name, new=replacement)
        self.model = self.start_patch('deepseek_summarize', return_value=(SUCCESS, '', {}))
        self.log = self.start_patch('logger')

    def start_patch(self, name, **kwargs):
        patcher = patch.object(jobs, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def task_config(self, cfg, task_name, **kwargs):
        return {'provider': 'audit', 'model': task_name, 'mock': task_name.startswith('translate'),
                'enable_thinking': False, 'thinking_budget': 0, 'timeout_seconds': 1,
                'prompt_file': str(self.root / 'missing-prompt'), 'expect_json': True,
                'use_responses_api': False, 'max_output_tokens': None}

    def key(self, uid=None):
        return str(self.box.messages[uid or self.uid]['Message-ID'])

    def fail_completed_replace(self):
        real_replace = jobs.os.replace
        def replacement(src, dest):
            if Path(dest) == self.state:
                raise OSError('simulated disk failure')
            return real_replace(src, dest)
        return replacement

    def test_all_models_fail_keeps_original_and_blocks_existing_translation_cleanup(self):
        jobs.translate_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 1)
        self.model.return_value = (FAILURE, '', {})
        jobs.summarize_job(self.cfg)
        jobs.translate_job(self.cfg)
        self.assertEqual(self.model.call_count, 3)  # two primary attempts plus fallback
        self.assertEqual(len(self.box.outputs), 1)
        self.assertNotIn(self.key(), jobs._load_summarized_inbox())
        self.assertNotIn(self.uid, self.box.seen)
        self.assertEqual(self.box.archived, [])

    def test_one_failed_chunk_invalidates_whole_original(self):
        self.model.side_effect = [(SUCCESS, '', {}), (FAILURE, '', {}), (FAILURE, '', {}), (FAILURE, '', {})]
        with patch.object(jobs, 'split_by_chars', return_value=['first chunk', 'second chunk']):
            jobs.summarize_job(self.cfg)
        self.assertEqual(self.model.call_count, 4)
        self.assertEqual(self.box.outputs, [])
        self.assertNotIn(self.key(), jobs._load_summarized_inbox())

    def test_empty_model_result_does_not_count_as_success(self):
        self.model.return_value = ('', '', {})
        jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.outputs, [])
        self.assertNotIn(self.uid, self.box.seen)

    def test_failed_original_is_excluded_from_successful_batch(self):
        second = self.box.original()
        self.model.side_effect = [(FAILURE, '', {})] * 3 + [(SUCCESS, '', {})]
        jobs.summarize_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 1)
        records = jobs._load_summarized_inbox()
        self.assertNotIn(self.key(), records)
        self.assertIn(self.key(second), records)
        self.assertNotIn(self.uid, self.box.seen)
        self.assertIn(second, self.box.seen)

    def test_summary_marks_only_delivered_sources_and_leaves_digest_unread(self):
        skipped = self.box.original(subject='Unrelated alert')
        empty = self.box.original()
        self.box.messages[empty].set_content(' ')

        def append_while_sources_unread(*args):
            self.assertEqual(self.box.seen, set())
            self.box.append(*args)

        with patch.object(jobs, 'append_unseen', side_effect=append_while_sources_unread):
            jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.seen, {self.uid})
        self.assertEqual(len(self.box.outputs), 1)
        self.assertNotIn(self.box.outputs[0], self.box.seen)
        self.assertNotIn(self.key(skipped), jobs._load_summarized_inbox())
        self.assertNotIn(self.key(empty), jobs._load_summarized_inbox())
        self.assertEqual(self.box.archived, [])

    def test_failed_store_is_recovered_without_repeating_model_or_append(self):
        with patch.object(self.box, 'add_flags', return_value=None):
            with self.assertRaisesRegex(OSError, '标已读未确认'):
                jobs.summarize_job(self.cfg)
        self.assertNotIn(self.uid, self.box.seen)
        self.assertTrue(jobs._load_pending_inbox_summary())
        self.assertIn(self.key(), jobs._load_summarized_inbox())
        self.model.reset_mock()
        jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(self.box.seen, {self.uid})
        self.assertEqual(len(self.box.outputs), 1)
        self.assertFalse(jobs._load_pending_inbox_summary())

    def test_summary_first_keeps_translation_queued_until_delivery(self):
        self.cfg['translate']['delete_translated_email'] = False
        already_read = self.box.original()
        self.box.seen.add(already_read)
        jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.seen, {self.uid, already_read})
        self.assertEqual(jobs._load_summarized_inbox()[self.key()]['uids'], [self.uid])
        with patch.object(jobs, 'append_unseen', side_effect=OSError('translation append failed')):
            with self.assertRaises(OSError):
                jobs.translate_job(self.cfg)
        self.assertEqual(jobs._load_summarized_inbox()[self.key()]['uids'], [self.uid])
        jobs.translate_job(self.cfg)
        jobs.translate_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 2)
        self.assertIsInstance(jobs._load_summarized_inbox()[self.key()], str)
        self.assertEqual(self.box.folders[self.uid], 'INBOX')

    def test_explicit_inbox_folder_summary_keeps_translation_handoff(self):
        self.cfg['summarize'] = {'folders': ['INBOX'], 'save_summary_json': False}
        jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.seen, {self.uid})
        jobs.translate_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 2)
        self.assertEqual(self.box.archived, [self.uid])

    def test_fallback_success_can_finish_summary(self):
        self.model.side_effect = [(FAILURE, '', {}), (FAILURE, '', {}), (SUCCESS, '', {})]
        jobs.summarize_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 1)
        self.assertIn(self.key(), jobs._load_summarized_inbox())

    def test_pending_write_failure_prevents_digest_append(self):
        with patch.object(jobs.os, 'replace', side_effect=OSError('simulated disk failure')):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.outputs, [])
        self.assertNotIn(self.uid, self.box.seen)

    def test_record_failure_recovery_avoids_model_call_and_duplicate_digest(self):
        with patch.object(jobs.os, 'replace', side_effect=self.fail_completed_replace()):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
            self.assertEqual(len(self.box.outputs), 1)
            self.assertTrue(jobs._load_pending_inbox_summary())
            self.assertFalse(any('已登记 INBOX' in str(call) for call in self.log.info.call_args_list))
            self.model.reset_mock()
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
            self.model.assert_not_called()
            self.assertEqual(len(self.box.outputs), 1)
        jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)
        self.assertIn(self.key(), jobs._load_summarized_inbox())
        self.assertEqual(jobs._load_pending_inbox_summary(), {})

    def test_translation_recovers_existing_digest_when_state_disk_still_fails(self):
        jobs.translate_job(self.cfg)
        with patch.object(jobs.os, 'replace', side_effect=self.fail_completed_replace()):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
            self.model.reset_mock()
            jobs.translate_job(self.cfg)
            self.model.assert_not_called()
            self.assertEqual(len(self.box.outputs), 2)
            self.assertEqual(self.box.archived, [self.uid])
            self.assertTrue(jobs._load_pending_inbox_summary())

    def test_restart_after_append_recovers_from_persistent_pending_log(self):
        with patch.object(jobs, '_save_summarized_inbox', side_effect=RuntimeError('simulated process crash')):
            with self.assertRaises(RuntimeError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(jobs._load_summarized_inbox(), {})
        self.model.reset_mock()
        jobs.summarize_job(self.cfg)  # all completion data reloaded from disk/mailbox
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)
        self.assertIn(self.key(), jobs._load_summarized_inbox())

    def test_append_acknowledgement_loss_recovers_without_second_append(self):
        def append_then_disconnect(*args):
            self.box.append(*args)
            raise OSError('simulated lost APPEND acknowledgement')
        with patch.object(jobs, 'append_unseen', side_effect=append_then_disconnect):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.model.reset_mock()
        jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)

    def test_append_failure_before_delivery_retries_normally(self):
        with patch.object(jobs, 'append_unseen', side_effect=OSError('simulated pre-append failure')):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(self.box.outputs, [])
        self.assertNotIn(self.uid, self.box.seen)
        jobs.summarize_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 1)
        self.assertIn(self.key(), jobs._load_summarized_inbox())
        self.assertIn(self.uid, self.box.seen)

    def test_new_translation_then_summary_then_idempotent_archive(self):
        orig = self.box.messages[self.uid]
        orig.replace_header('Message-ID', '<' + 'x' * 50 + '@example.invalid>')
        jobs.translate_job(self.cfg)
        self.assertNotIn(self.uid, self.box.seen)
        self.assertEqual(self.box.archived, [])

        # Use a production-length ID so EmailMessage folds the custom header.
        reply = self.box.messages[self.box.outputs[0]]
        self.assertNotEqual(str(reply['X-Linked-Message-Id']), self.key())
        self.assertEqual(str(reply['X-Linked-Message-Id']).strip(), self.key())

        with patch.object(jobs, 'translate_html_inplace', wraps=jobs.translate_html_inplace) as render:
            jobs.translate_job(self.cfg)  # summary still pending
            self.assertEqual(len(self.box.outputs), 1)
            self.assertNotIn(self.uid, self.box.seen)
            self.assertEqual(self.box.archived, [])
            jobs.summarize_job(self.cfg)
            self.assertIn(self.uid, self.box.seen)
            jobs.translate_job(self.cfg)  # archive now that summary is complete
            render.assert_not_called()
        self.assertEqual(len(self.box.outputs), 2)  # one translation, one summary
        self.assertEqual(self.box.archived, [self.uid])

    def test_linked_reply_requires_a_matching_nonblank_id_and_prefix(self):
        orig_id = self.key()
        other_id = '<different@example.invalid>'
        prefix = self.cfg.get('prefix', {}).get('translate', '[\u673a\u5668\u7ffb\u8bd1]')
        for subject, linked, target, expected in (
            (prefix + ' audit', orig_id, ' ' + orig_id + '\t', True),
            (prefix + ' audit', other_id, orig_id, False),
            ('Unrelated reply', orig_id, orig_id, False),
            (prefix + ' audit', None, orig_id, False),
            (prefix + ' audit', None, '', False),
        ):
            with self.subTest(subject=subject, linked=linked, target=target):
                box = Mailbox()
                reply = jobs.build_email(subject, 'audit@example.invalid', 'audit@example.invalid',
                                         '<html>audit</html>', None, in_reply_to=linked)
                box.append(box, 'INBOX', reply)
                self.assertEqual(jobs.has_linked_reply(box, 'INBOX', target, prefix), expected)

    def test_summary_article_link_is_set_before_delivery_when_enabled(self):
        from mailbot.paper_links import Link
        title = 'Topology optimization for robust lattice structures'
        article = {'title_en': title, 'title_zh': 'Lattice', 'authors': 'H Fang',
                   'journal': 'Test journal', 'score': 0.9, 'bullets': ['Point.']}
        result = json.dumps({'articles': [article]})
        self.model.return_value = (result, '', {})
        self.cfg['paper_links'] = {'enabled': True, 'web_search': False}
        publisher = Link('https://link.aps.org/doi/10.1103/physrevlett.103.205503', 'publisher', 'crossref_title')
        with patch.object(jobs, 'Resolver') as factory:
            factory.return_value.resolve.return_value = [publisher]
            jobs.summarize_job(self.cfg)
            cards = factory.return_value.resolve.call_args.args[0]
            self.assertEqual([card['title_en'] for card in cards], [title])
        self.assertEqual(len(self.box.outputs), 1)
        html, _ = jobs.pick_html_or_text(self.box.messages[self.box.outputs[0]])
        self.assertIn(publisher.url, html)
        self.assertIn(self.uid, self.box.seen)

    def test_translation_only_mail_retains_existing_cleanup(self):
        self.box.messages[self.uid].replace_header('Subject', 'Only translate this alert')
        jobs.translate_job(self.cfg)
        self.assertEqual(self.box.archived, [self.uid])
        self.assertFalse(self.pending.exists())

    def test_non_inbox_mail_retains_existing_cleanup(self):
        self.box.folders[self.uid] = '其他文件夹/test'
        jobs.translate_job(self.cfg)
        self.assertEqual(self.box.archived, [self.uid])

    def test_recovery_query_error_defers_without_regenerating_digest(self):
        with patch.object(jobs, '_save_summarized_inbox', return_value=False):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.model.reset_mock()
        with patch.object(self.box, 'search', side_effect=OSError('simulated IMAP read failure')):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)
        self.assertNotIn(self.uid, self.box.seen)

    def test_summary_headers_survive_mime_folding_and_unicode_keys(self):
        out = jobs.build_email('[机器总结] audit', 'audit@example.invalid', 'audit@example.invalid', '<html>audit</html>', None)
        keys = [f'<original-{i}-' + 'x' * 80 + '@example.invalid>' for i in range(10)]
        keys.append('audit@example.invalid|其他文件夹|1|42')
        jobs._prepare_inbox_summary(self.box, 'INBOX', out, keys)
        parsed = jobs.parse_message(out.as_bytes())
        self.assertEqual(json.loads(str(parsed[jobs._SUMMARY_KEYS_HEADER])), keys)

    def interrupted_digest(self):
        with patch.object(jobs, '_save_summarized_inbox', return_value=False):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.model.reset_mock()
        return jobs._load_pending_inbox_summary()

    def test_qq_message_id_search_always_empty_does_not_break_recovery(self):
        pending = self.interrupted_digest()
        self.box.select_folder('INBOX')
        self.assertEqual(self.box.search(['HEADER', 'Message-ID', pending['message_id']]), [])
        self.box.searches.clear()
        jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)
        self.assertTrue(self.box.searches)
        self.assertTrue(all(query[0] == 'UID' for query in self.box.searches))
        self.assertIn(self.key(), jobs._load_summarized_inbox())

    def test_uidvalidity_changed_uses_full_current_uid_range(self):
        pending = self.interrupted_digest()
        pending['first_uid'] = 1000
        jobs._write_inbox_state(self.pending, pending)
        with patch.object(self.box, 'folder_status', return_value={b'UIDNEXT': 3, b'UIDVALIDITY': 2}):
            jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertIn(['UID', '1:2'], self.box.searches)
        self.assertIn(self.key(), jobs._load_summarized_inbox())
        self.assertNotIn(self.uid, self.box.seen)

    def test_unknown_uidvalidity_does_not_apply_old_lower_bound(self):
        pending = self.interrupted_digest()
        pending['first_uid'] = 1000
        jobs._write_inbox_state(self.pending, pending)
        with patch.object(self.box, 'folder_status', return_value={b'UIDNEXT': 3}):
            with self.assertRaisesRegex(OSError, 'UIDVALIDITY'):
                jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertIn(['UID', '1:2'], self.box.searches)
        self.assertIn(self.key(), jobs._load_summarized_inbox())
        self.assertNotIn(self.uid, self.box.seen)

    def test_missing_uidnext_is_obtained_from_folder_status(self):
        self.interrupted_digest()
        with patch.object(self.box, 'select_folder', return_value={b'UIDVALIDITY': 1}):
            jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertIn(self.key(), jobs._load_summarized_inbox())

    def test_unknown_uidnext_preserves_pending_log(self):
        pending = self.interrupted_digest()
        with patch.object(self.box, 'folder_status', return_value={b'UIDVALIDITY': 1}):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(jobs._load_pending_inbox_summary(), pending)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)

    def test_empty_uid_range_never_uses_reversed_star_range(self):
        out = jobs.build_email('[机器总结] audit', 'audit@example.invalid', 'audit@example.invalid', '<html>audit</html>', None)
        jobs._prepare_inbox_summary(self.box, 'INBOX', out, [self.key()])
        with patch.object(self.box, 'search', side_effect=AssertionError('No SEARCH for empty range')):
            jobs.summarize_job(self.cfg)
        self.assertEqual(len(self.box.outputs), 1)
        self.assertIn(self.key(), jobs._load_summarized_inbox())

    def test_missing_fetched_uid_preserves_pending_log(self):
        pending = self.interrupted_digest()
        with patch.object(self.box, 'fetch', return_value={}):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(jobs._load_pending_inbox_summary(), pending)
        self.model.assert_not_called()
        self.assertEqual(len(self.box.outputs), 1)

    def test_missing_empty_and_truncated_header_preserve_pending_log(self):
        pending = self.interrupted_digest()
        uid = self.box.outputs[0]
        for data in ({}, {b'BODY[HEADER]': b''}, {b'BODY[HEADER]': b'Subject: truncated\r\n'}):
            with self.subTest(data=data):
                with patch.object(self.box, 'fetch', return_value={uid: data}):
                    with self.assertRaises(OSError):
                        jobs.summarize_job(self.cfg)
                self.assertEqual(jobs._load_pending_inbox_summary(), pending)
                self.model.assert_not_called()
                self.assertEqual(len(self.box.outputs), 1)

    def test_fetch_error_preserves_pending_log(self):
        pending = self.interrupted_digest()
        with patch.object(self.box, 'fetch', side_effect=OSError('simulated System busy')):
            with self.assertRaises(OSError):
                jobs.summarize_job(self.cfg)
        self.assertEqual(jobs._load_pending_inbox_summary(), pending)
        self.model.assert_not_called()

    def test_invalid_existing_digest_metadata_preserves_pending_log(self):
        pending = self.interrupted_digest()
        digest = self.box.messages[self.box.outputs[0]]
        variants = [(jobs._SUMMARY_STATE_HEADER, 'invalid'),
                    (jobs._SUMMARY_KEYS_HEADER, 'not-json'),
                    (jobs._SUMMARY_KEYS_HEADER, json.dumps(['wrong-original']))]
        for name, value in variants:
            original = str(digest[name])
            with self.subTest(header=name, value=value):
                digest.replace_header(name, value)
                try:
                    with self.assertRaises(RuntimeError):
                        jobs.summarize_job(self.cfg)
                    self.assertEqual(jobs._load_pending_inbox_summary(), pending)
                    self.model.assert_not_called()
                finally:
                    digest.replace_header(name, original)

    def test_uid_recovery_paginates_beyond_first_hundred_candidates(self):
        out = jobs.build_email('[机器总结] audit', 'audit@example.invalid', 'audit@example.invalid', '<html>audit</html>', None)
        jobs._prepare_inbox_summary(self.box, 'INBOX', out, [self.key()])
        for index in range(125):
            self.box.original(subject=f'Unrelated arrival {index}')
        self.box.append(self.box, 'INBOX', out)
        with patch.object(self.box, 'fetch', wraps=self.box.fetch) as fetch:
            records = jobs._recover_inbox_summary(self.box, {})
        self.assertIn(self.key(), records)
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(all(len(call.args[0]) <= 100 for call in fetch.call_args_list))
        self.assertEqual(jobs._load_pending_inbox_summary(), {})

    def test_corrupted_pending_log_stops_new_summary(self):
        self.pending.write_text('{corrupt', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            jobs.summarize_job(self.cfg)
        self.model.assert_not_called()
        self.assertEqual(self.box.outputs, [])


if __name__ == '__main__':
    unittest.main()

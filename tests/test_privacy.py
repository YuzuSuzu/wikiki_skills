# tests/test_privacy.py
"""guard / privacy: 当たったファイルを戻すこと、当たった語を出力に出さないこと、一覧が無いときに全部戻すこと。"""
from __future__ import annotations

import unittest

from helpers import DENY_WORDS, FAKE_EMAIL, FAKE_KEY, FAKE_PHONE, Sandbox, read, write

from wikiskill.privacy import MASK, Privacy


class MaskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.privacy = Privacy(DENY_WORDS)

    def test_each_kind_is_masked(self) -> None:
        for value in (FAKE_EMAIL, FAKE_PHONE, FAKE_KEY, DENY_WORDS[0], DENY_WORDS[1].lower()):
            masked = self.privacy.mask('前 %s 後' % value)
            self.assertEqual(masked, '前 %s 後' % MASK, value)

    def test_assignment_with_secret_like_value_is_masked(self) -> None:
        value = 'Zx9' * 10
        masked = self.privacy.mask('api_key = "%s"' % value)
        self.assertNotIn(value, masked)
        self.assertIn(MASK, masked)

    def test_ordinary_text_is_left_alone(self) -> None:
        text = '2026-12-02 に P-0001-skip-check を更新。run 20261202-133000、session 11111111、token = some_function_name()'
        self.assertEqual(self.privacy.mask(text), text)
        self.assertEqual(self.privacy.find(text), [])

    def test_version_specs_and_plugin_targets_are_not_emails(self) -> None:
        text = 'package' + '@' + '18.3.1 を入れた。対象は plugin:plug/1.0.0:gamma-skill と claude-user:alpha-skill'
        self.assertEqual(self.privacy.mask(text), text)
        self.assertEqual(self.privacy.find(text), [])

    def test_find_reports_line_and_kind_only(self) -> None:
        hits = self.privacy.find('ふつうの行\n%s と %s\n' % (FAKE_EMAIL, DENY_WORDS[0]))
        self.assertEqual(sorted(hits), [(2, 'denylist'), (2, 'email')])


class GuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)
        self.repo = self.box.repo

    def test_hit_files_are_reverted_and_clean_changes_stay(self) -> None:
        index = self.repo / 'wiki' / 'index.md'
        original = read(index)
        write(index, original + '%s の話\n' % DENY_WORDS[0])                           # 追跡済み → 復元
        write(self.repo / 'wiki' / 'patterns' / 'P-0001-new.md', '連絡先 %s\n' % FAKE_EMAIL)  # 新規 → 削除
        write(self.repo / 'reports' / '2026-12-02-weekly.md', 'キー %s\n' % FAKE_KEY)        # 新規 → 削除
        write(self.repo / 'wiki' / 'log.md', read(self.repo / 'wiki' / 'log.md') + '問題のない追記\n')
        data = self.box.ok('guard')
        self.assertEqual(read(index), original)
        self.assertFalse((self.repo / 'wiki' / 'patterns' / 'P-0001-new.md').exists())
        self.assertFalse((self.repo / 'reports' / '2026-12-02-weekly.md').exists())
        self.assertIn('問題のない追記', read(self.repo / 'wiki' / 'log.md'))
        actions = {r['file']: (r['action'], r['kinds'], r['lines']) for r in data['reverted']}
        self.assertEqual(actions, {
            'wiki/index.md': ('restored', ['denylist'], [2]),
            'wiki/patterns/P-0001-new.md': ('deleted', ['email'], [1]),
            'reports/2026-12-02-weekly.md': ('deleted', ['key'], [1]),
        })
        self.assertEqual(self.box.dirty(), ' M wiki/log.md')

    def test_hit_words_never_appear_in_output(self) -> None:
        write(self.repo / 'inbox' / 'questions.md', '%s %s %s %s\n' % (DENY_WORDS[0], FAKE_EMAIL, FAKE_PHONE, FAKE_KEY))
        self.box.ok('guard')
        for value in (DENY_WORDS[0], FAKE_EMAIL, FAKE_PHONE, FAKE_KEY):
            self.assertNotIn(value, self.box.last_output)

    def test_staged_new_file_is_removed_too(self) -> None:
        path = write(self.repo / 'proposals' / '2026-12-02-x.md', '電話 %s\n' % FAKE_PHONE)
        self.box.git('add', '--', 'proposals/2026-12-02-x.md')
        data = self.box.ok('guard')
        self.assertFalse(path.exists())
        self.assertEqual(data['reverted'][0]['kinds'], ['phone'])
        self.assertEqual(self.box.dirty(), '')

    def test_unreadable_denylist_reverts_everything_and_fails(self) -> None:
        self.box.denylist.unlink()
        index = self.repo / 'wiki' / 'index.md'
        original = read(index)
        write(index, original + '問題のない追記\n')
        write(self.repo / 'proposals' / '2026-12-02-new.md', '問題のない新規\n')
        write(self.repo / 'README.md', '# sandbox\n対象外のフォルダの変更\n')
        code, data = self.box.run('guard')
        self.assertEqual(code, 1)
        self.assertFalse(data['denylist_loaded'])
        self.assertEqual(read(index), original)
        self.assertFalse((self.repo / 'proposals' / '2026-12-02-new.md').exists())
        self.assertEqual(sorted(r['file'] for r in data['reverted']), ['proposals/2026-12-02-new.md', 'wiki/index.md'])
        self.assertEqual(self.box.dirty(), ' M README.md')

    def test_nothing_to_do(self) -> None:
        data = self.box.ok('guard')
        self.assertEqual((data['checked'], data['reverted']), (0, []))


class PrivacyCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)

    def test_clean_repo_passes(self) -> None:
        data = self.box.ok('privacy')
        self.assertTrue(data['ok'])
        self.assertGreater(data['files'], 5)

    def test_hit_in_tracked_and_new_files_fails_without_reverting(self) -> None:
        tracked = self.box.repo / 'wiki' / 'log.md'
        write(tracked, read(tracked) + '\n\n%s\n' % DENY_WORDS[1])
        new = write(self.box.repo / 'reports' / 'new.md', 'a\n%s\n' % FAKE_EMAIL)
        code, data = self.box.run('privacy')
        self.assertEqual(code, 1)
        self.assertEqual({h['file']: (h['lines'], h['kinds']) for h in data['hits']},
                         {'wiki/log.md': ([4], ['denylist']), 'reports/new.md': ([2], ['email'])})
        self.assertIn(DENY_WORDS[1], read(tracked))  # 戻さない
        self.assertTrue(new.exists())
        for value in (DENY_WORDS[1], FAKE_EMAIL):
            self.assertNotIn(value, self.box.last_output)

    def test_ignored_files_are_not_checked(self) -> None:
        write(self.box.repo / 'raw' / 'traces' / 'x.md', FAKE_EMAIL)
        self.box.ok('privacy')

    def test_unreadable_denylist_fails(self) -> None:
        self.box.denylist.unlink()
        code, data = self.box.run('privacy')
        self.assertEqual(code, 1)
        self.assertFalse(data['denylist_loaded'])


if __name__ == '__main__':
    unittest.main()

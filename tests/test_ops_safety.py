# tests/test_ops_safety.py
"""スキルを書き換える道具の安全: 途中で失敗したときの巻き戻し、台帳に書く前の私的情報の検査、
ファイル名のすり抜け、rollback の順番、形の崩れた提案。"""
from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from helpers import ALPHA_SKILL, DENY_WORDS, FAKE_EMAIL, GOOD_EDIT, read, write
from test_ops import PID, OpsBase, edit

from wikiskill import cli


def lock(path: Path) -> None:
    """書けないファイルにする（ほかのプロセスが掴んでいる場合の代わり）。"""
    os.chmod(path, stat.S_IREAD)


def unlock(path: Path) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


class ApplyFailureTest(OpsBase):
    def assert_untouched(self, pid: str = PID) -> None:
        """実行前のまま: スキル・PURPOSE.md・スナップショット・台帳・提案の状態・一時ファイル。"""
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertFalse((self.skill / 'PURPOSE.md').exists())
        self.assertFalse((self.repo / 'snapshots' / pid).exists())
        self.assertEqual(self.impact(), '# スキル変更の台帳\n')
        self.assertEqual(self.status_of(pid), 'status: pending')
        self.assertEqual([p.name for p in self.skill.iterdir() if p.name.endswith('.wikiskill-tmp')], [])
        self.assertEqual(self.box.dirty(), '')

    def test_unwritable_skill_file_leaves_nothing_half_done(self) -> None:
        pid = self.propose(GOOD_EDIT)
        lock(self.skill / 'SKILL.md')
        self.addCleanup(unlock, self.skill / 'SKILL.md')
        code, data = self.box.run('apply', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertEqual((data['ok'], data['rolled_back']), (False, True))
        self.assertIn('元に戻しました', data['message'])
        self.assert_untouched()
        # 原因を取り除けば、同じ提案をそのまま適用できる
        unlock(self.skill / 'SKILL.md')
        self.box.ok('apply', pid)
        self.assertIn('1b. テストを実行する', read(self.skill / 'SKILL.md'))

    def test_unwritable_ledger_rolls_the_skill_back(self) -> None:
        pid = self.propose(GOOD_EDIT)
        ledger = self.repo / 'wiki' / 'skill-impact.md'
        lock(ledger)
        self.addCleanup(unlock, ledger)
        code, data = self.box.run('apply', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertTrue(data['rolled_back'])
        self.assert_untouched()

    def test_unwritable_proposal_file_rolls_everything_back(self) -> None:
        pid = self.propose(GOOD_EDIT)
        proposal = self.repo / 'proposals' / (pid + '.md')
        lock(proposal)
        self.addCleanup(unlock, proposal)
        code, data = self.box.run('apply', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertTrue(data['rolled_back'])
        self.assert_untouched()

    def test_failed_create_removes_the_new_folder(self) -> None:
        new_dir = self.box.claude_real / 'omega-skill'
        change = {'files': {'SKILL.md': '---\nname: omega-skill\ndescription: 新しいスキル\n---\n# Omega\n',
                            'refs/notes.md': 'メモ\n'}}
        pid = self.propose(change, proposal_id='2026-12-02-claude-user-omega-skill', action='create',
                           target='claude-user:omega-skill', target_path=new_dir)
        ledger = self.repo / 'wiki' / 'skill-impact.md'
        lock(ledger)
        self.addCleanup(unlock, ledger)
        code, _ = self.box.run('apply', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertFalse(new_dir.exists())
        self.assertFalse((self.repo / 'snapshots' / pid).exists())
        unlock(ledger)
        self.box.ok('apply', pid)
        self.assertEqual(read(new_dir / 'refs' / 'notes.md'), 'メモ\n')

    def test_unwritable_skill_file_during_rollback_keeps_the_applied_state(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        applied = read(self.skill / 'SKILL.md')
        ledger_before = self.impact()
        lock(self.skill / 'SKILL.md')
        self.addCleanup(unlock, self.skill / 'SKILL.md')
        code, data = self.box.run('rollback', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertTrue(data['rolled_back'])
        # 取り消しの前（= 適用済み）のまま
        self.assertEqual(read(self.skill / 'SKILL.md'), applied)
        self.assertTrue((self.skill / 'PURPOSE.md').is_file())
        self.assertEqual(self.impact(), ledger_before)
        self.assertEqual(self.status_of(), 'status: applied')
        unlock(self.skill / 'SKILL.md')
        self.box.ok('rollback', pid)
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)

    def test_unexpected_error_is_reported_as_json(self) -> None:
        with mock.patch.dict(cli.COMMANDS, {'status': mock.Mock(side_effect=RuntimeError('壊れた'))}):
            code, data = self.box.run('status')
        self.assertEqual(code, 1)
        self.assertEqual(data['ok'], False)
        self.assertIn('RuntimeError', data['error'])


class FileNameTest(OpsBase):
    def test_create_file_names_that_are_not_files_stop_at_validation(self) -> None:
        for name in ('.', './SKILL.md', 'refs/', 'a//b.md', '', ' notes.md', 'notes.md ', 'notes.md.', 'refs/../x.md'):
            change = {'files': {'SKILL.md': '---\nname: omega-skill\ndescription: d\n---\n', name: 'x'}}
            pid = self.propose(change, proposal_id='2026-12-02-claude-user-omega-skill', action='create',
                               target='claude-user:omega-skill', target_path=self.box.claude_real / 'omega-skill')
            code, data = self.box.run('validate-proposal', pid)
            self.assertEqual(code, 1, (name, self.box.last_output))
            self.assertIn('files の', data['errors'][0])

    def test_lowercase_skill_md_cannot_bypass_the_frontmatter_check(self) -> None:
        # Windows はファイル名の大文字小文字を区別しない。別の綴りで書いても、同じファイルに当たる
        code, data = self.box.run('validate-proposal', self.propose(edit('replace', 'name: alpha-skill\n', '', file='skill.md')))
        self.assertEqual(code, 1, self.box.last_output)
        self.assertIn('ファイルがありません', data['errors'][0])

    def test_purpose_md_cannot_be_edited_under_another_spelling(self) -> None:
        write(self.skill / 'PURPOSE.md', '# PURPOSE\n\n## Origin\n\n## Patterns Addressed\n\n## Evolution History\n')
        for name in ('purpose.md', 'Purpose.MD', 'PURPOSE.md.', 'PURPOSE.md '):
            code, _ = self.box.run('validate-proposal', self.propose(edit('append', None, 'x', file=name)))
            self.assertEqual(code, 1, (name, self.box.last_output))
        # 置き場のファイルそのものが小文字の名前でも、道具が書く PURPOSE.md と同じファイルなので編集できない
        (self.skill / 'PURPOSE.md').rename(self.skill / 'purpose.md')
        code, data = self.box.run('validate-proposal', self.propose(edit('append', None, 'x', file='purpose.md')))
        self.assertEqual(code, 1, self.box.last_output)
        self.assertIn('PURPOSE.md は道具が書く', data['errors'][0])
        change = {'files': {'SKILL.md': '---\nname: omega-skill\ndescription: d\n---\n', 'purpose.md': 'x'}}
        pid = self.propose(change, proposal_id='2026-12-02-claude-user-omega-skill', action='create',
                           target='claude-user:omega-skill', target_path=self.box.claude_real / 'omega-skill')
        self.assertEqual(self.box.run('validate-proposal', pid)[0], 1)


BLOCK_SKILL = '''---
name: alpha-skill
description: >-
  いつ使うかの説明（本文は次の行に書く形）
---
# Alpha

1. テストを実行する
'''


class FrontmatterTest(OpsBase):
    def test_emptying_a_block_scalar_description_stops(self) -> None:
        write(self.skill / 'SKILL.md', BLOCK_SKILL)
        code, data = self.box.run('validate-proposal', self.propose(
            edit('replace', '  いつ使うかの説明（本文は次の行に書く形）\n', '')))
        self.assertEqual(code, 1, self.box.last_output)
        self.assertIn('description が空になります', data['errors'][0])

    def test_changing_frontmatter_is_allowed_with_a_warning(self) -> None:
        write(self.skill / 'SKILL.md', BLOCK_SKILL)
        data = self.box.ok('validate-proposal', self.propose(edit('replace', 'いつ使うかの説明', 'テストを直すときの説明')))
        self.assertEqual(len(data['warnings']), 1)
        self.assertIn('frontmatter', data['warnings'][0])
        # 本文だけの変更では警告は出ない
        self.assertEqual(self.box.ok('validate-proposal', self.propose(GOOD_EDIT))['warnings'], [])


class MalformedProposalTest(OpsBase):
    def test_nested_lists_in_frontmatter_are_errors_not_crashes(self) -> None:
        pid = self.propose(GOOD_EDIT)
        path = self.repo / 'proposals' / (pid + '.md')
        write(path, read(path).replace('patterns: [P-0001]', 'patterns: [["P-0001"]]'))
        code, data = self.box.run('validate-proposal', pid)
        self.assertEqual(code, 1, self.box.last_output)
        self.assertIn('patterns', data['errors'][0])
        code, data = self.box.run('lint')
        self.assertEqual(code, 1, self.box.last_output)
        self.assertIn('proposal-patterns', {e['code'] for e in data['errors']})


class LedgerPrivacyTest(OpsBase):
    def test_private_context_lines_are_masked_in_the_ledger(self) -> None:
        # 編集箇所の 1 行上（diff の文脈の行）に、禁止語とメールアドレスがあるスキル
        private = ALPHA_SKILL.replace('## 手順\n', '## 手順\n%s の宿題のときは %s に送る\n' % (DENY_WORDS[0], FAKE_EMAIL))
        write(self.skill / 'SKILL.md', private)
        pid = self.propose(GOOD_EDIT)
        data = self.box.ok('apply', pid)
        ledger = self.impact()
        self.assertNotIn(DENY_WORDS[0], ledger)
        self.assertNotIn(FAKE_EMAIL, ledger)
        self.assertIn(' [伏せ字]', ledger)            # 文脈の行は、行頭の印だけ残して伏せる
        self.assertIn('+1. 先に確認する（必須）', ledger)  # 当たっていない行はそのまま
        self.assertEqual(data['masked_lines'], 1)
        self.assertIn('伏せました', data['masked_note'])
        self.assertNotIn(DENY_WORDS[0], self.box.last_output)
        # スキル本体と、スナップショットの全文は伏せない
        self.assertIn(DENY_WORDS[0], read(self.skill / 'SKILL.md'))
        self.assertIn(DENY_WORDS[0], read(self.repo / 'snapshots' / pid / 'before' / 'SKILL.md'))
        # 台帳はコミット済みで、次の週次の privacy に当たらない
        self.assertEqual(self.box.dirty(), '')
        self.box.ok('privacy')
        self.box.ok('lint')

    def test_private_proposal_text_is_masked_when_rejected(self) -> None:
        pid = self.propose(GOOD_EDIT)
        path = self.repo / 'proposals' / (pid + '.md')
        write(path, read(path).replace('確認の段が飛ばされなくなる。', '%s でも確認の段が飛ばされなくなる。' % DENY_WORDS[1]))
        self.box.commit_all('private proposal')
        data = self.box.ok('reject', pid, '--reason', '手順が長くなる')
        self.assertNotIn(DENY_WORDS[1], self.impact())
        self.assertIn('[伏せ字]', self.impact())
        self.assertEqual(data['masked_lines'], 1)
        self.box.ok('lint')

    def test_private_pattern_name_is_masked_in_purpose_md(self) -> None:
        pattern = self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md'
        write(pattern, read(pattern).replace('name: 確認の段を飛ばす', 'name: %s の確認を飛ばす' % DENY_WORDS[0]))
        self.box.commit_all('private name')
        data = self.box.ok('apply', self.propose(GOOD_EDIT))
        purpose = read(self.skill / 'PURPOSE.md')
        self.assertNotIn(DENY_WORDS[0], purpose)
        self.assertIn('- P-0001: [伏せ字] の確認を飛ばす', purpose)
        self.assertGreaterEqual(data['masked_lines'], 1)

    def test_unreadable_denylist_refuses_every_writing_command(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.denylist.unlink()
        for argv in (('apply', pid), ('reject', pid, '--reason', '理由'), ('rollback', pid),
                     ('record-review', pid, '--verdict', 'keep'),
                     ('feedback', '--host', 'codex', '--skill', 'delta-skill', '--verdict', 'bad', '--note', 'メモ'),
                     ('answer', 'Q-0001', '--text', '回答')):
            code, data = self.box.run(*argv)
            self.assertEqual(code, 1, (argv, self.box.last_output))
            self.assertEqual(data['denylist_loaded'], False)
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertEqual(self.impact(), '# スキル変更の台帳\n')
        self.assertEqual(read(self.repo / 'inbox' / 'corrections.md'), '# 事故報告・満足度\n')
        self.assertEqual(self.box.dirty(), '')


SECOND = '2026-12-03-claude-user-alpha-skill'


class RollbackOrderTest(OpsBase):
    def test_older_change_cannot_be_rolled_back_before_the_newer_one(self) -> None:
        first = self.propose(GOOD_EDIT)
        self.box.ok('apply', first)
        second = self.propose(edit('append', None, '- 二つ目の提案が足した行'), proposal_id=SECOND)
        self.box.ok('apply', second, today='2026-12-03')
        both = read(self.skill / 'SKILL.md')
        # 古いほうを先に戻そうとすると、--force を付けても止まる（新しいほうの変更ごと消えてしまうため）
        for extra in ((), ('--force',)):
            code, data = self.box.run('rollback', first, *extra)
            self.assertEqual(code, 1, self.box.last_output)
            self.assertEqual(data['newer_applied'], [second])
            self.assertIn(second, data['message'])
        self.assertEqual(read(self.skill / 'SKILL.md'), both)
        self.assertEqual(self.status_of(first), 'status: applied')
        code, _ = self.box.run('record-review', first, '--verdict', 'revert', '--note', '戻す')
        self.assertEqual(code, 1)
        # 新しい順に戻せば、適用前の本文に戻る
        self.box.ok('rollback', second)
        self.assertIn('1b. テストを実行する', read(self.skill / 'SKILL.md'))
        self.assertNotIn('二つ目の提案', read(self.skill / 'SKILL.md'))
        self.box.ok('rollback', first)
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertEqual(self.box.dirty(), '')


if __name__ == '__main__':
    unittest.main()

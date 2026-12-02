# tests/test_ops.py
"""validate-proposal / apply / reject / rollback / record-review。スキルの置き場は一時フォルダで代用する。"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from helpers import ALPHA_SKILL, GOOD_EDIT, Sandbox, add_pattern, add_proposal, read, write

PID = '2026-12-02-claude-user-alpha-skill'


def edit(op: str, target: str | None, content: str, file: str = 'SKILL.md') -> dict:
    item = {'file': file, 'op': op, 'content': content}
    if target is not None:
        item['target'] = target
    return {'edits': [item]}


class OpsBase(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)
        self.repo = self.box.repo
        self.skill = self.box.claude_real / 'alpha-skill'
        add_pattern(self.box)
        self.box.commit_all('pattern')

    def propose(self, change: dict, **kwargs: object) -> str:
        pid = add_proposal(self.box, change, **kwargs)
        self.box.commit_all('proposal')
        return pid

    def status_of(self, pid: str = PID) -> str:
        return next(line for line in read(self.repo / 'proposals' / (pid + '.md')).split('\n')
                    if line.startswith('status:'))

    def impact(self) -> str:
        return read(self.repo / 'wiki' / 'skill-impact.md')


class ValidateTest(OpsBase):
    def test_valid_patch_passes(self) -> None:
        data = self.box.ok('validate-proposal', self.propose(GOOD_EDIT))
        self.assertEqual((data['target'], data['changed_files']), ('claude-user:alpha-skill', ['SKILL.md']))
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)  # 検査は書き換えない

    def test_target_found_zero_times_stops(self) -> None:
        code, data = self.box.run('validate-proposal', self.propose(edit('replace', '本文に無い文字列', 'x')))
        self.assertEqual(code, 1)
        self.assertIn('0 か所', data['errors'][0])

    def test_target_found_twice_stops(self) -> None:
        for op in ('replace', 'insert_after'):
            code, data = self.box.run('validate-proposal', self.propose(edit(op, '- 確認する', 'x')))
            self.assertEqual(code, 1)
            self.assertIn('2 か所', data['errors'][0])

    def test_append_needs_no_target(self) -> None:
        self.box.ok('validate-proposal', self.propose(edit('append', None, '- 追記')))

    def test_losing_skill_frontmatter_stops(self) -> None:
        change = edit('replace', 'name: alpha-skill\n', '')
        code, data = self.box.run('validate-proposal', self.propose(change))
        self.assertEqual(code, 1)
        self.assertIn('frontmatter', data['errors'][0])

    def test_observe_only_target_stops(self) -> None:
        pid = self.propose(edit('append', None, 'x'), proposal_id='2026-12-02-agents-user-delta-skill',
                           target='agents-user:delta-skill', target_path=self.box.agents_skills / 'delta-skill')
        code, data = self.box.run('validate-proposal', pid)
        self.assertEqual(code, 1)
        self.assertIn('observe_only', data['errors'][0])

    def test_target_and_path_must_agree(self) -> None:
        pid = self.propose(GOOD_EDIT, target='codex-user:alpha-skill')
        code, data = self.box.run('validate-proposal', pid)
        self.assertEqual(code, 1)
        self.assertIn('合っていません', data['errors'][0])

    def test_path_escape_and_purpose_edit_stop(self) -> None:
        for file in ('../other/SKILL.md', 'PURPOSE.md'):
            code, _ = self.box.run('validate-proposal', self.propose(edit('append', None, 'x', file=file)))
            self.assertEqual(code, 1, file)

    def test_unknown_proposal_is_usage_error(self) -> None:
        self.assertEqual(self.box.run('validate-proposal', 'no-such-id')[0], 2)
        self.assertEqual(self.box.run('validate-proposal', '../x')[0], 2)

    def test_against_raw_uses_the_copy(self) -> None:
        pid = self.propose(GOOD_EDIT)
        copy = self.box.raw / 'skills' / '20261202-133000' / 'claude-user' / 'alpha-skill' / 'SKILL.md'
        write(copy, ALPHA_SKILL)
        # 本物の置き場が先に書き換わっていても、写しに対する検査は通る
        write(self.skill / 'SKILL.md', ALPHA_SKILL.replace('1. テストを実行する', '1. 別の文'))
        data = self.box.ok('validate-proposal', pid, '--against', 'raw')
        self.assertTrue(data['base_dir'].endswith('raw/skills/20261202-133000/claude-user/alpha-skill'))
        self.assertEqual(self.box.run('validate-proposal', pid)[0], 1)

    def test_against_raw_without_copy_stops(self) -> None:
        code, data = self.box.run('validate-proposal', self.propose(GOOD_EDIT), '--against', 'raw')
        self.assertEqual(code, 1)
        self.assertIn('写しがありません', data['errors'][0])

    def test_weak_evidence_is_a_warning(self) -> None:
        self.box.config['min_evidence_for_proposal'] = 5
        self.box.save_config()
        data = self.box.ok('validate-proposal', self.propose(GOOD_EDIT))
        self.assertEqual(len(data['warnings']), 1)


class ApplyTest(OpsBase):
    def test_apply_edits_skill_and_records_everything(self) -> None:
        pid = self.propose(GOOD_EDIT)
        data = self.box.ok('apply', pid, '--reason', '確認の読み落としを減らす')
        skill = read(self.skill / 'SKILL.md')
        self.assertIn('1. 先に確認する（必須）\n1b. テストを実行する\n2. 結果を報告する', skill)
        # スナップショット（適用前の写し）
        self.assertEqual(read(self.repo / 'snapshots' / pid / 'before' / 'SKILL.md'), ALPHA_SKILL)
        meta = json.loads(read(self.repo / 'snapshots' / pid / 'meta.json'))
        self.assertEqual(sorted(c['file'] for c in meta['changed']), ['PURPOSE.md', 'SKILL.md'])
        # PURPOSE.md
        purpose = read(self.skill / 'PURPOSE.md')
        for expected in ('## Origin', '## Patterns Addressed\n- P-0001: 確認の段を飛ばす', '## Evolution History',
                         '- 2026-12-02 | %s | patch: SKILL.md に replace 1 件' % pid):
            self.assertIn(expected, purpose)
        # skill-impact
        impact = self.impact()
        for expected in ('## %s | 2026-12-02 | applied' % pid, '- 対象: claude-user:alpha-skill', '- hosts: claude-code',
                         '- 種類: patch', '- 対象パターン: P-0001', '- 理由: 確認の読み落としを減らす',
                         '- review_at: 2026-12-30', '```diff', '+1. 先に確認する（必須）', '-1. テストを実行する'):
            self.assertIn(expected, impact)
        self.assertEqual(data['review_at'], '2026-12-30')
        self.assertEqual(self.status_of(), 'status: applied')
        # 変えたファイルだけを 1 コミットにし、作業ツリーをきれいに保つ
        self.assertTrue(data['commit']['committed'])
        self.assertEqual(self.box.dirty(), '')
        self.assertIn('apply %s' % pid, self.box.git('log', '-1', '--format=%s'))
        self.assertEqual(self.box.ok('lint')['ok'], True)

    def test_no_commit_leaves_changes_uncommitted(self) -> None:
        data = self.box.ok('apply', self.propose(GOOD_EDIT), '--no-commit')
        self.assertFalse(data['commit']['committed'])
        self.assertEqual(sorted(line[3:] for line in self.box.dirty().split('\n')),
                         ['proposals/%s.md' % PID, 'wiki/skill-impact.md'])

    def test_invalid_proposal_is_not_applied(self) -> None:
        code, _ = self.box.run('apply', self.propose(edit('replace', '- 確認する', 'x')))
        self.assertEqual(code, 1)
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertFalse((self.repo / 'snapshots').exists())
        self.assertEqual(self.status_of(), 'status: pending')

    def test_apply_twice_stops(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        self.assertEqual(self.box.run('apply', pid)[0], 1)

    def test_newlines_and_other_files_are_preserved(self) -> None:
        (self.skill / 'SKILL.md').write_bytes(ALPHA_SKILL.replace('\n', '\r\n').encode('utf-8'))
        write(self.skill / 'notes.txt', 'そのまま\n')
        self.box.ok('apply', self.propose(GOOD_EDIT))
        data = (self.skill / 'SKILL.md').read_bytes()
        self.assertIn('1. 先に確認する（必須）\r\n1b. テストを実行する\r\n'.encode('utf-8'), data)
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))
        self.assertEqual(read(self.skill / 'notes.txt'), 'そのまま\n')

    def test_insert_after_and_append(self) -> None:
        change = {'edits': [
            {'file': 'SKILL.md', 'op': 'insert_after', 'target': '## 手順', 'content': '0. 前提を読む'},
            {'file': 'SKILL.md', 'op': 'append', 'content': '- 最後に記録する'}]}
        self.box.ok('apply', self.propose(change))
        skill = read(self.skill / 'SKILL.md')
        self.assertIn('## 手順\n0. 前提を読む\n1. テストを実行する', skill)
        self.assertTrue(skill.endswith('- 確認する\n- 最後に記録する\n'))

    def test_create_makes_a_new_skill(self) -> None:
        new_dir = self.box.claude_real / 'omega-skill'
        change = {'files': {'SKILL.md': '---\nname: omega-skill\ndescription: 新しいスキル\n---\n# Omega\n',
                            'PURPOSE.md': '# PURPOSE\n\n## Origin\nP-0001 から作った\n\n## Patterns Addressed\n\n## Evolution History\n'}}
        pid = self.propose(change, proposal_id='2026-12-02-claude-user-omega-skill', action='create',
                           target='claude-user:omega-skill', target_path=new_dir)
        self.box.ok('apply', pid)
        self.assertIn('name: omega-skill', read(new_dir / 'SKILL.md'))
        purpose = read(new_dir / 'PURPOSE.md')
        self.assertIn('P-0001 から作った', purpose)
        self.assertIn('| %s | create: ' % pid, purpose)
        self.assertIn('- 種類: create', self.impact())
        # 取り消すと、作ったフォルダごと無くなる
        self.box.ok('rollback', pid)
        self.assertFalse(new_dir.exists())

    def test_create_over_existing_skill_stops(self) -> None:
        change = {'files': {'SKILL.md': '---\nname: alpha-skill\ndescription: x\n---\n'}}
        code, data = self.box.run('validate-proposal', self.propose(change, action='create'))
        self.assertEqual(code, 1)
        self.assertIn('patch', data['errors'][0])

    def test_unattended_env_refuses_apply_even_with_explicit_locations(self) -> None:
        # 無人実行の細かい試験は test_unattended.py。ここでは、apply がスキルに触らないことだけを確かめる
        pid = self.propose(GOOD_EDIT)
        with mock.patch.dict(os.environ, {'WIKISKILL_UNATTENDED': '1'}):
            code, data = self.box.run('apply', pid)
        self.assertEqual(code, 2)
        self.assertIn('無人実行', data['error'])
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertFalse((self.repo / 'snapshots').exists())


class RejectRollbackReviewTest(OpsBase):
    def test_reject_records_full_proposal_and_reason(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('reject', pid, '--reason', '手順が長くなりすぎる')
        impact = self.impact()
        for expected in ('## %s | 2026-12-02 | rejected' % pid, '- 理由: 手順が長くなりすぎる', '## 変更内容',
                         '"target": "1. テストを実行する"'):
            self.assertIn(expected, impact)
        self.assertEqual(self.status_of(), 'status: rejected')
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertEqual(self.box.dirty(), '')
        # 台帳の中に提案の全文（'## 根拠' などの見出し）が入っても、lint は通る
        self.box.ok('lint')
        self.assertEqual(self.box.run('apply', pid)[0], 1)

    def test_reject_needs_a_reason(self) -> None:
        self.assertEqual(self.box.run('reject', self.propose(GOOD_EDIT))[0], 2)

    def test_rollback_restores_the_snapshot(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        data = self.box.ok('rollback', pid, '--reason', '効果が無かった')
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertFalse((self.skill / 'PURPOSE.md').exists())  # 適用前には無かった
        self.assertEqual(sorted(data['restored']), ['PURPOSE.md', 'SKILL.md'])
        self.assertEqual(self.status_of(), 'status: rolled-back')
        self.assertIn('## %s | 2026-12-02 | rolled-back' % pid, self.impact())
        self.assertEqual(self.box.dirty(), '')

    def test_rollback_detects_later_edits(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        edited = read(self.skill / 'SKILL.md') + '- あとから手で足した行\n'
        write(self.skill / 'SKILL.md', edited)
        code, data = self.box.run('rollback', pid)
        self.assertEqual(code, 1)
        self.assertEqual([m['file'] for m in data['mismatches']], ['SKILL.md'])
        self.assertIn('+- あとから手で足した行', data['mismatches'][0]['diff'])
        self.assertEqual(read(self.skill / 'SKILL.md'), edited)  # 止まったら何も戻さない
        self.assertEqual(self.status_of(), 'status: applied')
        self.box.ok('rollback', pid, '--force')
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)

    def test_rollback_needs_an_applied_proposal(self) -> None:
        self.assertEqual(self.box.run('rollback', self.propose(GOOD_EDIT))[0], 1)

    def test_review_due_and_record_review(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        self.assertEqual(self.box.ok('review-due', today='2026-12-29')['due'], [])
        # 適用日より後に証拠が 1 件増えた（再発）
        pattern = self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md'
        text = read(pattern).replace('evidence_count: 3', 'evidence_count: 4').replace(
            '## 対処', '- 2026-12-20 | codex | demo | 019b0000 | 適用後も確認の段を飛ばした\n## 対処')
        write(pattern, text.replace('hosts: ["claude-code"]', 'hosts: ["claude-code", "codex"]'))
        self.box.commit_all('more evidence')
        due = self.box.ok('review-due', today='2026-12-30')['due']
        self.assertEqual([(d['id'], d['review_at'], d['recurrences']) for d in due], [(pid, '2026-12-30', 1)])
        self.assertEqual(due[0]['patterns'], [{'id': 'P-0001', 'status': 'active', 'new_evidence': 1}])
        self.assertEqual(self.box.ok('status', today='2026-12-30')['counts']['reviews_due'], 1)

        self.box.ok('record-review', pid, '--verdict', 'keep', '--note', '再発 1 件。様子を見る', today='2026-12-30')
        impact = self.impact()
        for expected in ('## %s | 2026-12-30 | review' % pid, '- 見直し: keep', '- メモ: 再発 1 件。様子を見る'):
            self.assertIn(expected, impact)
        self.assertEqual(self.box.ok('review-due', today='2026-12-31')['due'], [])
        self.assertEqual(self.box.dirty(), '')
        self.assertIn('1b. テストを実行する', read(self.skill / 'SKILL.md'))

    def test_record_review_revert_rolls_back(self) -> None:
        pid = self.propose(GOOD_EDIT)
        self.box.ok('apply', pid)
        self.box.ok('record-review', pid, '--verdict', 'revert', '--note', '逆効果', today='2026-12-30')
        self.assertEqual(read(self.skill / 'SKILL.md'), ALPHA_SKILL)
        self.assertEqual(self.status_of(), 'status: rolled-back')
        impact = self.impact()
        self.assertIn('| 2026-12-30 | rolled-back', impact)
        self.assertIn('- 見直し: revert', impact)
        self.assertEqual(self.box.dirty(), '')

    def test_record_review_needs_an_applied_record(self) -> None:
        code, _ = self.box.run('record-review', self.propose(GOOD_EDIT), '--verdict', 'keep')
        self.assertEqual(code, 1)


if __name__ == '__main__':
    unittest.main()

# tests/test_manage_more.py
"""差し戻し分: 新しい回答の決め方と answer --revise、前回の実行の決め方、feedback の対象の検査。"""
from __future__ import annotations

import json
import unittest

from helpers import DENY_WORDS, Sandbox, add_pattern, read, write


class NewAnswersTest(unittest.TestCase):
    """「新しい回答」= 回答済みで、保守役が読んだ記録（取り込みのときに付く）に無いもの。"""

    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)
        self.box.install_logs('claude-code')
        self.questions = self.box.repo / 'inbox' / 'questions.md'
        write(self.questions, read(self.questions)
              + '- [ ] Q-0001 | 2026-12-01 | この中断は意図したものですか | 根拠: 11111111-L3\n'
              + '- [ ] Q-0002 | 2026-12-01 | 再実行は失敗のためですか | 根拠: 22222222-L2\n')
        self.box.commit_all('questions')

    def new_answers(self, today: str = '2026-12-07') -> list[str]:
        return [a['id'] for a in self.box.ok('status', today=today)['answered_questions_new']]

    def weekly(self, today: str) -> dict:
        """週次の取り込み 1 回分（scan → sample → commit-state）。"""
        scan = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00', today=today)
        sample = self.box.ok('sample', '--run', scan['run_id'], today=today)
        self.box.ok('commit-state', '--run', scan['run_id'], today=today)
        return sample

    def test_answer_given_on_the_run_day_is_new_only_once(self) -> None:
        # 週次の当日、実行より前に回答した
        self.box.ok('answer', 'Q-0001', '--text', 'はい', today='2026-12-07')
        self.assertEqual(self.new_answers(), ['Q-0001'])
        sample = self.weekly('2026-12-07')
        self.assertEqual(sample['answered_question_ids'], ['Q-0001'])
        manifest = json.loads(read(self.box.raw / 'traces' / sample['run_id'] / 'manifest.json'))
        self.assertEqual(manifest['answered_question_ids'], ['Q-0001'])
        # 取り込んだあとは、同じ日でも翌週でも、もう新しい回答ではない
        self.assertEqual(self.new_answers('2026-12-07'), [])
        self.assertEqual(self.new_answers('2026-12-14'), [])
        self.assertEqual(json.loads(read(self.box.raw / 'state.json'))['read_answers'], ['Q-0001'])

    def test_answer_given_after_the_run_is_new_next_time(self) -> None:
        self.box.ok('answer', 'Q-0001', '--text', 'はい', today='2026-12-07')
        self.weekly('2026-12-07')
        # 同じ日の、実行のあとに付けた回答
        self.box.ok('answer', 'Q-0002', '--text', 'いいえ', today='2026-12-07')
        self.assertEqual(self.new_answers('2026-12-14'), ['Q-0002'])
        self.assertEqual(self.weekly('2026-12-14')['answered_question_ids'], ['Q-0002'])
        self.assertEqual(self.new_answers('2026-12-21'), [])

    def test_answers_are_marked_read_only_when_the_run_is_committed(self) -> None:
        self.box.ok('answer', 'Q-0001', '--text', 'はい', today='2026-12-07')
        scan = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00')
        self.box.ok('sample', '--run', scan['run_id'])
        # 取り込みに失敗した週（commit-state を呼ばない）は、次回もう一度読ませる
        self.assertEqual(self.new_answers('2026-12-14'), ['Q-0001'])

    def test_revise_replaces_the_answer_and_makes_it_new_again(self) -> None:
        self.box.ok('answer', 'Q-0001', '--text', 'はい', today='2026-12-07')
        self.weekly('2026-12-07')
        code, data = self.box.run('answer', 'Q-0001', '--text', '上書きのつもり')
        self.assertEqual(code, 1)
        self.assertIn('--revise', data['message'])
        data = self.box.ok('answer', 'Q-0001', '--text', 'はい。上限は 3 本', '--revise', today='2026-12-09')
        self.assertTrue(data['revised'])
        lines = read(self.questions).split('\n')
        self.assertEqual(lines[1:4], [
            '- [x] Q-0001 | 2026-12-01 | この中断は意図したものですか | 根拠: 11111111-L3',
            '  - 回答 2026-12-09: はい。上限は 3 本',
            '- [ ] Q-0002 | 2026-12-01 | 再実行は失敗のためですか | 根拠: 22222222-L2'])
        self.assertEqual(self.box.dirty(), '')
        self.assertIn('answer Q-0001 (revise)', self.box.git('log', '-1', '--format=%s'))
        self.box.ok('lint')
        # 書き直した回答は、保守役がもう一度読む
        self.assertEqual(self.new_answers('2026-12-14'), ['Q-0001'])

    def test_revise_needs_an_answered_question(self) -> None:
        code, data = self.box.run('answer', 'Q-0002', '--text', 'いいえ', '--revise')
        self.assertEqual(code, 1)
        self.assertIn('まだ回答がありません', data['message'])
        self.assertEqual(self.box.run('answer', 'Q-0009', '--text', 'x', '--revise')[0], 2)


class LastRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.reports = self.box.repo / 'reports'

    def report(self, name: str, status: str, run_id: str) -> None:
        write(self.reports / name, '---\nstatus: %s\nengine: claude\nrun_id: %s\n---\n' % (status, run_id))

    def last(self) -> tuple[str, str]:
        run = self.box.ok('status')['last_run']
        return run['report'], run['status']

    def test_second_report_of_the_day_is_the_latest(self) -> None:
        # 名前の並びでは「-weekly-153000.md」が「-weekly.md」より前に来る
        self.report('2026-12-02-weekly.md', 'failed', '20261202-090000')
        self.report('2026-12-02-weekly-153000.md', 'ok', '20261202-152500')
        self.assertEqual(self.last(), ('reports/2026-12-02-weekly-153000.md', 'ok'))

    def test_order_follows_the_run_id_time_not_the_file_name(self) -> None:
        self.report('2026-12-02-weekly.md', 'ok', '20261202-180000')
        self.report('2026-12-02-weekly-091500.md', 'failed', 'none')
        self.assertEqual(self.last(), ('reports/2026-12-02-weekly.md', 'ok'))
        self.report('2026-12-09-weekly.md', 'empty', '20261209-133000')
        self.assertEqual(self.last(), ('reports/2026-12-09-weekly.md', 'empty'))


class FeedbackTargetTest(unittest.TestCase):
    def test_skill_name_that_hits_the_denylist_is_written_masked(self) -> None:
        box = Sandbox(self, git=True)
        add_pattern(box)
        box.commit_all('pattern')
        # スキルの名前そのものが禁止語に当たる
        write(box.denylist, 'delta-skill\n')
        data = box.ok('feedback', '--host', 'codex', '--skill', 'delta-skill', '--verdict', 'bad', '--note', '手順を飛ばした')
        self.assertEqual((data['target'], data['name_hidden']), ('agents-user:[伏せ字]', True))
        corrections = read(box.repo / 'inbox' / 'corrections.md')
        self.assertNotIn('delta-skill', corrections)
        self.assertIn('| codex | agents-user:[伏せ字] | bad | 手順を飛ばした | session=-', corrections)
        self.assertNotIn('delta-skill', box.git('log', '-1', '--format=%s'))
        # 取り込み済みの inbox が、次の週次の privacy と lint に当たらない
        box.ok('privacy')
        box.ok('lint')

    def test_scope_that_hits_the_denylist_is_written_masked(self) -> None:
        box = Sandbox(self, git=True)
        write(box.denylist, DENY_WORDS[1] + '\n')
        scope = 'plugin:%s/1.0.0' % DENY_WORDS[1]
        data = box.ok('feedback', '--host', 'claude-code', '--skill', 'gamma-skill', '--scope', scope,
                      '--verdict', 'good', '--note', '1 回で終わった')
        self.assertTrue(data['name_hidden'])
        self.assertNotIn(DENY_WORDS[1], read(box.repo / 'inbox' / 'corrections.md'))
        box.ok('privacy')


if __name__ == '__main__':
    unittest.main()

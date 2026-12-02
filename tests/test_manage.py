# tests/test_manage.py
"""feedback / answer / archive / status と、CLI としての振る舞い。"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest

from helpers import DENY_WORDS, FAKE_EMAIL, GOOD_EDIT, ROOT, Sandbox, add_pattern, add_proposal, read, write


class FeedbackAnswerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)
        self.repo = self.box.repo

    def corrections(self) -> list[str]:
        return [line for line in read(self.repo / 'inbox' / 'corrections.md').split('\n') if line.startswith('- [')]

    def test_feedback_appends_one_line_and_commits(self) -> None:
        data = self.box.ok('feedback', '--host', 'codex', '--skill', 'delta-skill', '--verdict', 'bad',
                           '--note', '手順を 1 つ飛ばした | 2 回目', '--session', '019b0000-aaaa')
        self.assertEqual(data['target'], 'agents-user:delta-skill')
        self.assertEqual(self.corrections(), [
            '- [ ] 2026-12-02 | codex | agents-user:delta-skill | bad | 手順を 1 つ飛ばした ｜ 2 回目 | session=019b0000-aaaa'])
        self.assertEqual(self.box.dirty(), '')
        self.box.ok('lint')
        self.assertEqual(self.box.ok('status')['counts']['corrections_open'], 1)

    def test_same_name_in_two_roots_needs_scope(self) -> None:
        args = ('feedback', '--host', 'claude-code', '--skill', 'alpha-skill', '--verdict', 'good', '--note', '1 回で終わった')
        code, data = self.box.run(*args)
        self.assertEqual(code, 2)
        self.assertEqual(sorted(c['target'] for c in data['candidates']),
                         ['claude-user:alpha-skill', 'codex-user:alpha-skill'])
        self.assertEqual(self.corrections(), [])
        self.box.ok(*args, '--scope', 'codex-user')
        self.assertIn('| claude-code | codex-user:alpha-skill | good | 1 回で終わった | session=-', self.corrections()[0])

    def test_unknown_skill_and_host_stop(self) -> None:
        base = ('--verdict', 'bad', '--note', 'x')
        self.assertEqual(self.box.run('feedback', '--host', 'codex', '--skill', 'nothing', *base)[0], 2)
        self.assertEqual(self.box.run('feedback', '--host', 'hermes', '--skill', 'delta-skill', *base)[0], 2)
        # 置き場に今は無いスキル（プラグインなど）は、scope を明示すれば受ける
        self.box.ok('feedback', '--host', 'claude-code', '--skill', 'gamma-skill', '--scope', 'plugin:plug/1.0.0', *base)

    def test_private_note_is_refused_without_echo(self) -> None:
        for note in ('連絡は %s まで' % FAKE_EMAIL, '%s の宿題のとき' % DENY_WORDS[0]):
            code, _ = self.box.run('feedback', '--host', 'codex', '--skill', 'delta-skill', '--verdict', 'bad', '--note', note)
            self.assertEqual(code, 1)
            self.assertNotIn(FAKE_EMAIL, self.box.last_output)
            self.assertNotIn(DENY_WORDS[0], self.box.last_output)
        self.assertEqual(self.corrections(), [])

    def test_answer_marks_question_and_adds_answer_line(self) -> None:
        questions = self.repo / 'inbox' / 'questions.md'
        write(questions, read(questions) + '- [ ] Q-0001 | 2026-12-01 | この中断は意図したものですか | 根拠: 11111111-L3\n'
              '- [ ] Q-0002 | 2026-12-01 | 再実行は失敗のためですか | 根拠: 22222222-L2\n')
        self.box.commit_all('questions')
        self.box.ok('answer', 'Q-0001', '--text', 'はい、別の作業を\n頼みたかった')
        lines = read(questions).split('\n')
        self.assertEqual(lines[1:4], [
            '- [x] Q-0001 | 2026-12-01 | この中断は意図したものですか | 根拠: 11111111-L3',
            '  - 回答 2026-12-02: はい、別の作業を 頼みたかった',
            '- [ ] Q-0002 | 2026-12-01 | 再実行は失敗のためですか | 根拠: 22222222-L2'])
        self.assertEqual(self.box.dirty(), '')
        self.box.ok('lint')
        status = self.box.ok('status')
        self.assertEqual((status['counts']['questions_open'], status['counts']['questions_answered_new']), (1, 1))
        self.assertEqual(status['next_question_id'], 'Q-0003')
        self.assertEqual(self.box.run('answer', 'Q-0001', '--text', 'もう一度')[0], 1)
        self.assertEqual(self.box.run('answer', 'Q-0009', '--text', 'x')[0], 2)


class ArchiveStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self, git=True)
        self.repo = self.box.repo
        add_pattern(self.box, 'P-0001', status='resolved', last_seen='2026-08-01')
        second = add_pattern(self.box, 'P-0002', slug='other')
        write(second, read(second).replace('確認の段を手順の先頭に移し、必須と書く。', '[P-0001](P-0001-skip-check.md) と同じ対処。'))
        self.box.commit_all('patterns')

    def test_archive_moves_pattern_and_keeps_wiki_valid(self) -> None:
        self.assertEqual(self.box.ok('status')['archive_candidates'], ['P-0001'])
        data = self.box.ok('archive', 'P-0001')
        self.assertEqual(data['moved_to'], 'wiki/archive/P-0001-skip-check.md')
        self.assertFalse((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').exists())
        self.assertTrue((self.repo / 'wiki' / 'archive' / 'P-0001-skip-check.md').is_file())
        index = read(self.repo / 'wiki' / 'index.md')
        self.assertNotIn('P-0001', index)
        self.assertIn('P-0002', index)
        self.assertIn('## [2026-12-02] archive | P-0001\n- P-0001 確認の段を飛ばす を archive へ移した',
                      read(self.repo / 'wiki' / 'log.md'))
        self.assertIn('](../archive/P-0001-skip-check.md)', read(self.repo / 'wiki' / 'patterns' / 'P-0002-other.md'))
        self.assertEqual(self.box.dirty(), '')
        self.assertIn('R', self.box.git('show', '--stat', '--format=', '-M', '--name-status', 'HEAD'))
        lint = self.box.ok('lint')
        self.assertEqual(lint['counts'], {'patterns': 1, 'archived': 1, 'proposals': 0})
        self.assertEqual(self.box.ok('status')['archive_candidates'], [])

    def test_archive_unknown_pattern(self) -> None:
        self.assertEqual(self.box.run('archive', 'P-0404')[0], 2)
        self.assertEqual(self.box.run('archive', 'nonsense')[0], 2)

    def test_status_lists_what_needs_the_user(self) -> None:
        add_proposal(self.box, GOOD_EDIT)
        write(self.repo / 'reports' / '2026-11-25-weekly.md', '---\nstatus: failed\nengine: claude\nrun_id: r1\n---\n')
        write(self.repo / 'reports' / '2026-12-02-weekly.md', '---\nstatus: ok\nengine: codex\nrun_id: r2\n---\n')
        status = self.box.ok('status')
        self.assertEqual(status['counts']['proposals_pending'], 1)
        self.assertEqual(status['pending_proposals'][0]['target'], 'claude-user:alpha-skill')
        self.assertEqual(status['last_run'], {'report': 'reports/2026-12-02-weekly.md', 'date': '2026-12-02',
                                              'engine': 'codex', 'status': 'ok', 'run_id': 'r2'})
        self.assertEqual(status['next_pattern_id'], 'P-0003')


class CommandLineTest(unittest.TestCase):
    """別プロセスで起動したときの終了コードと文字コード。"""

    def setUp(self) -> None:
        self.box = Sandbox(self)

    def call(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / 'tools' / 'wikiskill.py'), *argv, '--repo', str(self.box.repo),
             '--config', str(self.box.config_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)

    def test_stdout_is_utf8_json_and_exit_codes(self) -> None:
        proc = self.call('lint', '--pretty')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout.decode('utf-8'))['ok'])
        self.assertIn(b'\n  "ok": true', proc.stdout.replace(b'\r\n', b'\n'))
        (self.box.repo / 'wiki' / 'index.md').unlink()
        failed = self.call('lint')
        self.assertEqual(failed.returncode, 1)
        self.assertIn('ファイルがありません', failed.stdout.decode('utf-8'))
        self.assertEqual(self.call('no-such-command').returncode, 2)
        self.assertEqual(self.call().returncode, 2)

    def test_common_options_work_before_the_subcommand(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'tools' / 'wikiskill.py'), '--repo', str(self.box.repo), '--config',
             str(self.box.config_path), 'status'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.decode('utf-8'))['next_pattern_id'], 'P-0001')

    def test_tool_log_is_written_as_json_lines(self) -> None:
        self.box.ok('status')
        self.box.run('validate-proposal', 'no-such-id')
        lines = [json.loads(line) for line in read(self.box.repo / 'logs' / 'wikiskill.log').strip().split('\n')]
        self.assertEqual([(item['command'], item['exit_code'], item['level']) for item in lines],
                         [('status', 0, 'INFO'), ('validate-proposal', 2, 'WARNING')])
        self.assertTrue(all('timestamp' in item and 'message' in item for item in lines))


if __name__ == '__main__':
    unittest.main()

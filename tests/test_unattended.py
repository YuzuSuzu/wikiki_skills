# tests/test_unattended.py
"""無人実行で道具が受け付けるもの（読むだけの 4 本）と、断るもの。run ID の形の検査。

道具を作業場のリポジトリへ写し、別プロセスで --repo なしに動かす（無人の LLM が呼ぶのと同じ形）。
"""
from __future__ import annotations

import datetime
import json
import shutil
import unittest

from helpers import GOOD_EDIT, Sandbox, add_pattern, add_proposal, read, write

from wikiskill import cli, ops, scan
from wikiskill.config import load_config
from wikiskill.sources import known_types
from wikiskill.util import UsageError

ALLOWED = ('status', 'review-due', 'lint')


class UnattendedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('claude-code')
        self.box.install_tools()
        self.other = self.box.tmp / 'elsewhere'
        self.other.mkdir()

    def unattended(self, *argv: str) -> tuple[int, dict]:
        return self.box.tool(*argv, WIKISKILL_UNATTENDED='1', WIKISKILL_RAW=str(self.box.raw))

    def test_four_read_only_commands_work(self) -> None:
        add_pattern(self.box)
        pid = add_proposal(self.box, GOOD_EDIT)
        for command in ALLOWED:
            code, data = self.unattended(command)
            self.assertEqual(code, 0, (command, self.box.last_output))
            self.assertTrue(data['ok'])
        code, data = self.unattended('validate-proposal', pid)
        self.assertEqual((code, data['target']), (0, 'claude-user:alpha-skill'), self.box.last_output)

    def test_every_other_command_is_refused(self) -> None:
        refused = [('scan',), ('sample',), ('guard',), ('privacy',), ('skills-hash',), ('commit-state', '--run', 'r1'),
                   ('apply', 'x'), ('reject', 'x', '--reason', 'r'), ('rollback', 'x'), ('archive', 'P-0001'),
                   ('record-review', 'x', '--verdict', 'keep'), ('answer', 'Q-0001', '--text', 't'),
                   ('feedback', '--host', 'codex', '--skill', 'delta-skill', '--verdict', 'bad', '--note', 'n')]
        self.assertEqual({c[0] for c in refused} | set(ALLOWED) | {'validate-proposal'}, set(cli.COMMANDS))
        for argv in refused:
            code, data = self.unattended(*argv)
            self.assertEqual(code, 2, (argv, self.box.last_output))
            self.assertIn('無人実行では %s を使えません' % argv[0], data['error'])
        # 何も書いていない（scan の結果も、事故報告も）
        self.assertFalse(self.box.raw.exists())
        self.assertEqual(read(self.box.repo / 'inbox' / 'corrections.md'), '# 事故報告・満足度\n')

    def test_location_options_are_refused(self) -> None:
        for option, value in (('--repo', str(self.other)), ('--raw', str(self.other)),
                              ('--config', str(self.box.config_path)), ('--today', '2026-01-01')):
            for argv in (('status', option, value), (option, value, 'lint')):
                code, data = self.unattended(*argv)
                self.assertEqual(code, 2, (argv, self.box.last_output))
                self.assertIn('%s を指定できません' % option, data['error'])
        self.assertEqual(list(self.other.iterdir()), [])

    def test_refusal_is_logged(self) -> None:
        self.unattended('scan')
        lines = [json.loads(line) for line in read(self.box.repo / 'logs' / 'wikiskill.log').strip().split('\n')]
        self.assertEqual([(item['command'], item['exit_code']) for item in lines], [('scan', 2)])

    def test_tool_under_worktrees_is_unattended_without_the_env(self) -> None:
        # 作業ツリー（.worktrees/weekly）に写された道具は、環境変数が無くても無人として扱う
        worktree = self.box.repo / '.worktrees' / 'weekly'
        shutil.copytree(self.box.repo, worktree, ignore=shutil.ignore_patterns('.worktrees', 'logs'))
        entry = worktree / 'tools' / 'wikiskill.py'
        code, data = self.box.tool('scan', script=entry)
        self.assertEqual(code, 2, self.box.last_output)
        self.assertIn('無人実行', data['error'])
        self.assertEqual(self.box.tool('status', script=entry)[0], 0, self.box.last_output)
        self.assertEqual(self.box.tool('status', '--repo', str(self.box.repo), script=entry)[0], 2)
        # 作業フォルダが作業ツリーの下でも同じ（道具そのものは本体のもの）
        self.assertEqual(self.box.tool('scan', cwd=worktree)[0], 2)
        # 本体の道具を、本体の作業フォルダから呼ぶぶんには無人ではない（バッチ自身が呼ぶ形）
        code, data = self.box.tool('skills-hash', '--repo', str(worktree), '--raw', str(self.box.raw),
                                   '--config', str(self.box.config_path), cwd=self.box.repo)
        self.assertEqual(code, 0, self.box.last_output)

    def test_attended_run_still_accepts_everything(self) -> None:
        code, data = self.box.tool('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00')
        self.assertEqual(code, 0, self.box.last_output)
        self.assertEqual(data['hosts']['claude-code']['episodes'], 5)


class RunIdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('claude-code')

    def test_run_id_with_path_parts_is_refused_everywhere(self) -> None:
        victim = write(self.box.tmp / 'settings.json', '{"keep": true}\n')
        for bad in ('../settings', '..', 'a/b', 'a\\b', '.hidden', '', 'C:x'):
            for argv in (('scan', '--run', bad), ('sample', '--run', bad), ('commit-state', '--run', bad),
                         ('validate-proposal', 'x', '--against', 'raw', '--run', bad)):
                code, data = self.box.run(*argv)
                self.assertEqual(code, 2, (argv, self.box.last_output))
        self.assertEqual(read(victim), '{"keep": true}\n')
        self.assertFalse((self.box.raw / 'scan').exists())

    def test_library_functions_check_the_run_id_too(self) -> None:
        # 引数の検査を通らずに呼ばれても、中の関数が同じ検査をする
        cfg = load_config(self.box.config_path, self.box.repo, known_types())
        today = datetime.date(2026, 12, 2)
        add_pattern(self.box)
        pid = add_proposal(self.box, GOOD_EDIT)
        for call in (lambda: scan.run_scan(self.box.raw, cfg, run_id='../settings'),
                     lambda: scan.run_sample(self.box.raw, cfg, today, '../settings'),
                     lambda: scan.commit_state(self.box.raw, '../settings'),
                     lambda: ops.build_plan(self.box.repo, self.box.raw, cfg, pid, 'raw', '../settings')):
            with self.assertRaisesRegex(UsageError, 'run ID'):
                call()
        self.assertFalse((self.box.raw / 'scan').exists())

    def test_ordinary_run_ids_are_accepted(self) -> None:
        data = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00', '--run', 'trial.run_1-a')
        self.assertTrue(data['scan_file'].endswith('raw/scan/trial.run_1-a.json'))


if __name__ == '__main__':
    unittest.main()

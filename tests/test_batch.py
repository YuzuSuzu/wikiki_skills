# tests/test_batch.py
"""週次バッチ（batch/run-weekly.ps1）を、作り物のエンジンで端から端まで確かめる。

本物の claude / codex は呼ばない。リポジトリは一時フォルダの写しで、本物のリポジトリにはコミットしない。
Windows PowerShell 5.1（powershell.exe）で動かす。
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import DENY_WORDS, ROOT, Sandbox, read, write

FAKE = Path(__file__).resolve().parent / 'fake_engine.py'
TOOL_RULES = ['Bash(python tools/wikiskill.py %s:*)' % name
              for name in ('status', 'review-due', 'lint', 'validate-proposal')]


class BatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.repo = self.box.repo
        for folder in ('tools', 'batch', 'prompts'):
            shutil.copytree(ROOT / folder, self.repo / folder, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(ROOT / 'AGENTS.md', self.repo / 'AGENTS.md')
        write(self.repo / '.gitignore', 'raw/\nsnapshots/\nlogs/\n__pycache__/\n.worktrees/\n')
        self.engine_log = self.box.tmp / 'engine-calls.jsonl'
        engines = {}
        for name in ('claude', 'codex'):
            wrapper = self.box.tmp / ('fake-%s.cmd' % name)
            wrapper.write_text('@echo off\r\n"%s" "%s" %s %%*\r\n' % (sys.executable, FAKE, name), encoding='ascii')
            engines[name] = {'command': str(wrapper), 'model': 'fixture', 'effort': 'high', 'max_turns': 5}
        self.box.config.update({
            'engines': engines, 'engine_order': ['claude', 'codex'],
            # 作り物のログの日付は固定なので、いつ試験を流しても期間に入るよう、初回の遡りを十分長くする
            'first_run_lookback_days': 36500,
            'protected_paths': [str(self.box.tmp / 'home' / '.claude'), str(self.box.tmp / 'home' / '.codex')],
        })
        self.box.save_config()
        self.box.install_logs('claude-code', 'codex')
        self.git('init', '-q')
        self.git('config', 'user.name', 'wikiskill-test')
        self.git('config', 'user.email', 'wikiskill-test' + '@' + 'example.invalid')
        self.git('config', 'core.autocrlf', 'false')
        self.box.commit_all('init')
        self.env = dict(os.environ, FAKE_ENGINE_LOG=str(self.engine_log), FAKE_ENGINE_DENY_WORD=DENY_WORDS[0])
        self.today = ''

    def git(self, *args: str) -> str:
        return self.box.git(*args)

    def batch(self, *args: str, **env: str) -> tuple[int, str]:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
             str(self.repo / 'batch' / 'run-weekly.ps1'), '-NoNotify', *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=dict(self.env, **env), check=False)
        # バッチが使った日付は、バッチが書いたログの名前から取る（試験の途中で日付が変わっても食い違わないように）
        logs = sorted((self.repo / 'logs').glob('weekly-????-??-??.log'))
        self.today = logs[-1].stem[len('weekly-'):] if logs else ''
        return proc.returncode, proc.stdout.decode('utf-8', 'replace')

    def calls(self) -> list[dict]:
        if not self.engine_log.is_file():
            return []
        return [json.loads(line) for line in read(self.engine_log).strip().split('\n')]

    def head(self) -> str:
        return self.git('log', '-1', '--format=%s').strip()

    def state(self) -> dict:
        path = self.box.raw / 'state.json'
        return json.loads(read(path)) if path.is_file() else {}

    def report(self) -> str:
        return read(self.repo / 'reports' / ('%s-weekly.md' % self.today))

    def assert_failed(self, code: int, out: str, message: str) -> None:
        """失敗として終わり、本体には失敗のレポートだけが入り、「どこまで読んだか」は進んでいない。"""
        self.assertEqual(code, 1, out)
        self.assertIn(message, out)
        self.assertEqual(self.head(), 'chore(wikiskill): weekly %s (failed)' % self.today)
        self.assertEqual(self.git('show', '--stat', '--format=', 'HEAD').count('|'), 1)
        self.assertFalse((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').exists())
        self.assertEqual(self.state(), {})
        self.assertEqual(self.box.dirty(), '')

    def test_successful_run_is_merged(self) -> None:
        code, out = self.batch('-Engine', 'claude')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), 'chore(wikiskill): weekly %s (engine=claude)' % self.today)
        self.assertEqual(self.box.dirty(), '')
        # 保守役 → 提案役の順に、作業ツリーの中で、無人実行の印を付けて起動している
        calls = self.calls()
        self.assertEqual([(c['engine'], c['role']) for c in calls], [('claude', 'maintainer'), ('claude', 'proposer')])
        for call in calls:
            self.assertTrue(call['cwd'].endswith('/.worktrees/weekly'))
            self.assertEqual(call['unattended'], '1')
            self.assertTrue(call['prompt_has_runtime_info'])
            self.assertFalse(call['prompt_has_switch_note'])
            args = call['args']
            self.assertEqual(args[:7], ['-p', '--model', 'fixture', '--effort', 'high', '--permission-mode', 'default'])
            for flag in ('--no-session-persistence', '--add-dir', '--allowedTools', '--disallowedTools', 'Bash(git:*)',
                         'Skill', 'Agent', 'WebFetch', 'WebSearch'):
                self.assertIn(flag, args)
            # 道具の許可は、読むだけの 4 本だけ（サブコマンドを絞らない許可は渡さない）
            allowed = args[args.index('--allowedTools') + 1:args.index('--disallowedTools')]
            self.assertEqual([a for a in allowed if a.startswith('Bash(')], TOOL_RULES)
            denied = args[args.index('--disallowedTools') + 1:]
            # scan の結果と状態（伏せていない名前を持つ）は読ませない。プロジェクトのスキルの置き場にも書かせない
            self.assertTrue(any(d.startswith('Read(//') and d.endswith('/repo/raw/scan/**)') for d in denied), denied)
            self.assertTrue(any(d.startswith('Read(//') and d.endswith('/repo/raw/state.json)') for d in denied))
            self.assertTrue(any(d.startswith('Edit(//') and d.endswith('/work/demo/.claude/skills/**)') for d in denied))
            # 無人の LLM と同じ形で道具を呼ぶと、読むだけのものだけが通る
            self.assertEqual(call['tool_exit_codes'], {'status': 0, 'scan': 2, 'guard': 2, 'status --repo': 2})
        # 取り込まれたもの
        report = self.report()
        self.assertIn('status: ok', report)
        self.assertIn('### 機械の検査（バッチが追記）', report)
        self.assertIn('提案 %s-claude-user-alpha-skill の検査（本物の置き場に対して）: OK' % self.today, report)
        self.assertNotIn('読めなかった host', report)
        self.assertTrue((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').is_file())
        self.assertTrue((self.repo / 'proposals' / ('%s-claude-user-alpha-skill.md' % self.today)).is_file())
        # 取り込みに成功したので、「どこまで読んだか」が host ごとに進む
        state = self.state()
        self.assertEqual(sorted(state['hosts']), ['claude-code', 'codex'])
        self.assertEqual(set(state['hosts'].values()), {state['scanned_until']})
        # 取り込んだのは、バッチのコミット 1 件だけ
        self.assertEqual(self.git('rev-list', '--count', 'HEAD').strip(), '2')
        # スキル本体は書き換えていない
        self.assertNotIn('先に確認する', read(self.box.claude_real / 'alpha-skill' / 'SKILL.md'))
        with mock.patch.dict(os.environ, {'WIKISKILL_RAW': ''}):
            self.assertEqual(self.box.ok('status')['counts']['proposals_pending'], 1)
            self.box.ok('lint')

    def test_existing_report_of_the_same_day_is_not_overwritten(self) -> None:
        # 同じ日の 2 回目（手で回したあとの定期実行など）は、前のレポートを残して時刻付きの別名に書く
        # 試験の途中で日付が変わっても食い違わないよう、今日と明日の両方に先のレポートを置く
        first = datetime.date.today()
        earlier = {}
        for date in (first, first + datetime.timedelta(days=1)):
            day = date.isoformat()
            earlier[day] = chr(10).join(['---', 'status: ok', 'engine: claude', 'run_id: 20000101-000000',
                                         'date: %s' % day, '---', '# 先の実行', ''])
            write(self.repo / 'reports' / ('%s-weekly.md' % day), earlier[day])
        self.box.commit_all('earlier report')
        code, out = self.batch('-Engine', 'claude')
        day = self.today
        self.assertEqual(code, 0, out)
        self.assertEqual(self.report(), earlier[day])
        others = sorted((self.repo / 'reports').glob('%s-weekly-*.md' % day))
        self.assertEqual(len(others), 1, [p.name for p in others])
        self.assertRegex(others[0].name, r'-weekly-\d{6}\.md$')
        text = read(others[0])
        self.assertIn('status: ok', text)
        self.assertIn('### 機械の検査（バッチが追記）', text)
        self.assertEqual(self.box.dirty(), '')

    def test_auto_falls_back_to_second_engine(self) -> None:
        code, out = self.batch('-Engine', 'auto', FAKE_ENGINE_MODE_CLAUDE='no-report')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), 'chore(wikiskill): weekly %s (engine=codex)' % self.today)
        calls = self.calls()
        self.assertEqual([(c['engine'], c['role']) for c in calls],
                         [('claude', 'maintainer'), ('codex', 'maintainer'), ('codex', 'proposer')])
        codex_args = calls[1]['args']
        self.assertEqual(codex_args[:6], ['exec', '-C', str(self.repo / '.worktrees' / 'weekly'), '-s', 'workspace-write', '--ephemeral'])
        self.assertIn('model_reasoning_effort=high', codex_args)
        self.assertEqual(codex_args[-1], '-')
        # 切り替えを記録する指示は、保守役にだけ付く（提案役が書くのは、提案・レポートの「提案」の節・質問だけ）
        self.assertEqual([c['prompt_has_switch_note'] for c in calls], [False, True, False])
        report = self.report()
        self.assertIn('engine: codex', report)
        self.assertIn('エンジンの切り替え: claude がレポートを書かずに終わった', report)
        self.assertIn('エンジンを切り替えた', read(self.repo / 'wiki' / 'log.md'))

    def test_single_engine_without_report_fails(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='no-report')
        self.assert_failed(code, out, 'レポートを書きませんでした')
        report = self.report()
        self.assertIn('status: failed', report)
        self.assertIn('今回の変更は取り込んでいません', report)
        self.assertEqual([c['engine'] for c in self.calls()], ['claude'])

    def test_change_outside_allowed_folders_fails(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='touch-tools')
        self.assert_failed(code, out, '許されていない場所が書き換えられています: tools/wikiskill.py')
        self.assertNotIn('無人実行が書いてはいけない', read(self.repo / 'tools' / 'wikiskill.py'))

    def test_commit_made_inside_the_worktree_fails(self) -> None:
        # 無人実行が作業ツリーでコミットし、そのあと wiki だけを未コミットで残した（git status には wiki しか出ない）
        for mode in ('commit-tools', 'commit'):
            with self.subTest(mode=mode):
                code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE=mode)
                self.assertEqual(code, 1, out)
                self.assertIn('作業ツリーの HEAD が動いています', out)
                self.assertNotIn('無人実行が書いてはいけない', read(self.repo / 'tools' / 'wikiskill.py'))
                self.assertFalse((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').exists())
                self.assertNotIn('engine made this commit', self.git('log', '--format=%s'))
                self.assertEqual(self.state(), {})
                self.assertEqual(self.box.dirty(), '')

    def test_skill_change_during_run_fails(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='touch-skill')
        self.assert_failed(code, out, 'スキルの置き場が実行の前後で変わっています')

    def test_private_text_is_reverted_before_merge(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='private')
        self.assertEqual(code, 0, out)
        self.assertNotIn(DENY_WORDS[0], read(self.repo / 'inbox' / 'questions.md'))
        self.assertNotIn(DENY_WORDS[0], out)
        self.assertIn('guard: 戻したファイル 1 件', self.report())

    def test_proposal_failing_against_the_real_skill_is_left_out(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='bad-proposal')
        self.assertEqual(code, 0, out)
        proposal = '%s-claude-user-alpha-skill' % self.today
        self.assertFalse((self.repo / 'proposals' / (proposal + '.md')).exists())
        self.assertIn('提案 %s の検査（本物の置き場に対して）: NG。この提案は取り込んでいません' % proposal, self.report())
        # ほかの成果（パターン）は取り込む
        self.assertTrue((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').is_file())
        self.assertEqual(self.box.dirty(), '')
        with mock.patch.dict(os.environ, {'WIKISKILL_RAW': ''}):
            self.assertEqual(self.box.ok('status')['counts']['proposals_pending'], 0)

    def test_unreadable_host_is_reported_and_not_advanced(self) -> None:
        # 読み取りが例外で止まる host（glob の書き方が正しくない notes）
        self.box.config['hosts']['memo'] = {'enabled': True, 'log': {
            'type': 'notes', 'root': str(self.box.notes), 'glob': '**bad'}}
        self.box.save_config()
        self.box.commit_all('add a host')
        code, out = self.batch('-Engine', 'claude')
        self.assertEqual(code, 0, out)
        self.assertIn('読めなかった host: memo', out)
        self.assertIn('読めなかった host: memo（この host の「どこまで読んだか」は進めていません', self.report())
        self.assertIn('通知（-NoNotify のため出さない）', out)
        self.assertRegex(out, r'通知（-NoNotify のため出さない）: .*読めなかった host: memo')
        state = self.state()
        self.assertEqual(state['hosts']['claude-code'], state['scanned_until'])
        self.assertLess(state['hosts']['memo'], state['scanned_until'])

    def test_failure_after_merge_says_so(self) -> None:
        code, out = self.batch('-Engine', 'claude', FAKE_ENGINE_MODE_CLAUDE='break-state')
        self.assertEqual(code, 1, out)
        self.assertIn('commit-state に失敗しました', out)
        # 変更は取り込み済み。失敗のレポートは、その上に別名で積まれる
        self.assertEqual(self.git('log', '--format=%s').strip().split('\n')[:2], [
            'chore(wikiskill): weekly %s (failed)' % self.today,
            'chore(wikiskill): weekly %s (engine=claude)' % self.today])
        self.assertTrue((self.repo / 'wiki' / 'patterns' / 'P-0001-skip-check.md').is_file())
        failed = [p for p in (self.repo / 'reports').glob('%s-weekly-*.md' % self.today)]
        self.assertEqual(len(failed), 1)
        text = read(failed[0])
        self.assertIn('今回の変更は取り込み済みです', text)
        self.assertNotIn('取り込んでいません', text)
        self.assertEqual(self.state(), {})
        with mock.patch.dict(os.environ, {'WIKISKILL_RAW': ''}):
            # 失敗のレポートのほうが新しい（同じ日の 2 件目）
            self.assertEqual(self.box.ok('status')['last_run']['status'], 'failed')

    def test_dirty_main_tree_fails_without_calling_engine(self) -> None:
        write(self.repo / 'README.md', '# sandbox\n未コミットの変更\n')
        code, out = self.batch('-Engine', 'claude')
        self.assertEqual(code, 1, out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.head(), 'chore(wikiskill): weekly %s (failed)' % self.today)
        self.assertEqual(self.box.dirty(), ' M README.md')

    def empty_logs(self) -> None:
        shutil.rmtree(self.box.claude_logs)
        shutil.rmtree(self.box.codex_logs)
        self.box.claude_logs.mkdir()
        self.box.codex_logs.mkdir()

    def test_nothing_to_do_writes_empty_report_without_engine(self) -> None:
        self.empty_logs()
        code, out = self.batch('-Engine', 'auto')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.head(), 'chore(wikiskill): weekly %s (empty)' % self.today)
        self.assertIn('status: empty', self.report())
        self.assertIn('## [%s] weekly | engine=none' % self.today, read(self.repo / 'wiki' / 'log.md'))
        self.assertEqual(self.box.dirty(), '')
        with mock.patch.dict(os.environ, {'WIKISKILL_RAW': ''}):
            self.box.ok('lint')

    def test_failed_report_commit_leaves_no_uncommitted_change(self) -> None:
        # コミットが通らないリポジトリ（pre-commit フックが失敗する）で、対象なしの週
        self.empty_logs()
        hook = Path(self.git('rev-parse', '--git-path', 'hooks').strip())
        hook = hook if hook.is_absolute() else self.repo / hook
        write(hook / 'pre-commit', '#!/bin/sh\nexit 1\n')
        before, log_before = self.head(), read(self.repo / 'wiki' / 'log.md')
        code, out = self.batch('-Engine', 'auto')
        self.assertEqual(code, 1, out)
        self.assertIn('レポートのコミットに失敗しました', out)
        # 本体に未コミットの変更を残さない（残すと、次回から「未コミットの変更があります」で失敗が続く）
        self.assertEqual(self.head(), before)
        self.assertEqual(self.box.dirty(), '')
        self.assertEqual(read(self.repo / 'wiki' / 'log.md'), log_before)
        self.assertEqual(list((self.repo / 'reports').glob('*.md')), [])

    def test_dry_run_calls_nothing_and_changes_nothing(self) -> None:
        before = self.head()
        for engine in ('claude', 'codex'):
            code, out = self.batch('-Engine', engine, '-DryRun')
            self.assertEqual(code, 0, out)
            self.assertIn('[dry-run]   maintainer : %s ' % engine, out)
            self.assertIn('[dry-run]   proposer : %s ' % engine, out)
        self.assertIn('codex exec -C ', out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.head(), before)
        self.assertEqual(self.box.dirty(), '')
        self.assertFalse((self.repo / '.worktrees').exists())
        self.assertEqual(self.state(), {})
        self.assertTrue((self.box.raw / 'scan').is_dir())  # scan と sample までは実際に行う

    def test_unreadable_denylist_stops_before_any_engine(self) -> None:
        self.box.denylist.unlink()
        code, out = self.batch('-Engine', 'claude')
        self.assertEqual(code, 1, out)
        self.assertIn('sample に失敗しました', out)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.box.raw / 'traces').exists())


if __name__ == '__main__':
    unittest.main()

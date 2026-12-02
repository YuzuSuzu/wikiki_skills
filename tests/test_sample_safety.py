# tests/test_sample_safety.py
"""抜粋まわりの差し戻し分: 禁止語の一覧が読めないとき、切れ目にかかるマスク、通知の行、
呼び直しの弱い手がかり、host ごとの枠、剪定の対象、host ごとの「どこまで読んだか」。"""
from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import DENY_WORDS, FAKE_EMAIL, Sandbox, episodes_of, read, write

from wikiskill.scan import _pick
from wikiskill.sources import REGISTRY


class SampleSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)

    def sample(self) -> dict:
        self.scan = self.box.scan()
        return self.box.ok('sample', '--run', self.scan['run_id'])

    def trace_of(self, result: dict, session: str) -> str:
        texts = [read(self.box.raw / t['file']) for s in result['skills'] for t in s['traces']]
        return next(t for t in texts if 'session: %s' % session in t)

    def test_unreadable_denylist_writes_no_trace(self) -> None:
        self.box.install_logs('claude-code')
        scan = self.box.scan()
        self.box.denylist.unlink()
        code, data = self.box.run('sample', '--run', scan['run_id'])
        self.assertEqual(code, 1, self.box.last_output)
        self.assertEqual((data['denylist_loaded'], data['traces']), (False, 0))
        self.assertFalse((self.box.raw / 'traces').exists())
        self.assertFalse((self.box.raw / 'skills').exists())
        # scan は止めないが、標準出力（バッチのログに残る）にスキル名は出さない
        summary = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00')
        self.assertEqual(summary['skills'], [])
        self.assertNotIn('alpha-skill', self.box.last_output)

    def test_secret_across_the_cut_point_leaves_no_fragment(self) -> None:
        # 2,000 字の切れ目に、禁止語とメールアドレスがちょうどかかる入力
        word, limit = DENY_WORDS[0], 2000
        self.box.add_claude_session('55555555-cut-word', [
            self.box.skill_load_record(self.box.claude_alias / 'alpha-skill'),
            self.box.typed_record('違う。' + 'あ' * (limit - 3 - 3) + word + ' のあと'),
        ])
        self.box.add_claude_session('66666666-cut-mail', [
            self.box.skill_load_record(self.box.claude_alias / 'alpha-skill'),
            self.box.typed_record('違う。' + 'い' * (limit - 3 - 8) + FAKE_EMAIL + ' のあと'),
        ])
        result = self.sample()
        for session in ('55555555', '66666666'):
            trace = self.trace_of(result, session)
            self.assertIn('USER: 違う。', trace)
            self.assertIn('字を省略', trace)
            for size in (2, 3, 4):
                self.assertNotIn(word[:size], trace)
            self.assertNotIn(FAKE_EMAIL.split('@')[0][:6], trace)

    def test_task_notifications_are_left_out_and_other_inputs_are_labelled(self) -> None:
        notification = {'type': 'user', 'promptSource': 'system', 'origin': {'kind': 'task-notification'},
                        'message': {'role': 'user', 'content': 'TASK-NOTIFICATION-MARKER 背景の作業が終わった'}}
        delegated = {'type': 'user', 'message': {'role': 'user', 'content': 'DELEGATED-PROMPT-MARKER この範囲を調べて'}}
        self.box.add_claude_session('77777777-inputs', [
            self.box.skill_load_record(self.box.claude_alias / 'alpha-skill'), notification, delegated,
            self.box.typed_record('違う、もう一度'),
        ])
        trace = self.trace_of(self.sample(), '77777777')
        self.assertNotIn('TASK-NOTIFICATION-MARKER', trace)
        self.assertIn('] INPUT: DELEGATED-PROMPT-MARKER', trace)
        self.assertIn('] USER: 違う、もう一度', trace)

    def test_reinvocation_across_another_skill_is_only_a_weak_signal(self) -> None:
        alpha, beta = self.box.claude_alias / 'alpha-skill', self.box.project_skills / 'beta-skill'
        done = {'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn',
                                                 'content': [{'type': 'text', 'text': '終わりました'}]}}
        self.box.add_claude_session('88888888-a-b-a', [
            self.box.skill_load_record(alpha), done, self.box.skill_load_record(beta), done,
            self.box.skill_load_record(alpha), done,
        ])
        scan = self.box.scan()
        first, _, last = sorted(scan['episodes'], key=lambda e: e['line_range'][0])
        self.assertEqual((first['skill'], last['skill']), ('alpha-skill', 'alpha-skill'))
        # 別のスキルをはさんだ呼び直しは、前のエピソードの弱い手がかりにとどめ、失敗の疑いにしない
        self.assertEqual((first['signals']['reinvoked'], first['signals']['reinvoked_later']), (0, 1))
        self.assertEqual(first['suspect'], 'success')
        self.assertEqual(last['signals']['reinvoked_later'], 0)
        self.assertEqual(scan['totals']['failure'], 0)

    def test_thin_episodes_are_picked_last(self) -> None:
        def episode(n: int, started: str, records: int, sub: bool = False) -> dict:
            return {'n': n, 'started_at': started, 'records': records, 'is_subagent': sub, 'evidence': 'skill_load'}
        picked = _pick([episode(1, '2026-11-30T05:00:00Z', 2), episode(2, '2026-11-30T01:00:00Z', 30),
                        episode(3, '2026-11-30T04:00:00Z', 1), episode(4, '2026-11-30T02:00:00Z', 12, sub=True)], 3)
        # 中身のある本体 → 中身のあるサブエージェント → 中身のほとんど無いもの（新しい順）
        self.assertEqual([e['n'] for e in picked], [2, 4, 1])
        self.box.install_logs('claude-code')
        records = {e['episode_id']: e['records'] for e in self.box.scan()['episodes']}
        self.assertGreater(max(records.values()), 5)
        self.assertEqual(min(records.values()), 2)

    def test_each_host_with_failures_keeps_one_slot(self) -> None:
        # claude-code 側に、失敗の疑いが多いスキルを 2 つ作る（alpha と beta）。枠は 2 つ
        self.box.install_logs('claude-code', 'codex')
        beta = self.box.project_skills / 'beta-skill'
        for name in ('91111111-beta-1', '92222222-beta-2', '93333333-beta-3'):
            self.box.add_claude_session(name, [self.box.skill_load_record(beta), self.box.typed_record('違う、やり直して')])
        self.box.config['max_skills_per_run'] = 2
        self.box.save_config()
        scan = self.box.scan()
        ranked = [(s['target'], s['failure']) for s in scan['skills'][:3]]
        self.assertEqual(ranked, [('project:demo:beta-skill', 3), ('claude-user:alpha-skill', 2),
                                  ('codex-user:alpha-skill', 2)])
        result = self.box.ok('sample', '--run', scan['run_id'])
        # 失敗の疑いの数だけなら beta と claude 側の alpha。codex にも失敗の疑いがあるので、最後の枠は codex のスキルにする
        self.assertEqual([s['target'] for s in result['skills']], ['project:demo:beta-skill', 'codex-user:alpha-skill'])
        hosts = {t['host'] for s in result['skills'] for t in s['traces']}
        self.assertEqual(hosts, {'claude-code', 'codex'})

    def test_host_slot_goes_to_a_proposable_skill_only(self) -> None:
        # codex の失敗の疑いが、観察だけのスキルにしか無いときは、枠を取らない（提案できるスキルが無い）
        self.box.install_logs('claude-code', 'codex')
        for letter in ('a', 'c', 'e', 'f'):
            for path in self.box.codex_logs.rglob('*00%s.jsonl' % letter):
                path.unlink()
        delta_log = next(self.box.codex_logs.rglob('*00b.jsonl'))
        write(delta_log, read(delta_log).replace('"usage_limit_exceeded"', '"other"').replace(
            'You have hit your usage limit.', 'boom').replace('"exit_code":0', '"exit_code":1'))
        os.utime(delta_log, (time.time() - 86400 * 3,) * 2)
        self.box.config.update({'max_skills_per_run': 1, 'first_run_lookback_days': 36500, 'tool_error_threshold': 1})
        self.box.save_config()
        summary = self.box.ok('scan', '--until', '2026-12-01T00:00:00')
        self.assertEqual(summary['hosts']['codex']['suspect']['failure'], 1)
        result = self.box.ok('sample', '--run', summary['run_id'])
        self.assertEqual([s['target'] for s in result['skills']], ['claude-user:alpha-skill'])

    def test_only_run_id_shaped_names_are_pruned(self) -> None:
        self.box.install_logs('claude-code')
        old = time.time() - 86400 * 200
        keep = [self.box.raw / 'skills' / 'my-precious-skill', self.box.raw / 'traces' / 'notes',
                self.box.raw / 'traces' / '2026-09-01', self.box.raw / 'skills' / '20260901']
        for folder in keep:
            write(folder / 'SKILL.md', 'x')
            os.utime(folder, (old, old))
        loose = write(self.box.raw / 'scan' / 'settings.json', '{}')
        other = write(self.box.raw / 'scan' / '20260901-000000.txt', 'x')
        os.utime(loose, (old, old))
        (self.box.raw / 'traces' / '20260901-000000').mkdir(parents=True)
        (self.box.raw / 'skills' / '20260901-000000-2').mkdir(parents=True)
        result = self.sample()
        self.assertEqual(sorted(result['removed']), ['skills/20260901-000000-2', 'traces/20260901-000000'])
        for path in keep + [loose, other]:
            self.assertTrue(path.exists(), path)


class HostPositionTest(unittest.TestCase):
    """「どこまで読んだか」を host ごとに持つ。読めなかった host は進めない。"""

    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('claude-code', 'codex')

    def state(self) -> dict:
        return json.loads(read(self.box.raw / 'state.json'))

    def test_failed_host_is_not_advanced(self) -> None:
        with mock.patch.object(REGISTRY['codex'], 'scan', side_effect=ValueError('形が変わった')):
            first = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-11-30T03:30:00')
        self.assertEqual([e['host'] for e in first['errors']], ['codex'])
        result = self.box.ok('commit-state', '--run', first['run_id'])
        self.assertEqual((result['advanced_hosts'], result['held_hosts']), (['claude-code'], ['codex']))
        self.assertEqual(self.state()['hosts'], {'claude-code': '2026-11-30T03:30:00Z', 'codex': '2026-11-01T00:00:00Z'})
        # 次の実行では、読めなかった host だけが同じ期間を読み直す
        second = self.box.ok('scan', '--until', '2026-12-01T00:00:00')
        self.assertEqual(second['hosts']['claude-code']['since'], '2026-11-30T03:30:00Z')
        self.assertEqual(second['hosts']['codex']['since'], '2026-11-01T00:00:00Z')
        self.assertEqual(second['since'], '2026-11-01T00:00:00Z')
        self.assertEqual(second['hosts']['claude-code']['episodes'], 0)
        self.assertEqual(second['hosts']['codex']['episodes'], 5)
        self.box.ok('commit-state', '--run', second['run_id'])
        self.assertEqual(set(self.state()['hosts'].values()), {'2026-12-01T00:00:00Z'})

    def test_old_state_without_host_positions_still_works(self) -> None:
        # v1 の最初の実行が書いた形（全体の位置だけ）
        write(self.box.raw / 'state.json', json.dumps({'version': 1, 'scanned_until': '2026-11-30T03:30:00Z'}))
        summary = self.box.ok('scan', '--until', '2026-12-01T00:00:00')
        self.assertEqual({h['since'] for h in summary['hosts'].values()}, {'2026-11-30T03:30:00Z'})
        self.assertEqual(summary['since_from'], 'state')
        self.assertEqual(len(episodes_of(json.loads(read(Path(summary['scan_file']))), host='codex')), 5)

    def test_host_added_later_starts_from_the_first_run_window(self) -> None:
        first = self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00')
        self.box.ok('commit-state', '--run', first['run_id'])
        self.box.install_logs('notes')
        self.box.config['hosts']['memo'] = {'enabled': True, 'log': {'type': 'notes', 'root': str(self.box.notes)}}
        self.box.config['first_run_lookback_days'] = 36500
        self.box.save_config()
        second = self.box.ok('scan')
        self.assertEqual(second['hosts']['memo']['since_from'], 'first_run')
        self.assertEqual(second['hosts']['claude-code']['since_from'], 'state')
        self.assertEqual(second['hosts']['memo']['episodes'], 2)


if __name__ == '__main__':
    unittest.main()

# tests/test_scan_claude_code.py
"""Claude Code のログの読み取り（作り物のログで確かめる）。"""
from __future__ import annotations

import unittest

from helpers import Sandbox, episodes_of

MAIN = '11111111'
SECOND = '22222222'


class ClaudeCodeScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('claude-code')
        self.scan = self.box.scan()

    def one(self, **conditions: object) -> dict:
        found = episodes_of(self.scan, **conditions)
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_skill_tool_invocation_is_detected(self) -> None:
        episode = self.one(session=MAIN, skill='alpha-skill', is_subagent=False)
        self.assertEqual(episode['host'], 'claude-code')
        self.assertEqual(episode['target'], 'claude-user:alpha-skill')
        self.assertEqual(episode['target_kind'], 'proposable')
        self.assertEqual(episode['project'], 'demo')
        self.assertEqual(episode['entrypoint'], 'cli')
        self.assertEqual(episode['evidence'], 'skill_load')
        # 置き場は別名の入口（~/.claude/skills 相当）ではなく、実体のフォルダで記録する
        self.assertEqual(episode['skill_path'], (self.box.claude_real / 'alpha-skill').as_posix())

    def test_slash_invocation_is_detected(self) -> None:
        episode = self.one(session=MAIN, skill='beta-skill')
        self.assertEqual(episode['target'], 'project:demo:beta-skill')
        self.assertEqual(episode['suspect'], 'success')
        self.assertEqual(sum(episode['signals'].values()), 0)

    def test_signals_are_counted_once_each(self) -> None:
        signals = self.one(session=MAIN, skill='alpha-skill', is_subagent=False)['signals']
        self.assertEqual(signals, {'user_rejected': 1, 'rule_denied': 1, 'tool_errors': 1, 'interrupts': 1,
                                   'correction_phrases': 1, 'reinvoked': 0, 'usage_limit': 0, 'command_failed': 0,
                                   'reinvoked_later': 0})

    def test_failure_suspect(self) -> None:
        self.assertEqual(self.one(session=MAIN, skill='alpha-skill', is_subagent=False)['suspect'], 'failure')

    def test_copy_rows_are_not_counted(self) -> None:
        # api-request-blob に同じ内容の写しがあっても、エピソードも手がかりも増えない
        self.assertEqual(len(episodes_of(self.scan, session=MAIN, is_subagent=False)), 2)
        self.assertEqual(self.scan['hosts']['claude-code']['episodes'], 5)

    def test_episode_ends_before_next_skill(self) -> None:
        alpha = self.one(session=MAIN, skill='alpha-skill', is_subagent=False)
        beta = self.one(session=MAIN, skill='beta-skill')
        self.assertLess(alpha['line_range'][1], beta['line_range'][0])
        self.assertLess(alpha['byte_range'][1], beta['byte_range'][1])

    def test_subagent_episode(self) -> None:
        episode = self.one(is_subagent=True)
        self.assertEqual(episode['session'], MAIN)
        self.assertEqual(episode['skill'], 'alpha-skill')
        self.assertEqual(episode['suspect'], 'success')
        self.assertIn('aabc123', episode['episode_id'])

    def test_reinvoked_in_same_session(self) -> None:
        episode = self.one(session=SECOND, skill='alpha-skill')
        self.assertEqual(episode['signals']['reinvoked'], 1)
        self.assertEqual(episode['suspect'], 'failure')

    def test_out_of_window_use_is_ignored(self) -> None:
        # 2 つ目のセッションの beta は期間より前の日付
        self.assertEqual(len(episodes_of(self.scan, skill='beta-skill')), 1)

    def test_plugin_skill_is_observe_only(self) -> None:
        episode = self.one(skill='gamma-skill')
        self.assertEqual(episode['target'], 'plugin:plug/1.0.0:gamma-skill')
        self.assertEqual(episode['target_kind'], 'observe_only')
        self.assertEqual(episode['signals']['tool_errors'], 1)
        # しきい値（試験の設定では 2）に届かないエラーは、失敗の疑いにしない
        self.assertEqual(episode['suspect'], 'unknown')

    def test_excluded_cwd_is_skipped(self) -> None:
        self.assertEqual(episodes_of(self.scan, session='33333333'), [])

    def test_summary_counts_by_host_and_skill(self) -> None:
        host = self.scan['hosts']['claude-code']
        self.assertEqual(host['suspect'], {'failure': 2, 'success': 2, 'unknown': 1})
        self.assertEqual(self.scan['totals']['episodes'], 5)
        first = self.scan['skills'][0]
        self.assertEqual((first['target'], first['failure'], first['episodes'], first['subagent']),
                         ('claude-user:alpha-skill', 2, 3, 1))

    def test_scan_does_not_touch_state(self) -> None:
        self.assertFalse((self.box.raw / 'state.json').exists())

    def test_window_after_all_logs_finds_nothing(self) -> None:
        summary = self.box.ok('scan', '--since', '2026-12-01', '--until', '2026-12-02')
        self.assertEqual(summary['totals']['episodes'], 0)


if __name__ == '__main__':
    unittest.main()

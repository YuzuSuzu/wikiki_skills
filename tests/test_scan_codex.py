# tests/test_scan_codex.py
"""Codex のログの読み取り（作り物のログで確かめる）。

fixtures の a〜d は旧形式（利用者の入力が event_msg / user_message）、e・f は 0.166.0 以降の形
（event_msg / item_completed の UserMessage）。
"""
from __future__ import annotations

import unittest

from helpers import Sandbox, read


class CodexScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('codex')
        self.scan = self.box.scan()

    def of(self, letter: str) -> dict:
        """fixture の 1 本（ファイル名の末尾の 1 文字で選ぶ）から出た、ただ 1 つのエピソード。"""
        found = [e for e in self.scan['episodes'] if e['source_file'].endswith('00%s.jsonl' % letter)]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_skill_md_read_is_detected(self) -> None:
        episode = self.of('a')
        self.assertEqual(episode['host'], 'codex')
        self.assertEqual(episode['evidence'], 'skill_read')
        self.assertEqual(episode['target'], 'codex-user:alpha-skill')
        self.assertEqual(episode['model'], 'fixture-codex-model')
        self.assertEqual(episode['entrypoint'], 'codex_exec')
        self.assertEqual(episode['project'], 'demo')

    def test_request_and_result_of_one_read_make_one_episode(self) -> None:
        # 同じ読み取りが custom_tool_call と CommandExecution の両方に出ても、1 件で、呼び直しにもしない
        self.assertEqual(self.of('a')['signals']['reinvoked'], 0)

    def test_failed_commands_are_counted(self) -> None:
        episode = self.of('a')
        self.assertEqual(episode['signals']['command_failed'], 2)
        self.assertEqual(episode['suspect'], 'failure')

    def test_read_under_agents_skills_is_detected(self) -> None:
        episode = self.of('b')
        self.assertEqual(episode['target'], 'agents-user:delta-skill')
        self.assertEqual(episode['target_kind'], 'observe_only')

    def test_usage_limit_is_counted_and_not_a_failure(self) -> None:
        episode = self.of('b')
        self.assertEqual(episode['signals']['usage_limit'], 1)
        self.assertEqual(episode['signals']['tool_errors'], 0)
        self.assertEqual(episode['suspect'], 'unknown')

    def test_mention_only_is_weak_evidence(self) -> None:
        episode = self.of('c')
        self.assertEqual(episode['evidence'], 'mention')
        # 名前だけのときは、その host の置き場（ログの隣の skills）のスキルを選ぶ
        self.assertEqual(episode['target'], 'codex-user:alpha-skill')
        self.assertEqual(episode['suspect'], 'success')

    def test_excluded_cwd_is_skipped(self) -> None:
        self.assertEqual([e for e in self.scan['episodes'] if e['source_file'].endswith('00d.jsonl')], [])
        self.assertEqual(len(self.scan['episodes']), 5)
        self.assertEqual(self.scan['hosts']['codex']['sessions'], 5)

    def test_zst_files_are_only_counted(self) -> None:
        host = self.scan['hosts']['codex']
        self.assertEqual(host['skipped_zst'], 1)
        self.assertEqual(host['zst_total'], 1)
        self.assertEqual(self.scan['totals']['skipped_zst'], 1)

    # ---- 0.166.0 以降の形（利用者の入力が item_completed / UserMessage）

    def test_new_form_user_message_is_read_as_user_input(self) -> None:
        episode = self.of('e')
        self.assertEqual(episode['evidence'], 'skill_read')
        self.assertEqual(episode['model'], 'fixture-codex-model-new')
        # エピソードが始まったあとの入力は 1 つ。旧形式の行が同じ文で続いていても、2 回には数えない
        self.assertEqual(episode['user_inputs'], 1)
        self.assertEqual(episode['signals']['correction_phrases'], 1)

    def test_new_form_reinvocation_after_user_input(self) -> None:
        episode = self.of('e')
        # 利用者の入力をはさんで同じスキルを読み直した
        self.assertEqual(episode['signals']['reinvoked'], 1)
        self.assertEqual(episode['suspect'], 'failure')

    def test_new_form_mention_is_picked_up(self) -> None:
        episode = self.of('f')
        self.assertEqual(episode['evidence'], 'mention')
        self.assertEqual(episode['target'], 'project:demo:beta-skill')

    def test_new_form_user_input_appears_in_trace_once(self) -> None:
        self.box.config['max_skills_per_run'] = 10
        self.box.save_config()
        result = self.box.ok('sample', '--run', self.scan['run_id'])
        entry = next(s for s in result['skills'] if s['target'] == 'codex-user:alpha-skill')
        name = next(t['file'] for t in entry['traces'] if t['episode_id'] == self.of('e')['episode_id'])
        trace = read(self.box.raw / name)
        self.assertEqual(trace.count('NEWFORM-SECOND-INPUT'), 1)
        self.assertIn('USER: 違う、NEWFORM-SECOND-INPUT', trace)
        self.assertNotIn('SKILL-BODY-MARKER', trace)
        # エピソードは SKILL.md を読んだ所から始まるので、その前の入力は入らない
        self.assertNotIn('NEWFORM-FIRST-INPUT', trace)


if __name__ == '__main__':
    unittest.main()

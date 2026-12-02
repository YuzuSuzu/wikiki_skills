# tests/test_config_hosts.py
"""設定（host の増減・置き場の解決・設定の誤り）。"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from helpers import LOG_MTIME, Sandbox, episodes_of, make_link, write

from wikiskill.sources import REGISTRY


class HostConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)

    def test_added_notes_host_yields_episodes(self) -> None:
        self.box.install_logs('notes')
        self.box.config['hosts']['memo'] = {'enabled': True, 'log': {
            'type': 'notes', 'root': str(self.box.notes), 'glob': '**/*.md'}}
        self.box.save_config()
        scan = self.box.scan()
        found = episodes_of(scan, host='memo')
        self.assertEqual(sorted(e['skill'] for e in found), ['alpha-skill', 'beta-skill'])
        self.assertTrue(all(e['suspect'] == 'unknown' and e['evidence'] == 'note' for e in found))
        self.assertEqual(scan['hosts']['memo']['unmatched_notes'], 1)
        self.assertEqual(scan['hosts']['memo']['episodes'], 2)

    def test_disabled_host_is_not_read(self) -> None:
        self.box.install_logs('codex')
        self.box.config['hosts']['codex']['enabled'] = False
        # 無効の host は、ログの場所が無くても止まらない
        self.box.config['hosts']['copilot'] = {'enabled': False, 'log': {
            'type': 'notes', 'root': str(self.box.tmp / 'no-such-folder')}}
        self.box.save_config()
        scan = self.box.scan()
        self.assertEqual(scan['episodes'], [])
        self.assertEqual(scan['hosts']['codex'], {'enabled': False, 'log_type': 'codex'})
        self.assertNotIn('sessions', scan['hosts']['copilot'])

    def test_unknown_log_type_stops_with_usage_error(self) -> None:
        self.box.config['hosts']['strange'] = {'enabled': True, 'log': {'type': 'mystery', 'root': str(self.box.notes)}}
        self.box.save_config()
        code, data = self.box.run('scan')
        self.assertEqual(code, 2)
        self.assertIn('hosts.strange.log.type', data['error'])

    def test_missing_root_of_enabled_host_stops(self) -> None:
        self.box.config['hosts']['codex']['log']['root'] = str(self.box.tmp / 'no-such-folder')
        self.box.save_config()
        code, data = self.box.run('lint')
        self.assertEqual(code, 2)
        self.assertIn('hosts.codex.log.root', data['error'])

    def test_duplicate_scope_stops(self) -> None:
        self.box.config['skill_roots'].append({'scope': 'codex-user', 'path': str(self.box.tmp), 'mode': 'observe_only'})
        self.box.save_config()
        code, data = self.box.run('status')
        self.assertEqual(code, 2)
        self.assertIn('skill_roots[4].scope', data['error'])

    def test_one_failing_host_does_not_stop_the_others(self) -> None:
        self.box.install_logs('claude-code', 'codex')
        with mock.patch.object(REGISTRY['codex'], 'scan', side_effect=OSError('読めない')):
            scan = self.box.scan()
        self.assertEqual([e['host'] for e in scan['errors']], ['codex'])
        self.assertIn('error', scan['hosts']['codex'])
        self.assertEqual(scan['hosts']['claude-code']['episodes'], 5)


class TargetResolutionTest(unittest.TestCase):
    def test_two_roots_linked_to_one_folder_are_one_target(self) -> None:
        box = Sandbox(self)
        # work/demo/.agents/skills を .claude/skills へのリンクにする（実体は 1 つ）
        agents = box.work / 'demo' / '.agents' / 'skills'
        agents.parent.mkdir(parents=True)
        self.assertTrue(make_link(agents, box.project_skills), 'フォルダへのリンクを作れませんでした')
        box.add_claude_session('via-claude', [box.skill_load_record(box.project_skills / 'beta-skill'),
                                              box.typed_record('続けて')])
        box.add_claude_session('via-agents', [box.skill_load_record(agents / 'beta-skill'),
                                              box.typed_record('続けて')])
        scan = box.scan()
        self.assertEqual({e['target'] for e in scan['episodes']}, {'project:demo:beta-skill'})
        self.assertEqual(len({e['skill_path'] for e in scan['episodes']}), 1)
        self.assertEqual(len(scan['episodes']), 2)
        roots = box.ok('skills-hash')['roots']
        self.assertEqual([r['scope'] for r in roots if r['scope'].startswith('project')], ['project:demo'])

    def test_linked_user_root_resolves_to_real_folder(self) -> None:
        box = Sandbox(self, link=True)
        self.assertTrue(box.linked, 'フォルダへのリンクを作れませんでした')
        box.config['skill_roots'][0]['aliases'] = []  # 別名を書かなくても、リンクをたどって同じ置き場になる
        box.save_config()
        box.install_logs('claude-code')
        scan = box.scan()
        targets = {e['target'] for e in episodes_of(scan, skill='alpha-skill')}
        self.assertEqual(targets, {'claude-user:alpha-skill'})

    def test_same_name_in_different_folders_are_two_targets(self) -> None:
        box = Sandbox(self)
        box.install_logs('claude-code', 'codex')
        scan = box.scan()
        alpha = {(e['target'], e['skill_path']) for e in episodes_of(scan, skill='alpha-skill')}
        self.assertEqual({t for t, _ in alpha}, {'claude-user:alpha-skill', 'codex-user:alpha-skill'})
        self.assertEqual(len({p for _, p in alpha}), 2)

    def test_marker_folder_is_observe_only(self) -> None:
        box = Sandbox(self)
        synced = box.claude_real / 'synced' / 'omega-skill'
        write(synced / 'SKILL.md', '---\nname: omega-skill\ndescription: o\n---\n')
        box.add_claude_session('synced-use', [box.skill_load_record(box.claude_alias / 'synced' / 'omega-skill')])
        episode = box.scan()['episodes'][0]
        self.assertEqual(episode['target'], 'claude-user:synced/omega-skill')
        self.assertEqual(episode['target_kind'], 'observe_only')

    def test_skills_hash_guarded_digest_ignores_harness_managed_folders(self) -> None:
        box = Sandbox(self)
        synced = write(box.claude_real / 'synced' / 'omega-skill' / 'SKILL.md', 'v1\n')
        first = box.ok('skills-hash')
        self.assertIn('claude-user/alpha-skill/SKILL.md', first['files'])
        self.assertIn('claude-user/synced/omega-skill/SKILL.md', first['files'])
        self.assertEqual(first['guarded_files'], len(first['files']) - 1)
        self.assertEqual(box.ok('skills-hash')['digest'], first['digest'])
        # synced など、ハーネス自身が書き換えるフォルダの変化は、比較用のハッシュに響かない
        write(synced, 'v2\n')
        second = box.ok('skills-hash')
        self.assertNotEqual(second['digest'], first['digest'])
        self.assertEqual(second['guarded_digest'], first['guarded_digest'])
        # 自作のスキルの変化は響く
        write(box.claude_real / 'alpha-skill' / 'SKILL.md', '書き換えた\n')
        third = box.ok('skills-hash')
        self.assertNotEqual(third['guarded_digest'], first['guarded_digest'])
        # 置き場にファイルが増えても響く
        write(box.codex_skills / 'new-skill' / 'SKILL.md', 'x\n')
        self.assertNotEqual(box.ok('skills-hash')['guarded_digest'], third['guarded_digest'])

    def test_codex_read_outside_the_roots_does_not_depend_on_host_order(self) -> None:
        # Codex が、置き場の外（プラグイン）の SKILL.md を読んだ。Codex は置き場のスキルだけを拾う決まり
        box = Sandbox(self)
        plugin_skill = box.plugin_skills / 'gamma-skill' / 'SKILL.md'
        lines = [
            {'timestamp': '2026-11-30T10:00:01.000Z', 'type': 'session_meta', 'payload': {
                'id': '019b0000-0000-7000-8000-0000000000aa', 'cwd': str(box.work / 'demo'), 'originator': 'codex_exec'}},
            {'timestamp': '2026-11-30T10:00:02.000Z', 'type': 'event_msg', 'payload': {
                'type': 'item_completed', 'item': {'type': 'CommandExecution', 'command': ['cat', str(plugin_skill)],
                                                   'status': 'completed', 'exit_code': 0}}},
            {'timestamp': '2026-11-30T10:00:03.000Z', 'type': 'event_msg', 'payload': {'type': 'task_complete', 'error': None}},
        ]
        path = write(box.codex_logs / '2026' / '11' / '30' / 'rollout-plugin-read.jsonl',
                     '\n'.join(json.dumps(line) for line in lines) + '\n')
        os.utime(path, (LOG_MTIME, LOG_MTIME))
        self.assertEqual(episodes_of(box.scan(), host='codex'), [])
        # Claude Code のログに同じプラグインの利用があっても（先に読まれて解決の結果が残っていても）、結果は同じ
        box.install_logs('claude-code')
        scan = box.scan()
        self.assertEqual(len(episodes_of(scan, host='claude-code', skill='gamma-skill')), 1)
        self.assertEqual(episodes_of(scan, host='codex'), [])


if __name__ == '__main__':
    unittest.main()

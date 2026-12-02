# tests/test_sample.py
"""抜粋（sample）: 置き場所、字数の上限、スキル本文が入らないこと、マスク、保持、commit-state。"""
from __future__ import annotations

import json
import unittest

from helpers import DENY_WORDS, FAKE_EMAIL, FAKE_KEY, FAKE_PHONE, Sandbox, read, write

from wikiskill.scan import _pick
from wikiskill.util import parse_frontmatter

FRONT_KEYS = ('episode_id', 'host', 'skill', 'target', 'skill_path', 'target_kind', 'project', 'session',
              'source_file', 'line_range', 'started_at', 'is_subagent', 'entrypoint', 'signals', 'suspect')


class SampleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.box.install_logs('claude-code', 'codex')

    def sample(self) -> dict:
        self.scan = self.box.scan()
        return self.box.ok('sample', '--run', self.scan['run_id'])

    def traces(self, result: dict, target: str) -> list[str]:
        entry = next(s for s in result['skills'] if s['target'] == target)
        return [read(self.box.raw / t['file']) for t in entry['traces']]

    def main_alpha_trace(self, result: dict) -> str:
        return next(t for t in self.traces(result, 'claude-user:alpha-skill') if 'session: 11111111' in t
                    and 'is_subagent: false' in t)

    def test_trace_location_and_frontmatter(self) -> None:
        result = self.sample()
        run = self.scan['run_id']
        files = sorted(p.relative_to(self.box.raw).as_posix() for p in (self.box.raw / 'traces' / run).rglob('*.md'))
        self.assertTrue(all(f.startswith('traces/%s/' % run) for f in files))
        self.assertTrue(any(f.startswith('traces/%s/claude-user/alpha-skill/claude-code-11111111-L' % run) for f in files))
        self.assertTrue(any('/codex-user/alpha-skill/codex-' in f for f in files))
        meta, body, _ = parse_frontmatter(self.main_alpha_trace(result))
        for key in FRONT_KEYS:
            self.assertIn(key, meta)
        self.assertEqual(meta['signals']['user_rejected'], 1)
        self.assertEqual(meta['suspect'], 'failure')
        self.assertIn('SKILL 読み込み: claude-user:alpha-skill', body)

    def test_what_goes_into_a_trace(self) -> None:
        trace = self.main_alpha_trace(self.sample())
        for expected in ('USER: 違う、そうじゃなくて', 'ASSISTANT: テストを実行します', 'TOOL Bash: pytest -q tests/',
                         'TOOL Edit: ', 'TOOL Read: ', 'TOOL_ERROR: Exit code 1', 'TOOL-ERROR-MARKER',
                         'DENIED(user-rejected)', 'DENIED(permission-rule)', 'INTERRUPTED', 'ARGUMENTS: ARG-HEAD'):
            self.assertIn(expected, trace)

    def test_what_stays_out_of_a_trace(self) -> None:
        result = self.sample()
        everything = '\n'.join(t for s in result['skills'] for t in self.traces(result, s['target']))
        for forbidden in ('SKILL-BODY-MARKER', 'THINKING-MARKER', 'SUCCESS-OUTPUT-MARKER', 'ARG-TAIL',
                          'ASSISTANT-TAIL-MARKER', 'ERROR-TAIL-MARKER', 'CODEX-SUCCESS-OUTPUT-MARKER'):
            self.assertNotIn(forbidden, everything)
        self.assertIn('CODEX-ERROR-MARKER', everything)

    def test_trace_is_cut_to_the_limit_keeping_head_and_tail(self) -> None:
        self.box.config['trace_max_chars'] = 1300
        self.box.save_config()
        result = self.sample()
        trace = self.main_alpha_trace(result)
        self.assertLessEqual(len(trace), 1300)
        self.assertIn('中略', trace)
        self.assertTrue(trace.startswith('---\nepisode_id: '))
        self.assertIn('DENIED(permission-rule)', trace)  # 末尾は残る
        for other in (t for s in result['skills'] for t in self.traces(result, s['target'])):
            self.assertLessEqual(len(other), 1300)

    def test_private_strings_are_masked(self) -> None:
        secret = 'メールは %s、電話は %s、キーは %s、通っているのは%s' % (FAKE_EMAIL, FAKE_PHONE, FAKE_KEY, DENY_WORDS[0])
        self.box.add_claude_session('44444444-mask', [
            self.box.skill_load_record(self.box.claude_alias / 'alpha-skill'),
            self.box.typed_record('違う。' + secret),
        ])
        result = self.sample()
        trace = next(t for t in self.traces(result, 'claude-user:alpha-skill') if 'session: 44444444' in t)
        self.assertIn('[伏せ字]', trace)
        for value in (FAKE_EMAIL, FAKE_PHONE, FAKE_KEY, DENY_WORDS[0]):
            self.assertNotIn(value, trace)
        self.assertTrue(result['denylist_loaded'])

    def test_skill_body_is_copied_for_the_unattended_run(self) -> None:
        result = self.sample()
        entry = next(s for s in result['skills'] if s['target'] == 'claude-user:alpha-skill')
        copy = self.box.raw / entry['skill_copy'] / 'SKILL.md'
        self.assertEqual(read(copy), read(self.box.claude_real / 'alpha-skill' / 'SKILL.md'))
        manifest = json.loads(read(self.box.raw / 'traces' / self.scan['run_id'] / 'manifest.json'))
        self.assertEqual(manifest['run_id'], self.scan['run_id'])
        summary = json.loads(read(self.box.raw / 'traces' / self.scan['run_id'] / 'summary.json'))
        self.assertNotIn('episodes', summary)
        self.assertIn('claude-code', summary['hosts'])

    def test_skills_are_limited_and_ordered_by_failures(self) -> None:
        self.box.config['max_skills_per_run'] = 2
        self.box.save_config()
        result = self.sample()
        self.assertEqual([s['target'] for s in result['skills']], ['claude-user:alpha-skill', 'codex-user:alpha-skill'])

    def test_main_session_is_preferred_over_subagent(self) -> None:
        episodes = [
            {'started_at': '2026-11-30T03:00:00Z', 'is_subagent': True, 'evidence': 'skill_load', 'n': 1},
            {'started_at': '2026-11-30T01:00:00Z', 'is_subagent': False, 'evidence': 'skill_load', 'n': 2},
            {'started_at': '2026-11-30T02:00:00Z', 'is_subagent': False, 'evidence': 'skill_load', 'n': 3},
            {'started_at': '2026-11-30T04:00:00Z', 'is_subagent': False, 'evidence': 'mention', 'n': 4},
        ]
        self.assertEqual([e['n'] for e in _pick(episodes, 3)], [3, 2, 4])

    def test_old_raw_folders_are_removed(self) -> None:
        for folder in ('traces', 'skills'):
            (self.box.raw / folder / '20260901-000000').mkdir(parents=True)
            (self.box.raw / folder / '20261120-000000').mkdir(parents=True)
        (self.box.raw / 'scan').mkdir(parents=True, exist_ok=True)
        (self.box.raw / 'scan' / '20260901-000000.json').write_text('{}', encoding='utf-8')
        result = self.sample()
        self.assertEqual(sorted(result['removed']),
                         ['scan/20260901-000000.json', 'skills/20260901-000000', 'traces/20260901-000000'])
        self.assertTrue((self.box.raw / 'traces' / '20261120-000000').is_dir())

    def test_commit_state_moves_the_window(self) -> None:
        scan = self.box.scan()
        self.assertEqual(scan['since_from'], 'argument')
        self.box.ok('commit-state', '--run', scan['run_id'])
        state = json.loads(read(self.box.raw / 'state.json'))
        self.assertEqual(state['scanned_until'], '2026-12-01T00:00:00Z')
        again = self.box.ok('scan')
        self.assertEqual((again['since_from'], again['since']), ('state', '2026-12-01T00:00:00Z'))
        self.assertEqual(again['totals']['episodes'], 0)

    def test_commit_state_needs_an_existing_run(self) -> None:
        code, _ = self.box.run('commit-state', '--run', 'no-such-run')
        self.assertEqual(code, 2)

    def test_notes_get_their_own_slots(self) -> None:
        self.box.install_logs('notes')
        self.box.config['hosts']['memo'] = {'enabled': True, 'log': {'type': 'notes', 'root': str(self.box.notes)}}
        self.box.save_config()
        result = self.sample()
        notes = [t for t in self.traces(result, 'claude-user:alpha-skill') if 'evidence: note' in t]
        self.assertEqual(len(notes), 1)
        self.assertIn('NOTE-MARKER-ONE', notes[0])

    def test_skill_whose_name_hits_the_denylist_is_hidden_everywhere(self) -> None:
        # プロジェクト名（= scope の一部）が禁止語のとき。抜粋の中身にも、置くフォルダの名前にも出さない
        write(self.box.denylist, 'demo\n')
        result = self.sample()
        entry = next(s for s in result['skills'] if s['target'].endswith(':beta-skill'))
        self.assertEqual((entry['target'], entry['mode'], entry['name_hidden']),
                         ('project:[伏せ字]:beta-skill', 'observe_only', True))
        run_dir = self.box.raw / 'traces' / self.scan['run_id']
        files = [p for p in run_dir.rglob('*') if p.is_file()]
        self.assertGreater(len(files), 4)
        for path in files:
            self.assertNotIn('demo', path.relative_to(self.box.raw).as_posix())
            self.assertNotIn('demo', read(path), path.name)
        copies = [p for p in (self.box.raw / 'skills' / self.scan['run_id']).rglob('*') if p.is_file()]
        self.assertGreater(len(copies), 0)
        for path in copies:
            self.assertNotIn('demo', path.relative_to(self.box.raw).as_posix())
            self.assertNotIn('beta-skill', read(path), path.name)
        # 名前を伏せたスキルは、本文にも名前が出るので写しを作らない
        self.assertEqual((entry['skill_copy'], entry['copied_files']), (None, 0))
        self.assertEqual(len(entry['traces']), 2)
        self.assertTrue((self.box.raw / entry['traces'][0]['file']).is_file())
        # scan と sample の標準出力（バッチのログに残る）にも出さない
        self.assertNotIn('demo', self.box.last_output.replace(self.box.tmp.as_posix(), ''))
        self.box.ok('scan', '--since', '2026-11-01', '--until', '2026-12-01T00:00:00')
        self.assertNotIn('demo', self.box.last_output)
        self.assertIn('project:[伏せ字]:beta-skill', self.box.last_output)


if __name__ == '__main__':
    unittest.main()

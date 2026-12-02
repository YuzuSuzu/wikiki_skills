# tests/test_lint.py
"""lint: 書式どおりなら通り、違反はそれぞれ検出する。"""
from __future__ import annotations

import unittest
from pathlib import Path

from helpers import GOOD_EDIT, Sandbox, add_pattern, add_proposal, read, write


class LintTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(self)
        self.repo = self.box.repo
        self.pattern = add_pattern(self.box)
        write(self.repo / 'wiki' / 'log.md', '# 週次の記録\n\n## [2026-12-02] weekly | engine=claude\n'
              '- 抜粋 8 件を読んだ\n- P-0001 を作った\n- 提案 1 件\n')
        self.proposal = self.repo / 'proposals' / ('%s.md' % add_proposal(self.box, GOOD_EDIT))
        write(self.repo / 'inbox' / 'corrections.md', '# 事故報告\n'
              '- [ ] 2026-12-02 | claude-code | claude-user:alpha-skill | bad | 確認を飛ばした | session=-\n'
              '- [x] 2026-12-01 | codex | codex-user:alpha-skill | good | 1 回で終わった | session=019b0000 → P-0001\n')
        write(self.repo / 'inbox' / 'questions.md', '# 質問\n'
              '- [ ] Q-0001 | 2026-12-02 | この中断は意図したものですか | 根拠: 11111111-L3\n'
              '- [x] Q-0002 | 2026-12-01 | 再実行は失敗のためですか | 根拠: 22222222-L2\n'
              '  - 回答 2026-12-02: はい\n')
        write(self.repo / 'reports' / '2026-12-02-weekly.md',
              '---\nstatus: ok\nengine: claude\nrun_id: 20261202-133000\n---\n# 週次\n')

    def codes(self) -> set[str]:
        code, data = self.box.run('lint')
        self.assertEqual(code, 0 if data['ok'] else 1)
        return {e['code'] for e in data['errors']}

    def edit(self, path: Path, old: str, new: str) -> None:
        text = read(path)
        self.assertIn(old, text)
        write(path, text.replace(old, new, 1))

    def test_valid_wiki_passes(self) -> None:
        data = self.box.ok('lint')
        self.assertEqual(data['counts'], {'patterns': 1, 'archived': 0, 'proposals': 1})

    def test_pattern_missing_frontmatter_key(self) -> None:
        self.edit(self.pattern, 'kind: failure\n', '')
        self.assertEqual(self.codes(), {'frontmatter-key', 'pattern-kind'})

    def test_pattern_bad_status_and_kind(self) -> None:
        self.edit(self.pattern, 'status: active', 'status: open')
        self.assertEqual(self.codes(), {'pattern-status'})

    def test_pattern_id_must_match_filename(self) -> None:
        self.edit(self.pattern, 'id: P-0001', 'id: P-0009')
        self.assertEqual(self.codes(), {'pattern-id'})

    def test_pattern_filename(self) -> None:
        self.pattern.rename(self.pattern.with_name('P-0001-確認.md'))
        self.assertIn('pattern-filename', self.codes())

    def test_pattern_sections(self) -> None:
        self.edit(self.pattern, '## 根本原因', '## 原因')
        self.assertEqual(self.codes(), {'pattern-sections'})

    def test_pattern_too_short_and_too_long(self) -> None:
        self.edit(self.pattern, '確認の段が箇条書きの末尾にあり、読み落としやすい。\n', '')
        self.edit(self.pattern, '確認の段が任意に読める書き方になっている。\n', '')
        self.edit(self.pattern, 'いつ確認するかが書かれていない。\n', '')
        self.assertEqual(self.codes(), {'pattern-length'})
        self.edit(self.pattern, '## 対処\n', '## 対処\n' + '長い説明の行。\n' * 25)
        self.assertEqual(self.codes(), {'pattern-length'})

    def test_evidence_format_and_count(self) -> None:
        self.edit(self.pattern, '- 2026-11-28 | claude-code | demo | 11111110 | ', '- 11/28 claude-code ')
        self.assertEqual(self.codes(), {'evidence-format', 'evidence-count'})

    def test_evidence_host_must_be_known_and_listed(self) -> None:
        self.edit(self.pattern, '- 2026-11-28 | claude-code |', '- 2026-11-28 | codex |')
        self.assertEqual(self.codes(), {'evidence-host'})
        self.edit(self.pattern, '- 2026-11-28 | codex |', '- 2026-11-28 | hermes |')
        self.assertEqual(self.codes(), {'unknown-host'})

    def test_pattern_targets_format(self) -> None:
        self.edit(self.pattern, 'targets: ["claude-user:alpha-skill"]', 'targets: ["alpha-skill"]')
        self.assertEqual(self.codes(), {'pattern-targets'})

    def test_nested_lists_are_reported_not_crashed_on(self) -> None:
        # 形の崩れた frontmatter でも、例外で落ちずに違反として返す（無人の LLM が指摘を読んで直せるように）
        self.edit(self.pattern, 'hosts: ["claude-code"]', 'hosts: [["claude-code"]]')
        self.edit(self.pattern, 'targets: ["claude-user:alpha-skill"]', 'targets: [["claude-user:alpha-skill"]]')
        self.edit(self.proposal, 'hosts: ["claude-code"]', 'hosts: [{"a": 1}]')
        self.edit(self.proposal, 'patterns: [P-0001]', 'patterns: [[1]]')
        self.assertEqual(self.codes(), {'pattern-hosts', 'pattern-targets', 'evidence-host', 'proposal-hosts',
                                        'proposal-patterns'})

    def test_date_order(self) -> None:
        self.edit(self.pattern, 'first_seen: 2026-11-28', 'first_seen: 2026-12-05')
        self.assertEqual(self.codes(), {'date-order'})

    def test_index_missing_entry(self) -> None:
        write(self.repo / 'wiki' / 'index.md', '# パターンの目録\n')
        self.assertEqual(self.codes(), {'index-missing'})

    def test_index_extra_entry_and_format(self) -> None:
        index = self.repo / 'wiki' / 'index.md'
        write(index, read(index) + '- [P-0002 無いもの](patterns/P-0002-none.md) — 無い （codex）\n- P-0003 形が違う\n')
        self.assertEqual(self.codes(), {'index-extra', 'index-format', 'broken-link'})

    def test_broken_link_in_pattern(self) -> None:
        self.edit(self.pattern, '確認の段を手順の先頭に移し、必須と書く。', '[関連](P-0404-none.md) を参照。')
        self.assertEqual(self.codes(), {'broken-link'})

    def test_duplicate_pattern_id(self) -> None:
        write(self.repo / 'wiki' / 'archive' / 'P-0001-old.md', read(self.pattern))
        self.assertEqual(self.codes(), {'pattern-duplicate'})

    def test_log_heading_and_length(self) -> None:
        log = self.repo / 'wiki' / 'log.md'
        self.edit(log, '- 提案 1 件\n', '')
        self.assertEqual(self.codes(), {'log-length'})
        write(log, read(log) + '\n## 2026-12-09 weekly\n- a\n- b\n- c\n')
        self.assertEqual(self.codes(), {'log-length', 'log-heading'})

    def test_skill_impact_heading(self) -> None:
        write(self.repo / 'wiki' / 'skill-impact.md', '# 台帳\n\n## 手で書いた見出し\n')
        self.assertEqual(self.codes(), {'impact-heading'})

    def test_proposal_frontmatter(self) -> None:
        self.edit(self.proposal, 'status: pending', 'status: maybe')
        self.edit(self.proposal, 'engine: claude\n', '')
        self.assertEqual(self.codes(), {'proposal-status', 'frontmatter-key', 'proposal-engine'})

    def test_proposal_id_and_patterns(self) -> None:
        self.edit(self.proposal, 'id: 2026-12-02-claude-user-alpha-skill', 'id: other')
        self.edit(self.proposal, 'patterns: [P-0001]', 'patterns: [P-0777]')
        self.assertEqual(self.codes(), {'proposal-id', 'proposal-patterns'})

    def test_proposal_sections_and_change_block(self) -> None:
        self.edit(self.proposal, '```json', '```')
        self.assertEqual(self.codes(), {'proposal-change'})
        self.edit(self.proposal, '## 期待する効果', '## 効果')
        self.assertEqual(self.codes(), {'proposal-sections'})

    def test_proposal_edit_needs_target(self) -> None:
        self.edit(self.proposal, '"target": "1. テストを実行する",', '')
        self.assertEqual(self.codes(), {'proposal-edit'})

    def test_correction_format(self) -> None:
        self.edit(self.repo / 'inbox' / 'corrections.md', '| bad |', '| so-so |')
        self.assertEqual(self.codes(), {'correction-format'})

    def test_correction_unknown_host(self) -> None:
        self.edit(self.repo / 'inbox' / 'corrections.md', '| claude-code |', '| hermes |')
        self.assertEqual(self.codes(), {'unknown-host'})

    def test_question_format_duplicate_and_answer(self) -> None:
        questions = self.repo / 'inbox' / 'questions.md'
        self.edit(questions, '  - 回答 2026-12-02: はい\n', '')
        self.assertEqual(self.codes(), {'question-answer'})
        write(questions, read(questions) + '- [ ] Q-0001 | 2026-12-02 | 同じ番号 | 根拠: x\n- [ ] 番号が無い質問\n')
        self.assertEqual(self.codes(), {'question-answer', 'question-duplicate', 'question-format'})

    def test_report_frontmatter(self) -> None:
        self.edit(self.repo / 'reports' / '2026-12-02-weekly.md', 'status: ok', 'status: done')
        self.edit(self.repo / 'reports' / '2026-12-02-weekly.md', 'run_id: 20261202-133000\n', '')
        self.assertEqual(self.codes(), {'report-status', 'frontmatter-key'})

    def test_missing_required_file(self) -> None:
        (self.repo / 'inbox' / 'questions.md').unlink()
        self.assertEqual(self.codes(), {'missing-file'})

    def test_errors_carry_file_and_message(self) -> None:
        self.edit(self.pattern, 'status: active', 'status: open')
        _, data = self.box.run('lint')
        self.assertEqual(data['errors'][0]['file'], 'wiki/patterns/P-0001-skip-check.md')
        self.assertTrue(data['errors'][0]['message'])


if __name__ == '__main__':
    unittest.main()

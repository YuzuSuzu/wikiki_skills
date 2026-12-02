# tests/helpers.py
"""試験の共通の道具。一時フォルダに、スキルの置き場・作り物のログ・設定・リポジトリを組み立てる。

本物のログ・本物の置き場・本物の禁止語の一覧には触れない。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
sys.path.insert(0, str(ROOT / 'tools'))

from wikiskill import cli  # noqa: E402

TODAY = '2026-12-02'
SINCE = '2026-11-01'
UNTIL = '2026-12-01T00:00:00'
LOG_MTIME = 1796040000  # 2026-11-30 ごろ（試験の期間の中）
DENY_WORDS = ['ひみつ学園', 'PRIVATE-WORD-XYZ']
# 検査に当たる形の文字列は、試験のファイル自身が privacy に当たらないよう、実行時に組み立てる
FAKE_EMAIL = 'taro.fixture' + '@' + 'example.invalid'
FAKE_PHONE = '090' + '-1234-' + '5678'
FAKE_KEY = 'sk-' + 'Ab12Cd34' * 4

ALPHA_SKILL = '''---
name: alpha-skill
description: 試験用のスキル（claude 側）
---
# Alpha

## 手順
1. テストを実行する
2. 結果を報告する
- 確認する
- 確認する
'''


def _on_rm_error(func: Any, path: str, _exc: Any) -> None:
    """読み取り専用のファイル（.git の中など）を消せるようにする。"""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def make_link(link: Path, target: Path) -> bool:
    """フォルダへのリンクを作る。シンボリックリンクが作れなければジャンクションを試す。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return True
    except (ImportError, OSError, AttributeError):
        return False


def write(path: Path, text: str) -> Path:
    """UTF-8・LF で書く。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(text)
    return path


def read(path: Path) -> str:
    """UTF-8 で読む。"""
    return path.read_text(encoding='utf-8')


class Sandbox:
    """試験 1 つ分の作業場。"""

    def __init__(self, test: unittest.TestCase, git: bool = False, link: bool = False) -> None:
        """一時フォルダに、置き場・設定・リポジトリを作る。"""
        self.test = test
        self.tmp = Path(tempfile.mkdtemp(prefix='wikiskill-test-')).resolve()
        test.addCleanup(shutil.rmtree, self.tmp, False, _on_rm_error)
        # 試験の外の環境（本物の禁止語の一覧の場所など）を持ち込まない
        env = {k: v for k, v in os.environ.items()
               if k not in ('WIKI_PRIVATE_DIR', 'WIKISKILL_RAW', 'WIKISKILL_UNATTENDED', 'LOG_RETENTION_DAYS')}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        test.addCleanup(patcher.stop)

        home = self.tmp / 'home'
        self.claude_real = home / '.claude-real' / 'skills'
        self.claude_alias = home / '.claude' / 'skills'
        self.claude_logs = home / '.claude' / 'projects'
        self.codex_skills = home / '.codex' / 'skills'
        self.codex_logs = home / '.codex' / 'sessions'
        self.agents_skills = home / '.agents' / 'skills'
        self.plugin_skills = home / '.claude' / 'plugins' / 'cache' / 'mk' / 'plug' / '1.0.0' / 'skills'
        self.work = self.tmp / 'work'
        self.project_skills = self.work / 'demo' / '.claude' / 'skills'
        self.notes = self.tmp / 'notes'
        self.excluded = self.tmp / 'excluded'
        self.repo = self.tmp / 'repo'
        self.raw = self.repo / 'raw'
        self.denylist = self.tmp / 'private' / 'denylist.txt'
        self.config_path = self.repo / 'config' / 'wikiskill.json'

        write(self.claude_real / 'alpha-skill' / 'SKILL.md', ALPHA_SKILL)
        write(self.codex_skills / 'alpha-skill' / 'SKILL.md',
              '---\nname: alpha-skill\ndescription: 試験用のスキル（codex 側。中身は別）\n---\n# Alpha for codex\n')
        write(self.agents_skills / 'delta-skill' / 'SKILL.md', '---\nname: delta-skill\ndescription: d\n---\n# Delta\n')
        write(self.plugin_skills / 'gamma-skill' / 'SKILL.md', '---\nname: gamma-skill\ndescription: g\n---\n# Gamma\n')
        write(self.project_skills / 'beta-skill' / 'SKILL.md', '---\nname: beta-skill\ndescription: b\n---\n# Beta\n')
        for folder in (self.claude_logs, self.codex_logs, self.notes, self.excluded):
            folder.mkdir(parents=True, exist_ok=True)
        self.linked = make_link(self.claude_alias, self.claude_real) if link else False
        write(self.denylist, '﻿# 作り物の禁止語\n' + '\n'.join(DENY_WORDS) + '\n')
        self._init_repo()
        self.config: dict[str, Any] = self.default_config()
        self.save_config()
        if git:
            self.git('init', '-q')
            self.git('config', 'user.name', 'wikiskill-test')
            self.git('config', 'user.email', 'wikiskill-test' + '@' + 'example.invalid')
            self.git('config', 'core.autocrlf', 'false')
            self.commit_all('init')

    # ------------------------------------------------------------ 組み立て

    def _init_repo(self) -> None:
        """Wiki の空の骨組みを置く。"""
        write(self.repo / '.gitignore', 'raw/\nsnapshots/\nlogs/\n__pycache__/\n')
        write(self.repo / 'README.md', '# sandbox\n')
        write(self.repo / 'wiki' / 'index.md', '# パターンの目録\n')
        write(self.repo / 'wiki' / 'log.md', '# 週次の記録\n')
        write(self.repo / 'wiki' / 'skill-impact.md', '# スキル変更の台帳\n')
        write(self.repo / 'wiki' / 'patterns' / '.gitkeep', '')
        write(self.repo / 'wiki' / 'archive' / '.gitkeep', '')
        write(self.repo / 'inbox' / 'corrections.md', '# 事故報告・満足度\n')
        write(self.repo / 'inbox' / 'questions.md', '# あなたへの質問\n')
        write(self.repo / 'proposals' / '.gitkeep', '')
        write(self.repo / 'reports' / '.gitkeep', '')

    def default_config(self) -> dict[str, Any]:
        """作業場のパスを指す設定。"""
        return {
            'hosts': {
                'claude-code': {'enabled': True, 'log': {'type': 'claude-code', 'root': str(self.claude_logs)}},
                'codex': {'enabled': True, 'log': {'type': 'codex', 'root': str(self.codex_logs)}},
            },
            'skill_roots': [
                {'scope': 'claude-user', 'path': str(self.claude_real), 'mode': 'proposable',
                 'aliases': [str(self.claude_alias)]},
                {'scope': 'codex-user', 'path': str(self.codex_skills), 'mode': 'proposable'},
                {'scope': 'agents-user', 'path': str(self.agents_skills), 'mode': 'observe_only'},
                {'scope': 'project', 'glob': [str(self.work / '*' / '.claude' / 'skills'),
                                              str(self.work / '*' / '.agents' / 'skills')], 'mode': 'proposable'},
            ],
            'exclude_cwds': [str(self.excluded)],
            'denylist_path': str(self.denylist),
            'tool_error_threshold': 2,
            'correction_phrases': ['違う', 'そうじゃなくて', 'wrong'],
        }

    def save_config(self) -> None:
        """設定を書き出す。"""
        write(self.config_path, json.dumps(self.config, ensure_ascii=False, indent=2))

    def install_logs(self, *kinds: str) -> None:
        """作り物のログを、プレースホルダをこの作業場のパスに置き換えて置く。"""
        dests = {'claude-code': self.claude_logs, 'codex': self.codex_logs, 'notes': self.notes}
        values = {
            'CLAUDE_ALIAS': str(self.claude_alias), 'CODEX_SKILLS': str(self.codex_skills),
            'AGENTS_SKILLS_FWD': self.agents_skills.as_posix(), 'PROJECT_SKILLS': str(self.project_skills),
            'PLUGIN_SKILLS': str(self.plugin_skills), 'WORK': str(self.work), 'EXCLUDED': str(self.excluded),
            'SEP': os.sep,
        }
        for kind in kinds or tuple(dests):
            for source in sorted((FIXTURES / kind).rglob('*')):
                if not source.is_file():
                    continue
                dest = dests[kind] / source.relative_to(FIXTURES / kind)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if source.suffix in ('.jsonl', '.md'):
                    text = read(source)
                    for name, value in values.items():
                        once = json.dumps(value)[1:-1]
                        text = text.replace('{{%s|2}}' % name, json.dumps(once)[1:-1]).replace('{{%s}}' % name, once)
                    write(dest, text)
                else:
                    shutil.copyfile(source, dest)
                os.utime(dest, (LOG_MTIME, LOG_MTIME))

    def add_claude_session(self, name: str, records: list[dict[str, Any]]) -> Path:
        """Claude Code の形のログを 1 つ足す（マスクの試験など、実行時に中身を組み立てるもの）。"""
        path = self.claude_logs / 'C--work-extra' / ('%s.jsonl' % name)
        lines = []
        for index, record in enumerate(records, 1):
            base = {'uuid': 'x-%d' % index, 'timestamp': '2026-11-29T10:00:%02d.000Z' % index, 'sessionId': name,
                    'cwd': str(self.work / 'demo'), 'entrypoint': 'cli', 'isSidechain': False}
            base.update(record)
            lines.append(json.dumps(base, ensure_ascii=False, separators=(',', ':')))
        write(path, '\n'.join(lines) + '\n')
        os.utime(path, (LOG_MTIME, LOG_MTIME))
        return path

    def skill_load_record(self, skill_dir: Path, body: str = '# body') -> dict[str, Any]:
        """スキルの本文が流し込まれた行（Claude Code の形）。"""
        return {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': [
            {'type': 'text', 'text': 'Base directory for this skill: %s\n\n%s' % (skill_dir, body)}]}}

    @staticmethod
    def typed_record(text: str) -> dict[str, Any]:
        """利用者が打った入力の行（Claude Code の形）。"""
        return {'type': 'user', 'promptSource': 'typed', 'origin': {'kind': 'human'},
                'message': {'role': 'user', 'content': text}}

    # ------------------------------------------------------------ 実行

    def run(self, *argv: str, today: str = TODAY) -> tuple[int, Any]:
        """道具を同じプロセスで実行し、(終了コード, 出力の JSON) を返す。"""
        out = io.StringIO()
        args = [*argv, '--repo', str(self.repo), '--raw', str(self.raw), '--config', str(self.config_path),
                '--today', today]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = cli.main(args)
            except SystemExit as exc:  # argparse の使い方の誤り
                code = int(exc.code or 0)
        text = out.getvalue().strip()
        self.last_output = text
        return code, (json.loads(text) if text else None)

    def ok(self, *argv: str, today: str = TODAY) -> Any:
        """成功するはずの実行。終了コード 0 を確かめて出力を返す。"""
        code, data = self.run(*argv, today=today)
        self.test.assertEqual(code, 0, self.last_output)
        return data

    def scan(self, *extra: str) -> dict[str, Any]:
        """作り物のログの期間で scan し、エピソードも含めた結果を返す。"""
        summary = self.ok('scan', '--since', SINCE, '--until', UNTIL, *extra)
        with open(summary['scan_file'], encoding='utf-8') as fh:
            return json.load(fh)

    def install_tools(self, into: Path | None = None) -> Path:
        """道具（tools/）を作業場のリポジトリへ写す。写した先の入口（wikiskill.py）を返す。

        別プロセスで、引数の --repo なしに（= 道具の置かれたリポジトリを相手に）動かす試験のため。
        """
        dest = (into or self.repo) / 'tools'
        if not dest.exists():
            shutil.copytree(ROOT / 'tools', dest, ignore=shutil.ignore_patterns('__pycache__'))
        return dest / 'wikiskill.py'

    def tool(self, *argv: str, script: Path | None = None, cwd: Path | None = None,
             **env: str) -> tuple[int, Any]:
        """写した道具を別プロセスで動かし、(終了コード, 出力の JSON) を返す。--repo などは付けない。"""
        entry = script or self.install_tools()
        proc = subprocess.run([sys.executable, str(entry), *argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              cwd=str(cwd or self.tmp), env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', **env),
                              check=False)
        text = proc.stdout.decode('utf-8', 'replace').strip()
        self.last_output = text + proc.stderr.decode('utf-8', 'replace')
        try:
            return proc.returncode, (json.loads(text) if text else None)
        except ValueError:
            return proc.returncode, None

    # ------------------------------------------------------------ git

    def git(self, *args: str) -> str:
        """作業場のリポジトリで git を実行する（失敗したら試験を落とす）。"""
        proc = subprocess.run(['git', '-C', str(self.repo), *args], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, check=False)
        if proc.returncode != 0:
            raise AssertionError('git %s: %s' % (' '.join(args), proc.stderr.decode('utf-8', 'replace')))
        return proc.stdout.decode('utf-8', 'replace')

    def commit_all(self, message: str) -> None:
        """全部をコミットする。"""
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)

    def dirty(self) -> str:
        """未コミットの変更（無ければ空文字）。"""
        return self.git('status', '--porcelain').rstrip()


def episodes_of(scan: dict[str, Any], **conditions: Any) -> list[dict[str, Any]]:
    """条件に合うエピソード。"""
    return [e for e in scan['episodes'] if all(e.get(k) == v for k, v in conditions.items())]


# ---------------------------------------------------------------- Wiki の作り物

def pattern_text(pattern_id: str = 'P-0001', evidence: int = 3, last_seen: str = '2026-11-30',
                 status: str = 'active', targets: str = '["claude-user:alpha-skill"]') -> str:
    """書式どおりのパターン 1 ページ。"""
    rows = '\n'.join('- 2026-11-%02d | claude-code | demo | 1111111%d | 確認の段を飛ばしてテストが落ちた' % (28 + i, i)
                     for i in range(evidence))
    return '''---
id: %s
name: 確認の段を飛ばす
targets: %s
hosts: ["claude-code"]
kind: failure
status: %s
first_seen: %s
last_seen: %s
evidence_count: %d
---
## 現象
手順の 2 番目（確認）を飛ばして先に進み、あとでテストが落ちる。
確認の段が箇条書きの末尾にあり、読み落としやすい。
## 根本原因
確認の段が任意に読める書き方になっている。
いつ確認するかが書かれていない。
## 証拠
%s
## 対処
確認の段を手順の先頭に移し、必須と書く。
''' % (pattern_id, targets, status, min('2026-11-28', last_seen), last_seen, evidence, rows)


def add_pattern(box: Sandbox, pattern_id: str = 'P-0001', slug: str = 'skip-check', **kwargs: Any) -> Path:
    """パターンを置き、index に 1 行足す。"""
    path = write(box.repo / 'wiki' / 'patterns' / ('%s-%s.md' % (pattern_id, slug)), pattern_text(pattern_id, **kwargs))
    index = box.repo / 'wiki' / 'index.md'
    write(index, read(index) + '- [%s 確認の段を飛ばす](patterns/%s-%s.md) — 確認の段を飛ばしてテストが落ちる。確認を必須と書く （claude-code）\n' % (
        pattern_id, pattern_id, slug))
    return path


def proposal_text(box: Sandbox, proposal_id: str, change: dict[str, Any], action: str = 'patch',
                  target: str = 'claude-user:alpha-skill', target_path: Path | None = None,
                  patterns: str = '[P-0001]') -> str:
    """書式どおりの提案。"""
    return '''---
id: %s
status: pending
target: %s
hosts: ["claude-code"]
target_path: %s
action: %s
patterns: %s
engine: claude
created: 2026-12-02
---
## 根拠
P-0001 の証拠 3 件。確認の段が読み落とされている。
## 変更内容
```json
%s
```
## 期待する効果
確認の段が飛ばされなくなる。
## 見直しのときに見ること
P-0001 の証拠が適用日より後に増えていないか。
''' % (proposal_id, target, (target_path or box.claude_real / 'alpha-skill').as_posix(), action, patterns,
       json.dumps(change, ensure_ascii=False, indent=2))


def add_proposal(box: Sandbox, change: dict[str, Any], proposal_id: str = '2026-12-02-claude-user-alpha-skill',
                 **kwargs: Any) -> str:
    """提案を置いて ID を返す。"""
    write(box.repo / 'proposals' / ('%s.md' % proposal_id), proposal_text(box, proposal_id, change, **kwargs))
    return proposal_id


GOOD_EDIT = {'edits': [{'file': 'SKILL.md', 'op': 'replace', 'target': '1. テストを実行する',
                        'content': '1. 先に確認する（必須）\n1b. テストを実行する'}]}

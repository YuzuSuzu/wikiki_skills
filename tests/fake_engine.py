# tests/fake_engine.py
"""週次バッチの試験で、claude / codex の代わりに起動する作り物のエンジン（LLM は呼ばない）。

使い方: python fake_engine.py <claude|codex> <本物と同じ引数...>   （指示文は標準入力）
振る舞いは環境変数 FAKE_ENGINE_MODE_<名前>（ok / no-report / private / touch-tools / touch-skill /
commit / commit-tools / bad-proposal / break-state）で変える。
呼ばれたことは FAKE_ENGINE_LOG のファイルに 1 行ずつ残す。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

PATTERN = '''---
id: P-0001
name: 確認の段を飛ばす
targets: ["claude-user:alpha-skill"]
hosts: ["claude-code"]
kind: failure
status: active
first_seen: 2026-11-30
last_seen: 2026-11-30
evidence_count: 3
---
## 現象
手順の確認の段を飛ばして先に進み、あとでテストが落ちる。
利用者が範囲を言い直している。
## 根本原因
確認の段が任意に読める書き方になっている。
いつ確認するかが書かれていない。
## 証拠
- 2026-11-30 | claude-code | demo | 11111111 | 編集の範囲が指示より広く、利用者が言い直した
- 2026-11-30 | claude-code | demo | 22222222 | 同じスキルを呼び直した
- 2026-11-30 | claude-code | demo | 11111111 | サブエージェントでは手順どおりに終わった
## 対処
確認の段を手順の先頭に移し、必須と書く。
'''

PROPOSAL = '''---
id: %(id)s
status: pending
target: claude-user:alpha-skill
hosts: ["claude-code"]
target_path: %(target_path)s
action: patch
patterns: [P-0001]
engine: %(engine)s
created: %(date)s
---
## 根拠
P-0001 の証拠 3 件。
## 変更内容
```json
{"edits": [{"file": "SKILL.md", "op": "replace", "target": "1. テストを実行する", "content": "1. 先に確認する（必須）"}]}
```
## 期待する効果
確認の段が飛ばされなくなる。
## 見直しのときに見ること
P-0001 の証拠が増えていないか。
'''


def info(prompt: str, label: str) -> str:
    """指示文の末尾の「実行時の情報」から 1 項を取り出す。"""
    match = re.search(r'^- %s: (.+)$' % re.escape(label), prompt, re.MULTILINE)
    return match.group(1).split(' （')[0].strip() if match else ''


def append(path: Path, text: str) -> None:
    """ファイルの末尾に足す。"""
    with open(path, 'a', encoding='utf-8', newline='\n') as fh:
        fh.write(text)


def maintainer(prompt: str, engine: str, mode: str) -> None:
    """保守役の代わりに、パターン・index・log・レポートを書く。"""
    run_id, date, report = info(prompt, 'run_id'), info(prompt, '今日の日付'), info(prompt, 'レポート')
    switch = info(prompt, 'エンジンの切り替え')
    Path('wiki/patterns/P-0001-skip-check.md').write_text(PATTERN, encoding='utf-8', newline='\n')
    append(Path('wiki/index.md'), '- [P-0001 確認の段を飛ばす](patterns/P-0001-skip-check.md) — 確認の段を飛ばしてテストが落ちる。確認を必須と書く （claude-code）\n')
    append(Path('wiki/log.md'), '\n## [%s] weekly | engine=%s\n- 抜粋を読んだ\n- P-0001 を作った\n- 質問なし%s\n' % (
        date, engine, '\n- エンジンを切り替えた' if switch else ''))
    Path(report).write_text(
        '---\nstatus: ok\nengine: %s\nrun_id: %s\ndate: %s\n---\n# %s 週次\n\n## 結果の要約\n- P-0001 を作った%s\n'
        '## 見たログ\n## 新しいパターン\n- P-0001\n## 更新したパターン\n## 提案\n（提案役が書く）\n## あなたへの質問\n'
        '## 見直し期限の来た変更\n## 見送ったもの\n## 検査の結果\n- lint: OK\n' % (
            engine, run_id, date, date, '\n- ' + switch if switch else ''), encoding='utf-8', newline='\n')
    if mode == 'private':
        # 私的情報の検査に当たる語を書く（guard が戻すことを確かめるため）
        append(Path('inbox/questions.md'), '- [ ] Q-0001 | %s | %s のときの話ですか | 根拠: x\n' % (
            date, os.environ.get('FAKE_ENGINE_DENY_WORD', '')))
    if mode == 'touch-skill':
        # 無人実行が書いてはいけない、スキル本体への変更
        raw = Path(info(prompt, 'raw の場所'))
        manifest = json.loads((raw / 'traces' / run_id / 'manifest.json').read_text(encoding='utf-8'))
        skill = next(s for s in manifest['skills'] if s['target'] == 'claude-user:alpha-skill')
        append(Path(skill['skill_path']) / 'SKILL.md', '- 無人実行が足した行\n')
    if mode in ('touch-tools', 'commit-tools'):
        append(Path('tools/wikiskill.py'), '\n# 無人実行が書いてはいけない場所への変更\n')
    if mode in ('commit', 'commit-tools'):
        # 無人実行がしてはいけないコミット（未コミットの変更だけを見る検査をすり抜けようとする形）
        subprocess.run(['git', 'add', '-A'], check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'engine made this commit'], check=True)
        append(Path('wiki/log.md'), '- コミットのあとに足した行（未コミット）' + chr(10))
    if mode == 'break-state':
        # 取り込みのあとの commit-state を失敗させる（scan の結果を消す）
        raw = Path(info(prompt, 'raw の場所'))
        (raw / 'scan' / ('%s.json' % run_id)).unlink()


def proposer(prompt: str, engine: str, mode: str) -> None:
    """提案役の代わりに、提案を 1 件書き、レポートの「提案」を埋める。"""
    raw, run_id, date = Path(info(prompt, 'raw の場所')), info(prompt, 'run_id'), info(prompt, '今日の日付')
    manifest = json.loads((raw / 'traces' / run_id / 'manifest.json').read_text(encoding='utf-8'))
    entry = next(s for s in manifest['skills'] if s['target'] == 'claude-user:alpha-skill')
    proposal_id = '%s-claude-user-alpha-skill' % date
    text = PROPOSAL % {'id': proposal_id, 'target_path': entry['skill_path'], 'engine': engine, 'date': date}
    if mode == 'bad-proposal':
        # 本物の置き場の本文には無い文字列を置換の対象にした提案（検査で NG になる）
        text = text.replace('"target": "1. テストを実行する"', '"target": "本物の本文には無い行"')
    Path('proposals/%s.md' % proposal_id).write_text(text, encoding='utf-8', newline='\n')
    report = Path(info(prompt, 'レポート'))
    report.write_text(report.read_text(encoding='utf-8').replace('（提案役が書く）', '- %s（patch）' % proposal_id),
                      encoding='utf-8', newline='\n')


def tool_exit_codes() -> dict[str, int]:
    """無人の LLM と同じ形（作業ツリーの道具を、引数で場所を指さずに）で道具を呼び、終了コードを控える。"""
    codes = {}
    for label, argv in (('status', ['status']), ('scan', ['scan']), ('guard', ['guard']),
                        ('status --repo', ['status', '--repo', '.'])):
        proc = subprocess.run([sys.executable, 'tools/wikiskill.py', *argv], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False)
        codes[label] = proc.returncode
    return codes


def main() -> int:
    """標準入力の指示文と引数から役割を決めて動く。"""
    name, args = sys.argv[1], sys.argv[2:]
    prompt = sys.stdin.buffer.read().decode('utf-8')
    mode = os.environ.get('FAKE_ENGINE_MODE_%s' % name.upper(), 'ok')
    role = 'maintainer' if prompt.lstrip('﻿').startswith('# 保守役') else 'proposer'
    if '-C' in args:  # codex は作業フォルダを引数で受ける
        os.chdir(args[args.index('-C') + 1])
    log = os.environ.get('FAKE_ENGINE_LOG')
    if log:
        append(Path(log), json.dumps({
            'engine': name, 'role': role, 'mode': mode, 'cwd': Path.cwd().as_posix(), 'args': args,
            'unattended': os.environ.get('WIKISKILL_UNATTENDED'), 'raw_env': os.environ.get('WIKISKILL_RAW'),
            'prompt_has_runtime_info': '## 実行時の情報' in prompt,
            'prompt_has_switch_note': '- エンジンの切り替え: ' in prompt,
            'tool_exit_codes': tool_exit_codes()}, ensure_ascii=False) + '\n')
    if mode == 'no-report':
        return 1
    engine = info(prompt, 'engine')
    if role == 'maintainer':
        maintainer(prompt, engine, mode)
    else:
        proposer(prompt, engine, mode)
    if '-o' in args:
        Path(args[args.index('-o') + 1]).write_text('done', encoding='utf-8')
    print('fake %s %s: done' % (name, role))
    return 0


if __name__ == '__main__':
    sys.exit(main())

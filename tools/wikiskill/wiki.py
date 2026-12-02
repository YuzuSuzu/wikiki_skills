# tools/wikiskill/wiki.py
"""Wiki・提案・inbox の書式（設計書 7 章）を読む部品。lint と各サブコマンドが共有する。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .util import parse_frontmatter, read_text

PATTERN_FILE_RE = re.compile(r'^(P-\d{4})-([a-z0-9][a-z0-9-]*)\.md$')
PATTERN_ID_RE = re.compile(r'^P-\d{4}$')
DATE = r'\d{4}-\d{2}-\d{2}'
TARGET_RE = re.compile(r'^[^\s|:][^\s|]*:[^\s|:]+$')
EVIDENCE_RE = re.compile(r'^- (%s) \| ([^|]+?) \| ([^|]*?) \| ([^|]*?) \| (.+)$' % DATE)
INDEX_RE = re.compile(
    r'^- \[(P-\d{4}) ([^\]]+)\]\((patterns/(P-\d{4})-[a-z0-9-]+\.md)\) — (.+?) （([^（）]+)）\s*$')
CORRECTION_RE = re.compile(
    r'^- \[( |x)\] (%s) \| ([^|]+?) \| ([^|]+?) \| (good|bad) \| (.*?) \| session=(\S*)( → .+)?$' % DATE)
QUESTION_RE = re.compile(r'^- \[( |x)\] (Q-\d{4}) \| (%s) \| (.+?) \| 根拠: (.+?)\s*$' % DATE)
ANSWER_RE = re.compile(r'^  - 回答 (%s): (.+)$' % DATE)
# weekly の engine=none は、対象が無く LLM を呼ばなかった週（バッチが書く）。archive は道具が書く
LOG_HEAD_RE = re.compile(r'^## \[(%s)\] (weekly \| engine=(?:claude|codex|none)|archive \| P-\d{4})\s*$' % DATE)
IMPACT_HEAD_RE = re.compile(r'^## (\S+) \| (%s) \| (applied|rejected|rolled-back|review)\s*$' % DATE)
LINK_RE = re.compile(r'\[[^\]]*\]\(([^)\s]+)\)')
FENCE_RE = re.compile(r'^(`{3,})(.*)$')

PATTERN_SECTIONS = ('現象', '根本原因', '証拠', '対処')
PROPOSAL_SECTIONS = ('根拠', '変更内容', '期待する効果', '見直しのときに見ること')
PATTERN_KEYS = ('id', 'name', 'targets', 'hosts', 'kind', 'status', 'first_seen', 'last_seen', 'evidence_count')
PROPOSAL_KEYS = ('id', 'status', 'target', 'hosts', 'target_path', 'action', 'patterns', 'engine', 'created')
PROPOSAL_STATUSES = ('pending', 'applied', 'rejected', 'rolled-back')
EDIT_OPS = ('append', 'replace', 'insert_after')


def iter_lines(text: str) -> Iterator[tuple[int, str, bool]]:
    """(行番号, 行, コードフェンスの中か) を返す。フェンスの行そのものは「中」として扱う。"""
    fence: str | None = None
    for number, line in enumerate(text.split('\n'), 1):
        match = FENCE_RE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
                yield number, line, True
            else:
                yield number, line, False
            continue
        yield number, line, True
        if match and len(match.group(1)) >= len(fence) and not match.group(2).strip():
            fence = None


def sections_of(body: str) -> list[tuple[str, list[str]]]:
    """本文を '## 見出し' ごとに分ける（コードフェンスの中の '## ' は見出しにしない）。"""
    sections: list[tuple[str, list[str]]] = [('', [])]
    for _, line, fenced in iter_lines(body):
        if not fenced and line.startswith('## '):
            sections.append((line[3:].strip(), []))
        else:
            sections[-1][1].append(line)
    return sections


# ---------------------------------------------------------------- パターン

@dataclass
class Pattern:
    """パターン 1 ページ。"""

    path: Path
    meta: dict[str, Any]
    body: str
    archived: bool = False

    @property
    def id(self) -> str:
        """ファイル名から取った ID（P-0001）。"""
        match = PATTERN_FILE_RE.match(self.path.name)
        return match.group(1) if match else str(self.meta.get('id', ''))

    def evidence(self) -> list[tuple[str, str, str, str, str]]:
        """証拠の行。[(日付, host, project, session, 何が起きたか)]。"""
        rows: list[tuple[str, str, str, str, str]] = []
        for title, lines in sections_of(self.body):
            if title != '証拠':
                continue
            for line in lines:
                match = EVIDENCE_RE.match(line)
                if match:
                    rows.append((match.group(1), match.group(2), match.group(3), match.group(4), match.group(5)))
        return rows


def load_patterns(repo: Path, include_archive: bool = False) -> list[Pattern]:
    """wiki/patterns（と archive）のパターンを読む。"""
    found: list[Pattern] = []
    folders = [('patterns', False)] + ([('archive', True)] if include_archive else [])
    for folder, archived in folders:
        base = repo / 'wiki' / folder
        if not base.is_dir():
            continue
        for path in sorted(base.glob('*.md')):
            meta, body, _ = parse_frontmatter(read_text(path))
            found.append(Pattern(path=path, meta=meta or {}, body=body, archived=archived))
    return found


def next_id(prefix: str, used: list[str]) -> str:
    """次の連番（P-0001 / Q-0001 の形）。"""
    numbers = [int(u.split('-')[1]) for u in used if re.fullmatch(prefix + r'-\d{4}', u)]
    return '%s-%04d' % (prefix, (max(numbers) if numbers else 0) + 1)


# ---------------------------------------------------------------- 提案

@dataclass
class Proposal:
    """提案 1 件。"""

    path: Path
    text: str
    meta: dict[str, Any]
    body: str

    @property
    def id(self) -> str:
        """ファイル名（拡張子なし）が ID。"""
        return self.path.stem

    def change(self) -> dict[str, Any]:
        """「変更内容」の json のコードブロックを解いて返す。読めなければ ValueError。"""
        for title, lines in sections_of(self.body):
            if title != '変更内容':
                continue
            block: list[str] | None = None
            fence = ''
            for line in lines:
                match = FENCE_RE.match(line)
                if block is None:
                    if match and match.group(2).strip().lower() == 'json':
                        block, fence = [], match.group(1)
                    continue
                if match and len(match.group(1)) >= len(fence) and not match.group(2).strip():
                    data = json.loads('\n'.join(block))
                    if not isinstance(data, dict):
                        raise ValueError('変更内容はオブジェクトである必要があります')
                    return data
                block.append(line)
            raise ValueError('「変更内容」に json のコードブロックがありません')
        raise ValueError('「変更内容」の節がありません')


def proposal_path(repo: Path, proposal_id: str) -> Path:
    """提案のファイルの場所。ID にパスの区切りが入っていたら ValueError。"""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', proposal_id):
        raise ValueError('提案 ID の形が正しくありません')
    return repo / 'proposals' / ('%s.md' % proposal_id)


def load_proposal(path: Path) -> Proposal:
    """提案を読む。"""
    text = read_text(path)
    meta, body, _ = parse_frontmatter(text)
    return Proposal(path=path, text=text, meta=meta or {}, body=body)


def load_proposals(repo: Path) -> list[Proposal]:
    """proposals/ の提案をすべて読む。"""
    base = repo / 'proposals'
    return [load_proposal(p) for p in sorted(base.glob('*.md'))] if base.is_dir() else []


# ---------------------------------------------------------------- skill-impact

@dataclass
class ImpactEntry:
    """skill-impact.md の 1 項。"""

    proposal_id: str
    date: str
    decision: str
    fields: dict[str, str] = field(default_factory=dict)


def load_impact(repo: Path) -> list[ImpactEntry]:
    """skill-impact.md の項を、書かれた順に返す。"""
    path = repo / 'wiki' / 'skill-impact.md'
    if not path.is_file():
        return []
    entries: list[ImpactEntry] = []
    for _, line, fenced in iter_lines(read_text(path)):
        if fenced:
            continue
        head = IMPACT_HEAD_RE.match(line)
        if head:
            entries.append(ImpactEntry(head.group(1), head.group(2), head.group(3)))
        elif entries and line.startswith('- ') and ': ' in line:
            key, _, value = line[2:].partition(': ')
            entries[-1].fields.setdefault(key.strip(), value.strip())
    return entries


# ---------------------------------------------------------------- inbox

@dataclass
class Question:
    """inbox/questions.md の質問 1 件。"""

    line: int
    id: str
    date: str
    text: str
    basis: str
    answered: bool
    answer_date: str = ''
    answer: str = ''


def load_questions(repo: Path) -> list[Question]:
    """質問の一覧。"""
    path = repo / 'inbox' / 'questions.md'
    if not path.is_file():
        return []
    found: list[Question] = []
    for number, line in enumerate(read_text(path).split('\n'), 1):
        match = QUESTION_RE.match(line)
        if match:
            found.append(Question(number, match.group(2), match.group(3), match.group(4), match.group(5),
                                  match.group(1) == 'x'))
            continue
        answer = ANSWER_RE.match(line)
        if answer and found and not found[-1].answer_date:
            found[-1].answer_date, found[-1].answer = answer.group(1), answer.group(2)
    return found


def load_corrections(repo: Path) -> list[dict[str, Any]]:
    """事故報告・満足度の一覧。"""
    path = repo / 'inbox' / 'corrections.md'
    if not path.is_file():
        return []
    found: list[dict[str, Any]] = []
    for number, line in enumerate(read_text(path).split('\n'), 1):
        match = CORRECTION_RE.match(line)
        if match:
            found.append({'line': number, 'done': match.group(1) == 'x', 'date': match.group(2),
                          'host': match.group(3), 'target': match.group(4), 'verdict': match.group(5),
                          'note': match.group(6), 'session': match.group(7)})
    return found

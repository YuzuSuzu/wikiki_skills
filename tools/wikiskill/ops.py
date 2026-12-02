# tools/wikiskill/ops.py
"""提案の検査と採否（validate-proposal / apply / reject / rollback / review-due / record-review）。

スキル本体を書き換えるのは apply と rollback だけ。どちらも利用者の指示で対話から呼ぶ。
スキルの置き場のコミットはしない。途中で失敗したら、書いた分を元に戻してから不合格として返す。
"""
from __future__ import annotations

import datetime
import difflib
import hashlib
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import wiki
from .config import Config
from .privacy import MASK, Privacy, load_privacy
from .scan import check_run_id
from .skills import SKILL_FILE, SkillResolver, Target, split_display
from .util import (CheckFailed, UsageError, fence_for, fwd, git_commit_paths, is_git_repo, parse_frontmatter,
                   read_json, read_text, set_frontmatter_value, slug, write_json)

PURPOSE_FILE = 'PURPOSE.md'
IMPACT_FILE = Path('wiki') / 'skill-impact.md'
TMP_SUFFIX = '.wikiskill-tmp'
_BOM = b'\xef\xbb\xbf'
_BLOCK_SCALARS = ('>', '>-', '>+', '|', '|-', '|+')
# 書き込みの途中で起こりうる失敗。ここで受けて、書いた分を戻す
_WRITE_ERRORS = (OSError, UnicodeError, ValueError, shutil.Error)


# ---------------------------------------------------------------- ファイルの読み書き（改行と BOM を保つ）

@dataclass
class _FileText:
    """スキルのファイル 1 つ。本文は LF にそろえて持ち、書くときに元の改行と BOM に戻す。"""

    text: str
    crlf: bool = False
    bom: bool = False

    @classmethod
    def read(cls, path: Path) -> '_FileText':
        """ファイルを読み、改行の種類と BOM の有無を覚える。"""
        data = path.read_bytes()
        bom = data.startswith(_BOM)
        text = data[len(_BOM):].decode('utf-8') if bom else data.decode('utf-8')
        return cls(text=text.replace('\r\n', '\n'), crlf='\r\n' in text, bom=bom)

    def encode(self, text: str) -> bytes:
        """本文を、元の改行と BOM に戻したバイト列にする。"""
        body = text.replace('\n', '\r\n') if self.crlf else text
        return (_BOM if self.bom else b'') + body.encode('utf-8')


class _Journal:
    """書いたファイルを覚えておき、途中で失敗したときに元へ戻すための記録。

    書き込みは、隣の一時ファイルに書いてから os.replace で入れ替える（半分だけ書かれた状態を作らない）。
    """

    def __init__(self) -> None:
        """何も書いていない状態で始める。"""
        self._entries: list[tuple[Path, bytes | None]] = []
        self._made_dirs: list[Path] = []

    def _make_parents(self, path: Path) -> None:
        """親フォルダを作り、新しく作ったものを覚える（戻すときに消すため）。"""
        missing: list[Path] = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for folder in reversed(missing):
            folder.mkdir()
            self._made_dirs.append(folder)

    def write(self, path: Path, data: bytes) -> None:
        """ファイルを入れ替える。入れ替える前の中身（無ければ None）を覚える。"""
        self._make_parents(path)
        previous = path.read_bytes() if path.is_file() else None
        tmp = path.with_name(path.name + TMP_SUFFIX)
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()
        self._entries.append((path, previous))

    def remove(self, path: Path) -> None:
        """ファイルを消す。消す前の中身を覚える。"""
        if not path.is_file():
            return
        previous = path.read_bytes()
        path.unlink()
        self._entries.append((path, previous))

    def undo(self) -> list[str]:
        """覚えている分を、新しい順に元へ戻す。戻せなかったファイルの一覧を返す。"""
        failed: list[str] = []
        for path, previous in reversed(self._entries):
            try:
                if previous is None:
                    if path.is_file():
                        path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(path.name + TMP_SUFFIX)
                    tmp.write_bytes(previous)
                    os.replace(tmp, path)
            except OSError:
                failed.append(fwd(path))
        for folder in reversed(self._made_dirs):
            try:
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                continue
        self._entries.clear()
        self._made_dirs.clear()
        return failed


def _force_remove(func: Any, path: str, _exc: Any) -> None:
    """読み取り専用のファイルも消せるようにしてから、もう一度消す（rmtree の onerror）。"""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        return


def _rmtree(path: Path) -> None:
    """フォルダを丸ごと消す。写しの中の読み取り専用のファイルで止まらない。"""
    shutil.rmtree(path, onerror=_force_remove)


def _sha(data: bytes) -> str:
    """バイト列の SHA-256。"""
    return hashlib.sha256(data).hexdigest()


def ensure_clean(cfg: Config, *texts: str) -> Privacy:
    """利用者が渡した文（理由・メモ・回答）に私的情報らしい文字列があれば止める。語は出さない。

    禁止語の一覧が読めないときも止める（検査できないまま、git 管理のファイルに書かないため）。
    検査に使った Privacy を返す。
    """
    privacy = load_privacy(cfg)
    if not privacy.loaded:
        raise CheckFailed('private', {'ok': False, 'denylist_loaded': False, 'message':
                          '禁止語の一覧が読めないため、受け付けませんでした（denylist_path か WIKI_PRIVATE_DIR を確かめてください）'})
    kinds = sorted({kind for text in texts for _, kind in privacy.find(text or '')})
    if kinds:
        raise CheckFailed('private', {'ok': False, 'message':
                          '入力に私的情報らしい文字列があります（種類: %s）。言い換えてからやり直してください' % ', '.join(kinds)})
    return privacy


def one_line(text: str) -> str:
    """1 行にし、書式の区切り（|）を全角に置き換える。"""
    return ' '.join(str(text).split()).replace('|', '｜')


def _mask_lines(privacy: Privacy, text: str, diff: bool = False) -> tuple[str, int]:
    """私的情報の検査に当たった行を、行ごと伏せ字に置き換える。(伏せたあとの文, 伏せた行数) を返す。

    diff のときは、行頭の印（+ / - / 空白）だけを残す。
    """
    out: list[str] = []
    count = 0
    for line in text.split('\n'):
        if privacy.kinds_in_line(line):
            count += 1
            out.append((line[:1] if diff and line[:1] in ('+', '-', ' ') else '') + MASK)
        else:
            out.append(line)
    return '\n'.join(out), count


# ---------------------------------------------------------------- 検査

@dataclass
class _Plan:
    """提案を当てたらどうなるか（検査の結果）。"""

    proposal: wiki.Proposal
    target: Target | None = None
    skill_dir: Path | None = None
    base_dir: Path | None = None
    old: dict[str, _FileText | None] = field(default_factory=dict)
    new: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _safe_rel(name: Any) -> str | None:
    """スキルのフォルダの中を指す相対パスなら、/ 区切りで返す。

    弾くもの: 絶対パス、ドライブ文字、`..`、`.`、空の要素、末尾の `/`、`.git`、
    要素の前後の空白と末尾のドット（Windows が黙って落とすので、別の名前のふりができる）。
    """
    if not isinstance(name, str) or not name:
        return None
    text = name.replace('\\', '/')
    if text.startswith('/') or text.endswith('/') or ':' in text:
        return None
    parts = text.split('/')
    for part in parts:
        if part in ('', '.', '..') or part.lower() == '.git' or part != part.strip() or part.endswith('.'):
            return None
    return '/'.join(parts)


def _exact_file(base: Path, rel: str) -> bool:
    """置き場に、大文字小文字まで同じ名前でそのファイルがあるか（Windows は名前の大文字小文字を区別しない）。"""
    folder = base
    parts = rel.split('/')
    for index, part in enumerate(parts):
        try:
            names = os.listdir(folder)
        except OSError:
            return False
        if part not in names:
            return False
        folder = folder / part
        if index == len(parts) - 1:
            return folder.is_file()
    return False


def _latest_copy_run(raw: Path) -> str | None:
    """raw/skills にある、いちばん新しい run ID。"""
    base = raw / 'skills'
    runs = sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
    return runs[-1] if runs else None


def _apply_edit(text: str, edit: dict[str, Any], label: str, errors: list[str]) -> str:
    """edit 1 つを本文に当てる。置換の対象は、今の本文にちょうど 1 か所だけある必要がある。"""
    op = edit['op']
    content = str(edit['content']).replace('\r\n', '\n')
    if op == 'append':
        head = text if text.endswith('\n') or not text else text + '\n'
        return head + content + ('' if content.endswith('\n') else '\n')
    target = str(edit.get('target') or '').replace('\r\n', '\n')
    count = text.count(target) if target else 0
    if count != 1:
        errors.append('%s: %s の target が今の本文に %d か所あります（ちょうど 1 か所である必要があります）' % (label, op, count))
        return text
    if op == 'replace':
        return text.replace(target, content, 1)
    index = text.index(target) + len(target)
    # insert_after: 行の途中につながらないよう、必要なら改行をはさむ
    glue = '' if target.endswith('\n') or content.startswith('\n') else '\n'
    return text[:index] + glue + content + text[index:]


def _front_block(text: str) -> list[str] | None:
    """frontmatter の範囲（先頭の --- から次の --- までの行）。無ければ None。"""
    lines = text.split('\n')
    if not lines or lines[0].strip() != '---':
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == '---':
            return lines[1:index]
    return None


def _check_skill_frontmatter(text: str, errors: list[str]) -> None:
    """適用後の SKILL.md に name と description が残るかを確かめる。"""
    meta, _, _ = parse_frontmatter(text)
    block = _front_block(text)
    if not meta or block is None or not meta.get('name') or not meta.get('description'):
        errors.append('適用後の SKILL.md の frontmatter に name と description が残りません')
        return
    for key in ('name', 'description'):
        if str(meta[key]).strip() not in _BLOCK_SCALARS:
            continue
        # `description: >-` のように、本文を次の行に書く形。字下げされた本文が 1 行も無ければ、中身は空
        start = next(i for i, line in enumerate(block) if line.split(':', 1)[0].strip() == key)
        body = []
        for line in block[start + 1:]:
            if line.strip() and not line.startswith((' ', '\t')):
                break
            body.append(line)
        if not any(line.strip() for line in body):
            errors.append('適用後の SKILL.md の frontmatter の %s が空になります' % key)


def _plan_patch(plan: _Plan, change: dict[str, Any]) -> None:
    """patch の edits を今の本文に順に当て、結果と誤りを計画に入れる。"""
    assert plan.base_dir is not None
    if not _exact_file(plan.base_dir, SKILL_FILE):
        plan.errors.append('対象のスキルに SKILL.md がありません: %s' % fwd(plan.base_dir))
        return
    edits = change.get('edits')
    if not isinstance(edits, list) or not edits:
        plan.errors.append('patch の変更内容は {"edits": [...]} を 1 つ以上持つ必要があります')
        return
    for number, edit in enumerate(edits, 1):
        label = 'edits[%d]' % number
        rel = _safe_rel(edit.get('file')) if isinstance(edit, dict) else None
        if rel is None or edit.get('op') not in wiki.EDIT_OPS or not isinstance(edit.get('content'), str):
            plan.errors.append('%s: file（スキルのフォルダの中の相対パス）・op・content が正しくありません' % label)
            continue
        if rel.lower() == PURPOSE_FILE.lower():
            plan.errors.append('%s: PURPOSE.md は道具が書くので、提案では編集できません' % label)
            continue
        if rel not in plan.new:
            path = plan.base_dir / rel
            if not _exact_file(plan.base_dir, rel):
                hint = '（名前は、大文字小文字まで置き場のとおりに書いてください）' if path.is_file() else ''
                plan.errors.append('%s: ファイルがありません: %s%s' % (label, rel, hint))
                continue
            try:
                plan.old[rel] = _FileText.read(path)
            except (OSError, UnicodeDecodeError):
                plan.errors.append('%s: ファイルを UTF-8 として読めません: %s' % (label, rel))
                continue
            plan.new[rel] = plan.old[rel].text  # type: ignore[union-attr]
        plan.new[rel] = _apply_edit(plan.new[rel], edit, label, plan.errors)
    if SKILL_FILE in plan.new:
        _check_skill_frontmatter(plan.new[SKILL_FILE], plan.errors)
        old = plan.old.get(SKILL_FILE)
        if old is not None and _front_block(old.text) != _front_block(plan.new[SKILL_FILE]):
            plan.warnings.append('SKILL.md の frontmatter（name・description など）が変わります。意図した変更かを確かめてください')


def _plan_create(plan: _Plan, change: dict[str, Any]) -> None:
    """create の files を計画に入れる。"""
    assert plan.base_dir is not None
    files = change.get('files')
    if not isinstance(files, dict) or not isinstance(files.get(SKILL_FILE), str):
        plan.errors.append('create の変更内容は {"files": {"SKILL.md": "...", ...}} の形です')
        return
    if (plan.base_dir / SKILL_FILE).exists():
        plan.errors.append('create の対象に、すでに SKILL.md があります（部分的に正しいスキルは patch を選びます）')
    seen: set[str] = set()
    for name, content in files.items():
        rel = _safe_rel(name)
        if rel is None or not isinstance(content, str):
            plan.errors.append('files の %r が正しくありません（スキルのフォルダの中のファイルの相対パスにしてください）' % (name,))
            continue
        lowered = rel.lower()
        if lowered in seen or (lowered in (SKILL_FILE.lower(), PURPOSE_FILE.lower())
                               and rel not in (SKILL_FILE, PURPOSE_FILE)):
            plan.errors.append('files の %r は、大文字小文字だけが違う名前です（SKILL.md・PURPOSE.md はこの綴りで書きます）' % (name,))
            continue
        seen.add(lowered)
        plan.old[rel] = None
        plan.new[rel] = content.replace('\r\n', '\n')
    if SKILL_FILE in plan.new:
        _check_skill_frontmatter(plan.new[SKILL_FILE], plan.errors)


def build_plan(repo: Path, raw: Path, cfg: Config, proposal_id: str, against: str = 'real',
               run_id: str | None = None) -> _Plan:
    """提案を読み、今の本文（本物の置き場か raw の写し）に当てたらどうなるかを組み立てる。"""
    proposal = _load(repo, proposal_id)
    plan = _Plan(proposal=proposal)
    meta = proposal.meta
    missing = [k for k in wiki.PROPOSAL_KEYS if k not in meta or meta[k] == '']
    if missing:
        plan.errors.append('frontmatter に足りない項があります: %s' % ', '.join(missing))
        return plan
    if meta.get('action') not in ('create', 'patch'):
        plan.errors.append('action は create か patch です')
        return plan
    if not isinstance(meta['target'], str) or not isinstance(meta['target_path'], str):
        plan.errors.append('target と target_path は文字列で書いてください')
        return plan
    refs = meta['patterns']
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        plan.errors.append('patterns は [P-0001, P-0004] の形で書いてください')
        return plan
    known = {p.id for p in wiki.load_patterns(repo, include_archive=True)}
    for ref in refs:
        if ref not in known:
            plan.errors.append('patterns の %s が wiki にありません' % ref)

    resolver = SkillResolver(cfg)
    target = resolver.resolve(meta['target_path'])
    plan.target, plan.skill_dir = target, Path(meta['target_path'])
    if target is None or target.display != meta['target']:
        plan.errors.append('target（%s）と target_path の指す置き場（%s）が合っていません' % (
            meta['target'], target.display if target else '不明'))
        return plan
    plan.skill_dir = Path(target.path)
    if target.mode != 'proposable':
        plan.errors.append('対象 %s は observe_only です（提案できるのは proposable の置き場だけ）' % target.display)
    if against == 'raw':
        run = check_run_id(run_id) if run_id else _latest_copy_run(raw)
        scope, name = split_display(target.display)
        plan.base_dir = raw / 'skills' / (run or '-') / slug(scope) / slug(name)
        if meta['action'] == 'patch' and not plan.base_dir.is_dir():
            plan.errors.append('raw にスキルの写しがありません: %s' % fwd(plan.base_dir))
            return plan
    else:
        plan.base_dir = plan.skill_dir
    try:
        change = proposal.change()
    except ValueError as exc:
        plan.errors.append('変更内容が読めません: %s' % exc)
        return plan
    if meta['action'] == 'patch':
        _plan_patch(plan, change)
    else:
        _plan_create(plan, change)
    counts = [p.meta.get('evidence_count', 0) for p in wiki.load_patterns(repo, include_archive=True) if p.id in refs]
    minimum = int(cfg.get('min_evidence_for_proposal'))
    if counts and all(isinstance(c, int) and c < minimum for c in counts):
        plan.warnings.append('根拠のパターンがどれも証拠 %d 件未満です' % minimum)
    return plan


def validate_proposal(repo: Path, raw: Path, cfg: Config, proposal_id: str, against: str = 'real',
                      run_id: str | None = None) -> dict[str, Any]:
    """提案の形式と、置換の対象が今の本文にちょうど 1 か所あるかを検査する。"""
    plan = build_plan(repo, raw, cfg, proposal_id, against, run_id)
    result = {'ok': not plan.errors, 'id': proposal_id, 'against': against,
              'target': plan.target.display if plan.target else None,
              'base_dir': fwd(plan.base_dir) if plan.base_dir else None,
              'changed_files': sorted(plan.new), 'errors': plan.errors, 'warnings': plan.warnings}
    if plan.errors:
        raise CheckFailed('validate-proposal', result)
    return result


# ---------------------------------------------------------------- skill-impact と PURPOSE

def _append_impact(journal: _Journal, repo: Path, privacy: Privacy, proposal_id: str, date: str, decision: str,
                   fields: list[tuple[str, str]], block: tuple[str, str] | None = None) -> int:
    """skill-impact.md に 1 項を追記する（道具だけが書く）。伏せた行の数を返す。

    台帳は git 管理なので、書く前に私的情報の検査を掛け、当たった行は伏せ字に置き換える
    （diff の文脈の行は本物のスキルの本文で、ほかの検査を通っていない）。全文は snapshots/ に残る。
    """
    path = repo / IMPACT_FILE
    text = read_text(path) if path.is_file() else '# スキル変更の台帳\n'
    lines = ['', '## %s | %s | %s' % (proposal_id, date, decision)]
    masked = 0
    for key, value in fields:
        shown = privacy.mask(one_line(value))
        masked += 1 if shown != one_line(value) else 0
        lines.append('- %s: %s' % (key, shown))
    if block is not None:
        body, count = _mask_lines(privacy, block[1].rstrip('\n'), diff=block[0] == 'diff')
        masked += count
        fence = fence_for(body)
        lines += ['', fence + block[0], body, fence]
    journal.write(path, (text.rstrip('\n') + '\n' + '\n'.join(lines) + '\n').encode('utf-8'))
    return masked


def _common_fields(proposal: wiki.Proposal) -> list[tuple[str, str]]:
    """台帳の項に共通の行（対象・hosts・種類・対象パターン・engine）。"""
    meta = proposal.meta
    hosts = meta.get('hosts') if isinstance(meta.get('hosts'), list) else []
    patterns = meta.get('patterns') if isinstance(meta.get('patterns'), list) else []
    return [('対象', str(meta.get('target', ''))), ('hosts', ', '.join(map(str, hosts))),
            ('種類', str(meta.get('action', ''))), ('対象パターン', ', '.join(map(str, patterns))),
            ('engine', str(meta.get('engine', '')))]


def _append_section_lines(text: str, title: str, new_lines: list[str]) -> str:
    """'## title' の節の末尾に行を足す。節が無ければ文書の末尾に節ごと足す。"""
    lines = text.rstrip('\n').split('\n')
    start = next((i for i, line in enumerate(lines) if line.strip() == '## ' + title), None)
    if start is None:
        return '\n'.join(lines + ['', '## ' + title] + new_lines) + '\n'
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return '\n'.join(lines[:end] + new_lines + lines[end:]) + '\n'


def _purpose_text(current: str | None, proposal: wiki.Proposal, date: str, summary: str,
                  pattern_names: dict[str, str], privacy: Privacy) -> tuple[str, int]:
    """PURPOSE.md を作るか更新する（Origin・Patterns Addressed・Evolution History）。

    足す行は、書く前に私的情報の検査を掛けて伏せる。(本文, 伏せた行数) を返す。
    """
    refs = [str(p) for p in proposal.meta.get('patterns', [])]
    if current is None:
        current = '# PURPOSE\n\n## Origin\n- %s | %s で wikiskill の管理に入った\n\n## Patterns Addressed\n\n## Evolution History\n' % (
            date, proposal.id)
    added = ['- %s: %s' % (ref, pattern_names.get(ref, '')) for ref in refs if ref not in current]
    history = '- %s | %s | %s' % (date, proposal.id, summary)
    shown = [privacy.mask(line) for line in added + [history]]
    masked = sum(1 for before, after in zip(added + [history], shown) if before != after)
    text = _append_section_lines(current, 'Patterns Addressed', shown[:-1]) if added else current
    return _append_section_lines(text, 'Evolution History', shown[-1:]), masked


def _change_summary(plan: _Plan, change: dict[str, Any]) -> str:
    """何を変えたかを機械的に 1 行にする。"""
    if plan.proposal.meta.get('action') == 'create':
        return 'create: %s を新しく作った' % ', '.join(sorted(plan.new))
    counts: dict[tuple[str, str], int] = {}
    for edit in change.get('edits', []):
        key = (str(edit.get('file')), str(edit.get('op')))
        counts[key] = counts.get(key, 0) + 1
    return 'patch: ' + '、'.join('%s に %s %d 件' % (f, op, n) for (f, op), n in counts.items())


def _diff(rel: str, old: str, new: str) -> str:
    """統合 diff の文字列。"""
    return '\n'.join(difflib.unified_diff(old.split('\n'), new.split('\n'), 'a/' + rel, 'b/' + rel, lineterm=''))


# ---------------------------------------------------------------- apply / reject / rollback

def _require_status(proposal: wiki.Proposal, expected: str) -> None:
    """提案の状態が expected でなければ、不合格として止める。"""
    status = proposal.meta.get('status')
    if status != expected:
        raise CheckFailed('status', {'ok': False, 'id': proposal.id, 'message':
                          '提案の状態が %s ではありません（今は %s）' % (expected, status)})


def _set_status(journal: _Journal, proposal: wiki.Proposal, status: str) -> None:
    """提案の frontmatter の status を書き換える。"""
    journal.write(proposal.path, set_frontmatter_value(proposal.text, 'status', status).encode('utf-8'))


def _fail_and_undo(journal: _Journal, proposal_id: str, action: str, exc: BaseException,
                   snapshot: Path | None = None, new_dir: Path | None = None) -> CheckFailed:
    """途中で失敗したときの後始末。書いた分を戻し、半端なスナップショットを片付けて、不合格の結果を作る。"""
    not_restored = journal.undo()
    if new_dir is not None and new_dir.is_dir() and not any(p.is_file() for p in new_dir.rglob('*')):
        _rmtree(new_dir)
    if snapshot is not None and not not_restored:
        # 戻せなかったファイルがあるときは、適用前の写し（before/）を手で戻せるように残す
        _rmtree(snapshot)
    payload: dict[str, Any] = {
        'ok': False, 'id': proposal_id, 'rolled_back': not not_restored,
        'error': '%s: %s' % (type(exc).__name__, str(exc)[:200]),
        'message': '%s の途中で失敗しました。%s' % (action, (
            '書いた分は元に戻しました（スキル・台帳・提案の状態は実行前のままです）' if not not_restored else
            '元に戻せなかったファイルがあります。適用前の写しは snapshots/%s/before/ にあります' % proposal_id))}
    if not_restored:
        payload['not_restored'] = not_restored
    return CheckFailed(action, payload)


def apply_proposal(repo: Path, raw: Path, cfg: Config, proposal_id: str, today: datetime.date,
                   reason: str = '', commit: bool = True) -> dict[str, Any]:
    """検査を通し、スナップショットを取ってから編集を当てる。スキルの置き場のコミットはしない。

    途中で失敗したら（スキルが書けない、台帳が書けない、など）、書いた分を戻してから不合格で返す。
    """
    privacy = ensure_clean(cfg, reason)
    plan = build_plan(repo, raw, cfg, proposal_id, 'real')
    if plan.errors:
        raise CheckFailed('validate-proposal', {'ok': False, 'id': proposal_id, 'errors': plan.errors})
    proposal = plan.proposal
    _require_status(proposal, 'pending')
    assert plan.skill_dir is not None and plan.target is not None
    skill_dir, snapshot = plan.skill_dir, repo / 'snapshots' / proposal_id
    if snapshot.exists():
        raise CheckFailed('snapshot', {'ok': False, 'id': proposal_id, 'message':
                          'スナップショットが既にあります: %s（前の適用の跡。確かめてから消してください）' % fwd(snapshot)})
    date = today.isoformat()
    change = proposal.change()
    summary = _change_summary(plan, change)
    review_at = (today + datetime.timedelta(days=int(cfg.get('review_after_days')))).isoformat()
    existed = skill_dir.is_dir()
    journal = _Journal()
    masked = 0
    try:
        # 1. 適用前の写し。スキルに触る前に、適用の途中であることを記録しておく
        snapshot.mkdir(parents=True)
        if existed:
            shutil.copytree(skill_dir, snapshot / 'before', ignore=shutil.ignore_patterns('.git'))
        meta: dict[str, Any] = {
            'id': proposal_id, 'target': plan.target.display, 'skill_dir': fwd(skill_dir), 'state': 'applying',
            'action': proposal.meta['action'], 'applied_at': date, 'skill_existed': existed, 'changed': []}
        write_json(snapshot / 'meta.json', meta)
        # 2. PURPOSE.md を計画に足す
        purpose_path = skill_dir / PURPOSE_FILE
        purpose_old = _FileText.read(purpose_path) if purpose_path.is_file() else None
        # create で PURPOSE.md が付いてきたらそれを土台にし、無ければ今あるもの（無ければ新しく作る）
        purpose_base = plan.new.get(PURPOSE_FILE, purpose_old.text if purpose_old else None)
        names = {p.id: str(p.meta.get('name', '')) for p in wiki.load_patterns(repo, include_archive=True)}
        plan.old[PURPOSE_FILE] = purpose_old
        plan.new[PURPOSE_FILE], masked = _purpose_text(purpose_base, proposal, date, summary, names, privacy)
        # 3. 書き込み（一時ファイル → 入れ替え）。適用直後の本文も写しておく（rollback の前に食い違いを確かめるため）
        changed: list[dict[str, Any]] = []
        diffs: list[str] = []
        for rel in sorted(plan.new):
            old = plan.old.get(rel)
            style = old if old is not None else _FileText(text='')
            data = style.encode(plan.new[rel])
            journal.write(skill_dir / rel, data)
            (snapshot / 'after' / rel).parent.mkdir(parents=True, exist_ok=True)
            (snapshot / 'after' / rel).write_bytes(data)
            changed.append({'file': rel, 'existed_before': old is not None, 'after_sha': _sha(data)})
            diffs.append(_diff(rel, old.text if old is not None else '', plan.new[rel]))
        meta.update({'state': 'applied', 'changed': changed})
        write_json(snapshot / 'meta.json', meta)
        # 4. 台帳と提案の状態
        masked += _append_impact(journal, repo, privacy, proposal_id, date, 'applied', _common_fields(proposal) + [
            ('決定', 'applied'), ('理由', reason or '利用者が採用'), ('review_at', review_at), ('変更', summary)],
            ('diff', '\n'.join(diffs)))
        _set_status(journal, proposal, 'applied')
    except _WRITE_ERRORS as exc:
        raise _fail_and_undo(journal, proposal_id, 'apply', exc, snapshot, None if existed else skill_dir) from exc
    committed = git_commit_paths(repo, [proposal.path, repo / IMPACT_FILE],
                                 'chore(wikiskill): apply %s' % proposal_id, commit)
    result = {'ok': True, 'id': proposal_id, 'target': plan.target.display, 'skill_dir': fwd(skill_dir),
              'changed_files': [c['file'] for c in changed], 'snapshot': fwd(snapshot), 'review_at': review_at,
              'skill_dir_git_managed': is_git_repo(skill_dir), 'commit': committed, 'masked_lines': masked,
              'warnings': plan.warnings, 'note': 'スキルの置き場のコミットと push はしていません'}
    if masked:
        result['masked_note'] = '台帳と PURPOSE.md に書く行のうち、私的情報の検査に当たった %d 行を伏せました（全文は snapshots/%s/ にあります）' % (
            masked, proposal_id)
    return result


def reject_proposal(repo: Path, cfg: Config, proposal_id: str, reason: str, today: datetime.date,
                    commit: bool = True) -> dict[str, Any]:
    """提案を却下し、同じ提案を繰り返さないよう全内容と理由を台帳に残す。"""
    if not reason.strip():
        raise UsageError('--reason に見送る理由を書いてください')
    privacy = ensure_clean(cfg, reason)
    proposal = _load(repo, proposal_id)
    _require_status(proposal, 'pending')
    journal = _Journal()
    try:
        masked = _append_impact(journal, repo, privacy, proposal_id, today.isoformat(), 'rejected',
                                _common_fields(proposal) + [('決定', 'rejected'), ('理由', reason)],
                                ('markdown', proposal.text))
        _set_status(journal, proposal, 'rejected')
    except _WRITE_ERRORS as exc:
        raise _fail_and_undo(journal, proposal_id, 'reject', exc) from exc
    committed = git_commit_paths(repo, [proposal.path, repo / IMPACT_FILE],
                                 'chore(wikiskill): reject %s' % proposal_id, commit)
    return {'ok': True, 'id': proposal_id, 'status': 'rejected', 'commit': committed, 'masked_lines': masked}


def _load(repo: Path, proposal_id: str) -> wiki.Proposal:
    """提案を ID で読む。無ければ UsageError。"""
    try:
        path = wiki.proposal_path(repo, proposal_id)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    if not path.is_file():
        raise UsageError('提案がありません: %s' % proposal_id)
    return wiki.load_proposal(path)


def _newer_applied(repo: Path, proposal: wiki.Proposal) -> list[str]:
    """同じ対象に、この提案より後に適用されて、まだ取り消されていない提案の ID。"""
    target = str(proposal.meta.get('target', ''))
    order: list[str] = []  # 今も適用されている提案を、適用の順に
    for entry in wiki.load_impact(repo):
        if entry.fields.get('対象') != target:
            continue
        if entry.decision == 'applied':
            order = [i for i in order if i != entry.proposal_id] + [entry.proposal_id]
        elif entry.decision == 'rolled-back':
            order = [i for i in order if i != entry.proposal_id]
    return order[order.index(proposal.id) + 1:] if proposal.id in order else []


def _do_rollback(journal: _Journal, repo: Path, proposal: wiki.Proposal, force: bool) -> dict[str, Any]:
    """スナップショットからスキルを戻す。今の本文が適用直後と違えば、差分を示して止まる。"""
    snapshot = repo / 'snapshots' / proposal.id
    meta = read_json(snapshot / 'meta.json')
    if not isinstance(meta, dict):
        raise CheckFailed('snapshot', {'ok': False, 'id': proposal.id, 'message': 'スナップショットがありません: %s' % fwd(snapshot)})
    newer = _newer_applied(repo, proposal)
    if newer:
        # スナップショットはファイルを丸ごと戻すので、あとから適用した変更も消えてしまう
        raise CheckFailed('rollback', {'ok': False, 'id': proposal.id, 'newer_applied': newer, 'message':
                          '同じスキルに、あとから適用した提案があります。先に %s を取り消してください（新しい順に戻します）' % '、'.join(reversed(newer))})
    skill_dir = Path(meta['skill_dir'])
    mismatches: list[dict[str, str]] = []
    for item in meta['changed']:
        current = skill_dir / item['file']
        if current.is_file() and _sha(current.read_bytes()) == item['after_sha']:
            continue
        after = (snapshot / 'after' / item['file']).read_bytes().decode('utf-8', 'replace').replace('\r\n', '\n')
        now = current.read_bytes().decode('utf-8', 'replace').replace('\r\n', '\n') if current.is_file() else ''
        mismatches.append({'file': item['file'], 'diff': _diff(item['file'], after, now)})
    if mismatches and not force:
        raise CheckFailed('rollback', {'ok': False, 'id': proposal.id, 'mismatches': mismatches, 'message':
                          '適用のあとにスキルが書き換えられています。差分を確かめ、戻してよければ --force を付けてください'})
    for item in meta['changed']:
        current = skill_dir / item['file']
        if item['existed_before']:
            journal.write(current, (snapshot / 'before' / item['file']).read_bytes())
        else:
            journal.remove(current)
    return {'skill_dir': fwd(skill_dir), 'restored': [c['file'] for c in meta['changed']], 'forced': bool(mismatches),
            'skill_existed': bool(meta.get('skill_existed', True))}


def _remove_created_skill(done: dict[str, Any]) -> None:
    """create で作ったスキルを取り消したあと、空になったフォルダを片付ける。"""
    skill_dir = Path(done['skill_dir'])
    if not done.pop('skill_existed') and skill_dir.is_dir() and not any(p.is_file() for p in skill_dir.rglob('*')):
        _rmtree(skill_dir)


def rollback_proposal(repo: Path, cfg: Config, proposal_id: str, today: datetime.date, force: bool = False,
                      reason: str = '', commit: bool = True) -> dict[str, Any]:
    """適用済みの提案を取り消す。途中で失敗したら、戻しかけた分を取り消す前の状態に戻す。"""
    privacy = ensure_clean(cfg, reason)
    proposal = _load(repo, proposal_id)
    _require_status(proposal, 'applied')
    journal = _Journal()
    try:
        done = _do_rollback(journal, repo, proposal, force)
        _append_impact(journal, repo, privacy, proposal_id, today.isoformat(), 'rolled-back',
                       _common_fields(proposal) + [
                           ('決定', 'rolled-back'), ('理由', reason or '利用者が取り消し'),
                           ('備考', '適用後の書き換えごと戻した（--force）' if done['forced'] else 'スナップショットから戻した')])
        _set_status(journal, proposal, 'rolled-back')
    except _WRITE_ERRORS as exc:
        raise _fail_and_undo(journal, proposal_id, 'rollback', exc) from exc
    _remove_created_skill(done)
    committed = git_commit_paths(repo, [proposal.path, repo / IMPACT_FILE],
                                 'chore(wikiskill): rollback %s' % proposal_id, commit)
    return {'ok': True, 'id': proposal_id, 'status': 'rolled-back', **done, 'commit': committed,
            'skill_dir_git_managed': is_git_repo(Path(done['skill_dir']).parent),
            'note': 'スキルの置き場のコミットと push はしていません'}


# ---------------------------------------------------------------- 見直し

def review_due(repo: Path, today: datetime.date, include_all: bool = False) -> list[dict[str, Any]]:
    """review_at を過ぎた適用済みの提案。対象パターンの証拠が適用日より後に増えたか（再発）を付ける。"""
    patterns = {p.id: p for p in wiki.load_patterns(repo, include_archive=True)}
    latest: dict[str, wiki.ImpactEntry] = {}
    closed: set[str] = set()
    for entry in wiki.load_impact(repo):
        if entry.decision == 'applied':
            latest[entry.proposal_id] = entry
            closed.discard(entry.proposal_id)
        elif entry.decision in ('review', 'rolled-back'):
            closed.add(entry.proposal_id)
    due: list[dict[str, Any]] = []
    for proposal_id, entry in latest.items():
        review_at = entry.fields.get('review_at', '')
        if proposal_id in closed or not review_at:
            continue
        if not include_all and review_at > today.isoformat():
            continue
        refs = [r.strip() for r in entry.fields.get('対象パターン', '').split(',') if r.strip()]
        details = []
        for ref in refs:
            pattern = patterns.get(ref)
            rows = pattern.evidence() if pattern else []
            details.append({'id': ref, 'status': pattern.meta.get('status') if pattern else 'missing',
                            'new_evidence': sum(1 for row in rows if row[0] > entry.date)})
        due.append({'id': proposal_id, 'target': entry.fields.get('対象', ''), 'applied': entry.date,
                    'review_at': review_at, 'patterns': details,
                    'recurrences': sum(d['new_evidence'] for d in details)})
    return sorted(due, key=lambda d: d['review_at'])


def record_review(repo: Path, cfg: Config, proposal_id: str, verdict: str, note: str, today: datetime.date,
                  force: bool = False, commit: bool = True) -> dict[str, Any]:
    """見直しの結果を台帳に追記する。revert は rollback も行う。"""
    if verdict not in ('keep', 'revise', 'revert'):
        raise UsageError('--verdict は keep / revise / revert のどれかです')
    privacy = ensure_clean(cfg, note)
    proposal = _load(repo, proposal_id)
    if not any(e.proposal_id == proposal_id and e.decision == 'applied' for e in wiki.load_impact(repo)):
        raise CheckFailed('review', {'ok': False, 'id': proposal_id, 'message': '適用の記録が台帳にありません'})
    paths: list[Path | str] = [repo / IMPACT_FILE]
    result: dict[str, Any] = {'ok': True, 'id': proposal_id, 'verdict': verdict}
    date = today.isoformat()
    journal = _Journal()
    done: dict[str, Any] | None = None
    try:
        if verdict == 'revert':
            _require_status(proposal, 'applied')
            done = _do_rollback(journal, repo, proposal, force)
            _append_impact(journal, repo, privacy, proposal_id, date, 'rolled-back', _common_fields(proposal) + [
                ('決定', 'rolled-back'), ('理由', '見直しで revert')])
            _set_status(journal, proposal, 'rolled-back')
            paths.append(proposal.path)
        _append_impact(journal, repo, privacy, proposal_id, date, 'review', _common_fields(proposal) + [
            ('決定', 'review'), ('見直し', verdict), ('メモ', note or '-')])
    except _WRITE_ERRORS as exc:
        raise _fail_and_undo(journal, proposal_id, 'record-review', exc) from exc
    if done is not None:
        _remove_created_skill(done)
        result.update(done)
    result['commit'] = git_commit_paths(repo, paths, 'chore(wikiskill): review %s (%s)' % (proposal_id, verdict), commit)
    return result

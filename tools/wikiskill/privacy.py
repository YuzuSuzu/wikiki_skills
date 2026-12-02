# tools/wikiskill/privacy.py
"""私的情報の検査とマスク（禁止語・メール・電話・キーらしい文字列）、guard と privacy の本体。

当たった語そのものは、どの出力にも出さない（ファイルと行番号と種類だけ）。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import Config
from .util import CheckFailed, UsageError, git, is_git_repo

MASK = '[伏せ字]'
# 禁止語の一覧が読めないときに、変更をすべて戻すフォルダ
GUARDED_DIRS = ('wiki/', 'proposals/', 'reports/', 'inbox/')

# 末尾のラベルは英字だけ（`package@1.2.3` のような版の指定をメールアドレスと取り違えないため）
_EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9-])')
_PHONE_RE = re.compile(
    r'(?<![\w-])(?:0\d{1,4}-\d{1,4}-\d{3,4}|0[5789]0\d{8}|\+81[\d-]{9,13})(?![\w-])')
_KEY_RES = (
    re.compile(r'\bsk-[A-Za-z0-9_-]{20,}'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9]{30,}'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{30,}'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}'),
    re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{10,}'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}'),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
)
# 「token = 値」の形。値は英字と数字が混ざった長い文字列だけを当てる（識別子を拾わないため）
_ASSIGN_RE = re.compile(
    r'(?i)\b(?:api[_-]?key|secret|token|passwd|password|bearer)\b["\']?\s*[:=]\s*["\']?([A-Za-z0-9_\-+/=]{24,})')


def _looks_like_secret(value: str) -> bool:
    """英字と数字がそれぞれ 4 つ以上混ざっていれば、キーらしいとみなす。"""
    return sum(c.isdigit() for c in value) >= 4 and sum(c.isalpha() for c in value) >= 4


class Privacy:
    """禁止語の一覧と決まった形（メール・電話・キー）で、文字列を検査・マスクする。"""

    def __init__(self, words: list[str] | None) -> None:
        """禁止語の一覧（読めなかったときは None）から検査器を作る。"""
        self.loaded: bool = words is not None
        cleaned = sorted({w for w in (words or []) if len(w) >= 2}, key=len, reverse=True)
        self._deny: re.Pattern[str] | None = (
            re.compile('|'.join(re.escape(w) for w in cleaned), re.IGNORECASE) if cleaned else None)

    def mask(self, text: str) -> str:
        """当たった箇所を伏せ字に置き換える。"""
        if not text:
            return text
        for pattern in _KEY_RES:
            text = pattern.sub(MASK, text)
        text = _ASSIGN_RE.sub(lambda m: m.group(0).replace(m.group(1), MASK)
                              if _looks_like_secret(m.group(1)) else m.group(0), text)
        text = _EMAIL_RE.sub(MASK, text)
        text = _PHONE_RE.sub(MASK, text)
        if self._deny is not None:
            text = self._deny.sub(MASK, text)
        return text

    def kinds_in_line(self, line: str) -> list[str]:
        """1 行に当たった検査の種類（denylist / email / phone / key）。"""
        kinds: list[str] = []
        if self._deny is not None and self._deny.search(line):
            kinds.append('denylist')
        if _EMAIL_RE.search(line):
            kinds.append('email')
        if _PHONE_RE.search(line):
            kinds.append('phone')
        if any(p.search(line) for p in _KEY_RES) or any(
                _looks_like_secret(m.group(1)) for m in _ASSIGN_RE.finditer(line)):
            kinds.append('key')
        return kinds

    def find(self, text: str) -> list[tuple[int, str]]:
        """(行番号, 種類) の一覧。語そのものは返さない。"""
        hits: list[tuple[int, str]] = []
        for number, line in enumerate(text.split('\n'), 1):
            for kind in self.kinds_in_line(line):
                hits.append((number, kind))
        return hits


def load_privacy(cfg: Config) -> Privacy:
    """禁止語の一覧を読む（UTF-8、1 行 1 語、# は注釈、BOM 付きも可）。読めなければ loaded=False。"""
    path = cfg.denylist_path
    if path is None:
        return Privacy(None)
    try:
        with open(path, 'r', encoding='utf-8-sig') as fh:
            words = [line.strip() for line in fh]
    except (OSError, UnicodeDecodeError):
        return Privacy(None)
    return Privacy([w for w in words if w and not w.startswith('#')])


def _scan_file(privacy: Privacy, path: Path) -> dict[str, Any] | None:
    """ファイル 1 つを検査する。当たりがあれば {lines, kinds}、無ければ None。"""
    try:
        text = path.read_bytes().decode('utf-8', 'replace')
    except OSError:
        return None
    hits = privacy.find(text)
    if not hits:
        return None
    return {'lines': sorted({n for n, _ in hits}), 'kinds': sorted({k for _, k in hits})}


def _require_git(repo: Path) -> None:
    """git のリポジトリでなければ UsageError。"""
    if not is_git_repo(repo):
        raise UsageError('git のリポジトリではありません: %s' % repo)


def run_privacy(repo: Path, cfg: Config) -> dict[str, Any]:
    """追跡対象（これから追跡されるものを含む）の全ファイルを検査する。戻さない。"""
    _require_git(repo)
    privacy = load_privacy(cfg)
    code, out, err = git(repo, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    if code != 0:
        raise UsageError('git ls-files に失敗しました: ' + err.strip()[:200])
    files = sorted({p for p in out.split('\0') if p})
    hits: list[dict[str, Any]] = []
    checked = 0
    for rel in files:
        path = repo / rel
        if not path.is_file():
            continue
        checked += 1
        found = _scan_file(privacy, path)
        if found:
            hits.append({'file': rel, **found})
    result = {'ok': privacy.loaded and not hits, 'denylist_loaded': privacy.loaded, 'files': checked, 'hits': hits}
    if not privacy.loaded:
        result['message'] = '禁止語の一覧が読めません（denylist_path か WIKI_PRIVATE_DIR を確かめてください）'
    if not result['ok']:
        raise CheckFailed('privacy', result)
    return result


def _changed_entries(repo: Path) -> list[tuple[str, str, str | None]]:
    """git の変更の一覧。[(状態, パス, 改名前のパス)]。"""
    code, out, err = git(repo, 'status', '--porcelain', '-z', '--untracked-files=all')
    if code != 0:
        raise UsageError('git status に失敗しました: ' + err.strip()[:200])
    parts = out.split('\0')
    entries: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        status, path = item[:2], item[3:]
        old: str | None = None
        if 'R' in status or 'C' in status:
            old = parts[i] if i < len(parts) else None
            i += 1
        entries.append((status, path, old))
    return entries


def _revert(repo: Path, path: str, old: str | None) -> str:
    """変更を元に戻す。HEAD にあれば復元（restored）、新規なら削除（deleted）。"""
    in_head = git(repo, 'cat-file', '-e', 'HEAD:' + path)[0] == 0
    if in_head:
        git(repo, 'checkout', 'HEAD', '--', path)
        action = 'restored'
    else:
        git(repo, 'rm', '-q', '--cached', '--ignore-unmatch', '--', path)
        target = repo / path
        if target.is_file():
            target.unlink()
        action = 'deleted'
    if old and git(repo, 'cat-file', '-e', 'HEAD:' + old)[0] == 0:
        git(repo, 'checkout', 'HEAD', '--', old)
    return action


def run_guard(repo: Path, cfg: Config) -> dict[str, Any]:
    """git の変更のうち、検査に当たったファイルを元に戻す。

    禁止語の一覧が読めないときは、wiki・proposals・reports・inbox の変更をすべて戻して不合格にする。
    """
    _require_git(repo)
    privacy = load_privacy(cfg)
    entries = _changed_entries(repo)
    reverted: list[dict[str, Any]] = []
    checked = 0
    for status, path, old in entries:
        if not privacy.loaded:
            if path.startswith(GUARDED_DIRS) or (old or '').startswith(GUARDED_DIRS):
                reverted.append({'file': path, 'action': _revert(repo, path, old), 'reason': 'denylist-unreadable'})
            continue
        target = repo / path
        if not target.is_file():
            continue  # 削除だけの変更は検査するものが無い
        checked += 1
        found = _scan_file(privacy, target)
        if found:
            reverted.append({'file': path, 'action': _revert(repo, path, old), **found})
    result = {'ok': privacy.loaded, 'denylist_loaded': privacy.loaded, 'checked': checked, 'reverted': reverted}
    if not privacy.loaded:
        result['message'] = '禁止語の一覧が読めないため、wiki・proposals・reports・inbox の変更をすべて戻しました'
        raise CheckFailed('guard', result)
    return result

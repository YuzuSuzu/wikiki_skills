# tools/wikiskill/util.py
"""共通の小道具（例外、日時、ファイル、frontmatter、git）。"""
from __future__ import annotations

import datetime
import json
import re
import subprocess
from pathlib import Path
from typing import Any


class UsageError(Exception):
    """使い方・設定の誤り。終了コード 2。payload は JSON に足して出す（候補の一覧など）。"""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        """メッセージと、JSON に足して出す payload を持つ。"""
        super().__init__(message)
        self.payload: dict[str, Any] = payload or {}


class CheckFailed(Exception):
    """検査の不合格。終了コード 1。payload は JSON にして出す。"""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        """メッセージと、JSON に足して出す payload を持つ。"""
        super().__init__(message)
        self.payload: dict[str, Any] = payload or {}


# ---------------------------------------------------------------- 日時

def now_utc() -> datetime.datetime:
    """今の時刻（UTC）。"""
    return datetime.datetime.now(datetime.timezone.utc)


def iso_utc(dt: datetime.datetime) -> str:
    """datetime を 'YYYY-MM-DDTHH:MM:SSZ' にする。"""
    return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


_TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$')


def ts_key(value: Any) -> str | None:
    """ログの timestamp を、UTC の 'YYYY-MM-DDTHH:MM:SS'（文字列の大小で比べられる形）にする。

    解釈できないときは None。
    """
    if not isinstance(value, str):
        return None
    m = _TS_RE.match(value.strip())
    if not m:
        return None
    base = m.group(1) + 'T' + m.group(2)
    tz = m.group(4)
    if tz in (None, 'Z', '+00:00', '+0000'):
        return base
    try:
        sign = 1 if tz[0] == '+' else -1
        digits = tz[1:].replace(':', '')
        delta = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])) * sign
        local = datetime.datetime.strptime(base, '%Y-%m-%dT%H:%M:%S') - delta
        return local.strftime('%Y-%m-%dT%H:%M:%S')
    except (ValueError, IndexError):
        return None


def key_to_dt(key: str) -> datetime.datetime:
    """ts_key の形の文字列を UTC の datetime にする。"""
    return datetime.datetime.strptime(key[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=datetime.timezone.utc)


def parse_user_time(value: str) -> datetime.datetime:
    """--since / --until の値（ISO の日時か日付）を UTC の datetime にする。"""
    key = ts_key(value)
    try:
        if key:
            return key_to_dt(key)
        return datetime.datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
    except ValueError as exc:
        raise UsageError('日時の形式が正しくありません: %s' % value) from exc


def parse_date(value: Any) -> datetime.date | None:
    """'YYYY-MM-DD' を date にする。解釈できなければ None。"""
    try:
        return datetime.datetime.strptime(str(value), '%Y-%m-%d').date()
    except ValueError:
        return None


# ---------------------------------------------------------------- ファイル

def read_text(path: Path | str) -> str:
    """UTF-8（BOM 付きも可）で読み、改行を LF にそろえて返す。"""
    with open(path, 'r', encoding='utf-8-sig', newline='') as fh:
        return fh.read().replace('\r\n', '\n')


def write_text(path: Path | str, text: str) -> None:
    """UTF-8・LF で書く。親フォルダが無ければ作る。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(text)


def read_json(path: Path | str, default: Any = None) -> Any:
    """JSON を読む。ファイルが無ければ default。"""
    try:
        with open(path, 'r', encoding='utf-8-sig') as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def write_json(path: Path | str, data: Any) -> None:
    """JSON を整形して書く。"""
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def fwd(path: Path | str) -> str:
    """表示・記録用に、区切りを / にそろえる。"""
    return str(path).replace('\\', '/')


def slug(value: str) -> str:
    """フォルダ名・ファイル名に使える形にする（scope の ':' などを '-' に置き換える）。"""
    out = re.sub(r'[^A-Za-z0-9._-]+', '-', str(value)).strip('-.')
    return out or 'x'


def clip(text: str | None, limit: int) -> str:
    """limit 字を超えたら切って印を付ける。"""
    if not text:
        return ''
    if len(text) <= limit:
        return text
    return text[:limit] + '…（%d 字を省略）' % (len(text) - limit)


def clip_middle(text: str, limit: int) -> str:
    """limit 字を超えたら、頭と末尾を残して中を省く。結果は limit 字以内。"""
    if len(text) <= limit:
        return text
    marker = '\n\n…（中略: %d 字）…\n\n' % (len(text) - limit)
    keep = max(limit - len(marker), 0)
    head = int(keep * 0.6)
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail else '')


# ---------------------------------------------------------------- frontmatter

def _parse_value(raw: str) -> Any:
    """frontmatter の値 1 つを解く（JSON 風の list / dict、引用符、整数、真偽）。"""
    value = raw.strip()
    if value == '':
        return ''
    if value[0] in '[{':
        try:
            return json.loads(value)
        except ValueError:
            if value[0] == '[' and value.endswith(']'):
                inner = value[1:-1].strip()
                if not inner:
                    return []
                return [item.strip().strip('"\'') for item in inner.split(',')]
            return value
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
        return value[1:-1]
    if re.fullmatch(r'-?\d+', value):
        return int(value)
    if value in ('true', 'false'):
        return value == 'true'
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, int]:
    """(dict, 本文, frontmatter の行数) を返す。frontmatter が無ければ (None, text, 0)。"""
    lines = text.split('\n')
    if not lines or lines[0].strip() != '---':
        return None, text, 0
    for i in range(1, len(lines)):
        if lines[i].strip() == '---':
            data: dict[str, Any] = {}
            for line in lines[1:i]:
                if not line.strip() or line.lstrip().startswith('#') or ':' not in line:
                    continue
                key, _, raw = line.partition(':')
                data[key.strip()] = _parse_value(raw)
            return data, '\n'.join(lines[i + 1:]), i + 1
    return None, text, 0


def set_frontmatter_value(text: str, key: str, value: str) -> str:
    """frontmatter の 1 項を書き換える（無ければ末尾に足す）。"""
    lines = text.split('\n')
    if not lines or lines[0].strip() != '---':
        raise ValueError('frontmatter がありません')
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == '---'), None)
    if end is None:
        raise ValueError('frontmatter が閉じていません')
    new_line = '%s: %s' % (key, value)
    for i in range(1, end):
        if lines[i].split(':', 1)[0].strip() == key:
            lines[i] = new_line
            return '\n'.join(lines)
    lines.insert(end, new_line)
    return '\n'.join(lines)


def format_frontmatter(pairs: list[tuple[str, Any]]) -> str:
    """[(key, value)] を frontmatter の文字列にする。list と dict は JSON で 1 行に書く。"""
    out = ['---']
    for key, value in pairs:
        if isinstance(value, bool):
            text = 'true' if value else 'false'
        elif isinstance(value, (list, dict)):
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = str(value)
        out.append('%s: %s' % (key, text))
    out.append('---')
    return '\n'.join(out) + '\n'


def fence_for(text: str) -> str:
    """text を囲んでも壊れないコードフェンス（text の中の最長の ` の並びより長い）を返す。"""
    longest = max((len(m.group(0)) for m in re.finditer(r'`+', text)), default=0)
    return '`' * max(3, longest + 1)


# ---------------------------------------------------------------- git

def git(repo: Path | str, *args: str) -> tuple[int, str, str]:
    """git を実行して (終了コード, stdout, stderr) を返す。git が無ければ (127, '', 理由)。"""
    try:
        proc = subprocess.run(
            ['git', '-C', str(repo), '-c', 'core.quotepath=false', *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as exc:
        return 127, '', str(exc)
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')


def is_git_repo(repo: Path | str) -> bool:
    """repo が git の作業ツリーの中か。"""
    code, out, _ = git(repo, 'rev-parse', '--is-inside-work-tree')
    return code == 0 and out.strip() == 'true'


def rel_to_repo(repo: Path, path: Path | str) -> str:
    """repo からの相対パス（/ 区切り）。"""
    target = Path(path)
    if target.is_absolute():
        target = target.relative_to(repo)
    return target.as_posix()


def git_commit_paths(repo: Path, paths: list[Path | str], message: str, enabled: bool = True) -> dict[str, Any]:
    """paths だけを add して 1 コミットにする。結果を dict で返す（失敗しても例外にしない）。"""
    if not enabled:
        return {'committed': False, 'reason': '--no-commit'}
    if not is_git_repo(repo):
        return {'committed': False, 'reason': 'git のリポジトリではありません'}
    rel = [rel_to_repo(repo, p) for p in paths]
    existing = [p for p in rel if (repo / p).exists()]
    if existing:
        code, _, err = git(repo, 'add', '--', *existing)
        if code != 0:
            return {'committed': False, 'reason': 'git add に失敗しました: ' + err.strip()[:200]}
    code, out, _ = git(repo, 'status', '--porcelain', '--', *rel)
    if code == 0 and not out.strip():
        return {'committed': False, 'reason': '変更がありません'}
    code, _, err = git(repo, 'commit', '-q', '-m', message, '--', *rel)
    if code != 0:
        return {'committed': False, 'reason': 'git commit に失敗しました: ' + err.strip()[:200]}
    return {'committed': True, 'message': message, 'files': rel}

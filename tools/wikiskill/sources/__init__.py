# tools/wikiskill/sources/__init__.py
"""ログの種類（log.type）の登録表。

新しい種類を足すときは、このフォルダに `<type>.py` を 1 つ置き（`scan(ctx) -> HostResult` と
`render(episode, max_records, mask) -> str` を持たせる）、下の REGISTRY に 1 行足す。
"""
from __future__ import annotations

from types import ModuleType

from . import claude_code, codex, notes

REGISTRY: dict[str, ModuleType] = {
    'claude-code': claude_code,
    'codex': codex,
    'notes': notes,
}


def known_types() -> tuple[str, ...]:
    """設定の log.type に書ける種類。"""
    return tuple(REGISTRY)

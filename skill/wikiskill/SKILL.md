---
name: wikiskill
description: Use when スキルの失敗・成功のパターンを貯める Wiki と、スキルの修正案（wikiskill）を扱うとき。「wikiskill の提案を見せて」「スキルの提案を確認」「さっきの〇〇スキルは失敗だった」「〇〇はうまくいった」「wikiskill を今すぐ回して」「wikiskill の状況は」で起動。
---
# wikiskill

`C:\work\wikiskill\AGENTS.md` を読み、依頼に合う「操作」の節（review / feedback / run / status）に従う。運用ルールの正本は AGENTS.md だけで、ここには書かない。

- 道具: `python C:\work\wikiskill\tools\wikiskill.py <サブコマンド>`（どのフォルダからでも呼べる）
- host は今動いているエージェントから決める: Claude Code なら `claude-code`、Codex なら `codex`
- スキル本体を書き換える `apply` と `rollback` は、利用者がその提案を名指しで採用・取り消しと言ったときだけ実行する

# このリポジトリの AI エージェント向けルール

## 禁止事項

- X・Threads への自動投稿、API 投稿、ブラウザ操作による投稿を実装しない。
- 人間の承認ゲートを外さない。`publish` は `approved` のみ受け付け、承認記録・内容のハッシュ・規約検査を毎回確かめる。`queue import` は `pending` のみ受け付ける。どちらにも迂回用のオプションを設けない。
- シークレット、`.env`、実運用の `queue/`・`outbox/`・`metrics/*.csv` をコミットしない。
- 実行時依存に Python 標準ライブラリ以外を追加しない。
- note 記事の有料部分と編集メモを下書きに入れない。公開範囲・無料かどうか・広告の有無を確定できない記事は、エラーか広告ありとして扱う。

## 状態遷移

`pending → approved → posted`、または `pending → rejected`。`edit` と `notify` は pending のみ。`publish` は approved のみ。`mark-posted` には投稿先の URL が必要（Threads 向けの `note` は Threads の投稿 URL、それ以外は X の投稿 URL）。プレースホルダ（見解、note 記事 URL）が残る下書きは原則承認しない。

## コマンド

`cert daily`、`qa weekly`、`ai-hub import`、`ai-radar weekly`、`note daily/draft`、`queue list/show/edit/approve/reject/mark-posted/import`、`notify`、`publish`、`metrics add/judge/analyze`。`metrics judge` のプランは `A` / `B` だけで、note の記録（`N`）を混ぜない。Actions の artifact は `queue import <dir>` でローカルへ取り込む。1件でも `pending` 以外や不正な内容があれば全件を拒否し、`history` は引き継がない。既存 ID を上書きしない。

## ディレクトリ

- `src/sns_draft_queue/`: CLI と下書き生成、承認、通知、公開用ファイル、判定の実装。
- `tests/fixtures/`: 外部入力を模した固定データ。`tests/`: 自動テスト。
- `examples/demo/{queue,discord,x,metrics}/`: 架空のデモ出力。
- `examples/real/{queue,discord,x}/`: 2026-11-01 の実データによる出力。
- `queue/`, `outbox/`, `metrics/metrics.csv`: ローカル実運用データ。Git 対象外。
- `.github/workflows/`: CI と手動の下書き生成。Actions のキューは一時的。

## 必須チェック

変更後は以下をすべて通す。デモ出力を変更した場合は `bash scripts/demo.sh` も通す。

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run python scripts/scan_secrets.py && uv run pytest
bash scripts/demo.sh
```

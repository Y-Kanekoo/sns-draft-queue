# sns-draft-queue

IT資格「1日1問」（プランB）、QA 週刊ダイジェスト（プランA）、note 記事のティーザー（プランN）などの SNS 下書きを生成し、人間の承認後に X（note は Threads も）の投稿画面リンクとコピー用テキストを出す CLI です。実行時依存は Python 標準ライブラリだけです。

## なぜ自動投稿しないか

投稿内容の確認、独自の見解の追加、規約上の判断を人間が行えるようにするためです。X API、Threads API、自動投稿は実装していません。Discord Webhook は一方向の通知です。承認は CLI で行います。将来 Bot を追加する場合も承認ゲートを維持してください。

## 全体フロー

```text
cert-study / qa-radar / ai_tool_hub / ai-radar / note 記事 → 下書き生成 → queue/*.json (pending)
                                      ↓ notify
                              Discord / outbox
                                      ↓ 人間が確認・編集
                              approve / reject
                                      ↓ approved のみ
                              publish → X / Threads intent + コピー用テキスト
                                      ↓ 人間が X / Threads で投稿
                              mark-posted → metrics add / judge / analyze
```

## インストール

Python 3.11 以上と [uv](https://docs.astral.sh/uv/) を用意します。

```sh
uv sync --group dev
cp config.example.toml config.toml
uv run sns-queue --help
uv run python -m sns_draft_queue --help
```

`config.toml` は任意です。未作成なら同梱の既定値を使います。広告設定が黙って既定値に落ちるのを防ぐため、次の場合はエラーにします: `--config` で指定したファイルがない（`config.toml` を明示した場合も含む）、`config.toml` がリンク切れのシンボリックリンクである、`config.example.toml` にないキーがある、値の型が違う。アプリ URL、UTM、ハッシュタグ、表記、指標基準はここで変更できます。

`config.example.toml` をコピーした `config.toml` には、コピーした時点の値が残ります。以前の版からコピーしたものを使っている場合、`display.original_label` は古い文言のままなので、必要なら `config.example.toml` に合わせて更新してください。`display.cert_url_style` は、書かれていなければ既定の `"ssr"` になります。

## 使い方

```sh
uv run sns-queue cert daily --source ~/Projects/cert-study --exam all --date 2026-11-01
uv run sns-queue qa weekly --feed https://y-kanekoo.github.io/qa-radar/feed.xml --week-end 2026-11-01 --top 5
uv run sns-queue qa weekly --db ~/Projects/qa-radar/data/articles.db --week-end 2026-11-01
uv run sns-queue ai-hub import --input ./sns_queue.json
uv run sns-queue ai-radar weekly --feed https://y-kanekoo.github.io/ai-radar/feed.xml --week-end 2026-11-01 --top 5
uv run sns-queue note daily --source ~/Projects/note-kapibara-ai --date 2027-01-02
uv run sns-queue queue list --status pending
uv run sns-queue queue list --status pending --kind ai-hub
uv run sns-queue queue show <id>
uv run sns-queue queue edit <id>
uv run sns-queue notify --pending
uv run sns-queue queue approve <id> --note "確認済み"
uv run sns-queue queue reject <id> --reason "今回は見送り"
uv run sns-queue publish <id>
uv run sns-queue queue mark-posted <id> --url https://x.com/example/status/123
```

キューの保存先を変える場合は、`sns-queue --queue-dir <dir> <コマンド>` または `<コマンド> --queue-dir <dir>` を指定します（`cert daily`、`qa weekly`、`ai-hub import`、`ai-radar weekly`、`note draft`、`note daily`、`queue *`、`notify`、`publish` に対応。`metrics` では指定できません）。`--queue-dir` を変えても `outbox/` と `metrics/` の出力先は変わりません。

cert 下書き JSON は `posts` が問題スレッド、`answer_posts` が解答投稿群です。解答は最初の問題投稿へのリプ欄、または翌日に人が投稿します。問題は見出し・問題文・選択肢・自作アプリリンク・ハッシュタグを可能な限り1投稿に詰めます。解答は正解・解説・選択肢ごとの一言・AIラベルをまとめます。各投稿は X の重み付き280字以内です。試験別の既定タグは FE `#基本情報技術者試験`、AP `#応用情報技術者試験`、JSTQB `#JSTQB` と共通の `#1日1問` で、`config.toml` の `display.hashtags` で変更できます。

`queue list` は1件を1行で、ID、状態、種別の順に表示します。`--kind` で `cert` / `qa` / `ai-hub` / `ai-radar` / `note` に絞り込めます。`cert` は問題 ID、`ai-hub` はツールの ID、`note` は記事のスラッグを行末に添えます（60文字まで）。改行や制御文字は `\n` のように可視化します。

`queue edit` は `$EDITOR` で投稿文を開きます。cert は `posts` と `answer_posts` を含む JSON オブジェクト、QA や note などは投稿文の JSON 配列です。保存時に両方の文字数を再検証します。QA の `ひとこと:（ここに自分の見解を書く）` を自分の言葉に置き換えるまで承認できません。例外として `--allow-placeholder` を指定できますが、原則は見解を追記してください。note/ブログ用 Markdown は下書き JSON の `meta.note_markdown` に入ります。`queue edit` で QA 投稿文を変えると、Markdown も投稿文から更新されます。

出力例（短縮）:

```text
問題 1: 【FE 1日1問】…
A. …
B. …
自作の学習アプリ: https://…
#基本情報技術者試験 #1日1問
解答 1（リプ欄/翌日用）: 【解答】D
…
※問題はAIの支援で作成し、人手で検証しています
```

### 問題ページへのリンク（cert_url_style）

cert 下書きのリンク先は `config.toml` の `display.cert_url_style` で選びます。どちらも `utm_*` を付け、`apps` の URL にあるほかのクエリは残し、`#` 以降は取り除きます。

| 値 | リンク先 | 用途 |
| --- | --- | --- |
| `"ssr"`（既定） | `https://<アプリ>/q/<問題ID>?utm_source=…` | 問題ごとのページ。X のカードに問題の内容が出る |
| `"app"` | `https://<アプリ>?utm_source=…` | 学習アプリのトップ。問題ページを使えないときの退避先 |

`"ssr"` で投稿する前に、次を確認してください。このツールはリンク先に接続して確かめません。

1. 最初の投稿は、`cert-study` の3つの Worker（FE / AP / JSTQB）に問題ページ対応版をデプロイしてから始めます。未対応のまま投稿すると、X に汎用のカードがキャッシュされることがあります。
2. 承認前に下書きの `/q/<問題ID>` をブラウザで開き、**その問題が表示される**ことを確かめます。問題ページ未対応の版も HTTP 200 を返すため、ステータスコードだけでは判定できません。
3. 新しい問題が本番に未反映のときや、Worker を古い版に戻したときは、`cert_url_style = "app"` に切り替えます。設定は新しく作る下書きだけに効くため、作成済みの `pending` は `queue edit` で URL を直してください。

### AIツール紹介（ai-hub）と AI 週刊レーダー（ai-radar）

`ai-hub import` は `ai_tool_hub` が書き出した JSON（配列または `{"items": [...]}`）を取り込みます。

```json
[
  {
    "id": "tool-a-pricing",
    "text": "公式の料金表をもとに3プランを比較しました。",
    "url": "https://example.org/hub/tool-a",
    "source_urls": ["https://example.org/official/pricing"],
    "has_affiliate": true,
    "hashtags": ["#PR", "#AIツール"],
    "channel": "x",
    "scheduled_date": "2026-11-03"
  }
]
```

- 必須は `id`（または `slug`）と `text`（または `body`）だけです。`url` とハッシュタグは本文になければ末尾に足します。`scheduled_date` は下書きの日付になるだけで、予約投稿はしません。
- `使ってみた`、`買ってよかった`、`実際に毎日使っています`、`絶対稼げる`、`完全放置で` を含む項目は却下します。「使ってみました」「絶対に稼げる」などの活用や、`使って・みた` のように記号や空白で区切った表記も対象です。「使ってみたい」のような願望は却下しません。
- `is_pr` か `has_affiliate` が true、または `display.sponsored = true` なら、`#PR`、`#広告`、`【PR】`、行頭の `PR` などの広告表記が必要です。なければ却下します。長文を分割するときは、表記のない投稿の先頭に `#PR` を足します。
- 同じ `id` か同じ投稿文の下書きがあれば、却下済みや投稿済みでもスキップします。`channel` が `x` / `twitter` 以外の項目もスキップします。
- 却下が1件でもあれば理由を標準エラーに出し、終了コード1を返します。その場合も、問題のない項目は `pending` で保存します。
- URL は認証情報を含まない HTTP(S) だけを受け付けます。
- `queue approve` でも、編集後の文面に対して禁止表現と投稿ごとの広告表記を検査し、違反があれば承認しません（`ai-radar` の下書きも対象）。`publish` でも同じ検査をやり直します。機械で判定できるのは上記の表現だけなので、内容は人が確認してください。

`ai-radar weekly` は RSS の URL かローカルの XML ファイルから週刊の下書きを作ります。期間と記事の選び方は `qa weekly` と同じです。記事には出所と元の URL を付け、`ひとこと` を書くまで承認できません。UTM は計測できる自サイト（`config.toml` の `ai_radar.site_url`）のリンクだけに付け、元記事の URL は変更しません。リンクが HTTP(S) でない記事は警告を出して除外します。`display.sponsored = true` なら全投稿の先頭に `PR` を付けます。記事タイトルに禁止表現が含まれると承認できないため、`queue edit` で直してください。

フィード取得の保護は `qa weekly` と `ai-radar weekly` で共通です。フィードは 5 MiB までで、DTD を含むものは拒否します。URL を指定した場合は、転送先も含めて内部ネットワークのアドレス（IPv4 プライベート・NAT64・IPv4 互換/変換・サイトローカル・Teredo 等）に接続しません。記事リンクが HTTP(S) でない項目は警告を出して除外します（`qa weekly --db` の SQLite 入力も読み取り専用で開き、不正な日時を拒否し、不正なリンクは同様に除外します）。ただし Python 標準ライブラリの範囲での検査のため、名前解決と接続の間の DNS リバインディング、および環境変数 `http_proxy` / `https_proxy` 経由の転送は制限対象外です。

### note 記事のティーザー（note）

`note draft` と `note daily` は、改稿済みの note 記事（`articles/<スラッグ>/revised.md`）から、X または Threads 向けのスレッド下書きを作ります。

```sh
uv run sns-queue note draft --article 016 --source ~/Projects/note-kapibara-ai --note-url https://note.com/<ユーザー>/n/<記事>
uv run sns-queue note draft --article ./articles/016-example/revised.md --hook-style number --cta-slot profile
uv run sns-queue note daily --source ~/Projects/note-kapibara-ai --channel threads
```

| オプション | 値 | 内容 |
| --- | --- | --- |
| `--hook-style` | `problem` / `number` / `checklist` | 1件目の型。`daily` の既定は `auto` で、日付ごとに順に切り替える。数値を含む要点がない記事では、`draft` の `number` はエラー、`auto` は次の型に進む |
| `--cta-slot` | `reply`（既定）/ `profile` / `none` | 記事への案内の置き方。`reply` は最終投稿に URL、`profile` はプロフィールへの誘導、`none` は案内なし |
| `--channel` | `x`（既定）/ `threads` | 投稿先。同じ記事から両方の下書きを作れる |
| `--note-url` | HTTP(S) URL | `reply` のときだけ指定できる（`draft` のみ）。省略すると `（ここにnote記事URLを貼る）` が入り、書き換えるまで承認できない |

- **公開部分だけを使います。** 有料記事は `――ここから有料エリア――` の形の行より前だけを読みます。次の記事はエラーにします: 境界線のない有料記事、境界線のある無料記事、価格の行がない・複数ある記事、`---` で始まる記事（YAML frontmatter）、閉じていない HTML コメントを含む記事、5 MiB を超える記事、UTF-8 でない記事。
- **無料と扱うのは、価格の表記全体が `無料` または `無料（0円、全文公開）` の形のときだけです。** `一部無料` や `無料→980円` は有料として扱います。`note daily` が選ぶのは無料記事だけで、その投稿先で未使用のものをスラッグの昇順に使います。読み取れない記事は警告を出して除外し、候補がなくなればエラーで終了します。
- **広告表記は、ないと確認できたときだけ省きます。** `【広告表記】本記事にはアフィリエイトリンクは含まれていません。` のように、広告がないことだけを述べた1文があれば広告なしとします。表記の行がない記事や、ほかの文が続く記事は広告ありとみなし、全投稿の先頭に `PR` を付けます。この判定だけは有料部分も含む全文で行いますが、有料部分の文面は下書きに入りません。
- **要点は「結論」「まとめ」などの直下の箇条書きから最大3件です。** 3件に満たなければ、公開部分のほかの箇条書き、段落の順に、記事に出てくる順で補います（保持するのは6件まで。4件目以降は `number` の候補にだけ使います）。「出典」「確認した範囲」「次回の予告」「参考」は使いません。文を省略したときは末尾に `…` を付けます。
- **リンクを置けるのは `reply` の最終投稿だけです。** ほかの投稿では `skill.md` のような自動リンクになる文字列のドットを全角 `．` に置き換え、承認時と `publish` 時にも検査します。
- Threads 向けは、X の280字に加えて500字の上限も検査します。Threads は絵文字を UTF-8 のバイト数で数えるため、このツールも絵文字を3〜4字以上として安全側に数えます。`publish` は `https://www.threads.com/intent/post?text=...` を出力し、`mark-posted` には Threads の投稿 URL を指定します。

**投稿する前に、note 記事が公開済みであることを確認してください。** このツールは記事の公開状態を調べません。下書きを作れても、記事が公開済みとは限りません。`publish` の案内文にも同じ注意を表示します。

### Discord Webhook

```sh
export DISCORD_WEBHOOK_URL='https://discord.com/api/webhooks/...'
uv run sns-queue notify --pending
```

Discord のチャンネル設定 → 連携サービス → ウェブフック → 新しいウェブフックで作成し、URL を環境変数に設定します。公開リポジトリや設定ファイルには入れません。環境変数がなければ `outbox/discord/<id>.md` と `.json` に送信予定内容を書きます。メッセージは2000字以内に分け、メンションを無効化します。Webhook URL は出力しません。Webhook は承認ボタンではありません。Discord 上で確認した後、CLI の `queue approve` を実行します。

### 30日検証

```sh
uv run sns-queue metrics add --plan B --date 2026-11-01 --impressions 320 --app-uu 8 --bookmarks 4 --post-id <id>
uv run sns-queue metrics add --plan A --date 2026-11-01 --impressions 350 --followers 40
uv run sns-queue metrics add --plan B --date 2026-11-02 --impressions 300 --link-clicks 12 --conversions 1
uv run sns-queue metrics judge --plan B --start 2026-11-01 --days 30 --today 2026-11-30
uv run sns-queue metrics judge --plan A --start 2026-11-01 --json
```

プランBはアプリ流入 UU 合計 200 以上 **かつ** 表示数のある投稿の平均 300 以上で GO。プランAは期間末までの最新フォロワー数 150 以上 **または** 平均表示数 300 以上で GO。保存率 1% は参考値です。期間中は `PENDING`、データがなければ `NO_DATA`、期間終了後の未達は `NO-GO`。終了コードは順に 0/1/2/3 です。`--json` は機械可読形式です。

`--link-clicks` と `--conversions` は任意です。どちらかの記録が期間内にあれば、`judge` にクリック数、成約数、クリック率（クリック÷表示）、成約率（成約÷クリック）を表示し、`--json` に `monetization` を加えます。率は分子と分母の両方を記録した行だけで計算します。GO/NO-GO の基準には影響しません。旧形式の CSV もそのまま使え、これらの値を初めて記録したときに列を末尾へ追加します。既存の `metrics.csv` は UTF-8 BOM（`utf-8-sig`）に対応し、読み込み・追記の直前に見出し（`date` と `plan` が必須）とファイル全体の CSV 引用符整合性（`strict=True`）を検証します。末尾改行がないファイルへの追記時は自動で改行を補います。

#### 投稿の属性ごとの集計（metrics analyze）

```sh
uv run sns-queue metrics add --plan N --date 2027-01-02 --impressions 420 --bookmarks 9 --likes 15 --link-clicks 20 --conversions 2 --revenue-jpy 1960 --hook-style checklist --cta-slot reply --post-hour-jst 20 --post-id <id>
uv run sns-queue metrics analyze --plan N --start 2027-01-01 --end 2027-01-31
uv run sns-queue metrics analyze --sort-by ctr --min-samples 5 --json
```

note の投稿は `--plan N` で記録します。`metrics judge` が受け付けるのは `A` と `B` だけなので、`N` の行を増やしても GO/NO-GO の判定は変わりません。

`metrics analyze` は CSV を読むだけで、フック型（`hook_style`）、CTA の配置（`cta_slot`）、時間帯（4時間ごと）、時刻ごとに集計します。

- **順位を付けるのは、並べ替えに使う指標の記録が `--min-samples` 件（既定3、1以上）以上ある区分だけです。** 投稿数ではなく、その指標を記録した行数で数えます。足りない区分は参考として分けて表示します。平均の分母も、その指標を記録した行だけです。
- 既定の `--sort-by auto` は、成約 → クリック → 保存 → 表示の順に見て、条件を満たす区分が2つ以上ある最初の指標を使います（なければ1つ以上ある指標）。使った指標名は結果に表示します。
- 同じ値の区分は、記録件数の多い順、投稿数の多い順、区分名の昇順で並べます。
- 属性が空欄の行は、その集計の区分には入れず、「属性なし」（JSON は `untagged_rows`）の件数に数えます。合計には含めます。
- **集計結果は相関であり因果関係を示すものではありません。** 記事の内容や曜日の違いは取り除いていません。
- CSV に不正な値や列数の合わない行があれば、そのレコードが始まる行番号を示して終了コード1で終わります。サンプル不足は正常な結果として終了コード0です。`--min-samples` に0以下を指定すると終了コード2です。

追加した5列（`likes`、`hook_style`、`cta_slot`、`post_hour_jst`、`revenue_jpy`）はすべて任意です。既存の CSV には、初めて値を記録したときに列を末尾へ足します。以前の版からの変更点は次のとおりです。

- 見出しと列数が合わない行は、`judge` と `add` でも拒否します。末尾の任意列だけが欠けた行も対象です。空行は従来どおり読み飛ばします。
- 記録できる値の上限は 10^12 です。
- オプション名の省略形 `--li` と `--post` は、候補が複数になり使えなくなりました。`--link-clicks` と `--post-id` を省略せずに書いてください。

`examples/demo/metrics/metrics.csv` は **架空のデモ値** で、A と B の各30日分を収録しています。同ディレクトリに B の GO、A の NO-GO、途中日の PENDING をそれぞれテキストと `--json` で保存しています。実測値には使わないでください。表示数の平均など未入力の項目はテキスト表示で「未記録」と示します。

## GitHub Actions

CI は Actions 画面から手動で実行したときだけ、lint、型、秘密情報スキャン（`scripts/scan_secrets.py`）、テストを確認します。`drafts` は Actions 画面から **Run workflow** を押した場合だけ動きます。`Y-Kanekoo/cert-study` を checkout し、JST の日付を指定して下書きを生成します。`DISCORD_WEBHOOK_URL` シークレットがあれば Discord に通知します。schedule はコメントアウトしており、有効化はユーザー判断です。

Actions の `queue/` は一時ランナー上の artifact で、過去の問題 ID や承認履歴を保持しません。**推奨運用はローカル実行**です。ローカルの `queue/` が使用済み問題の履歴を持ちます。Actions を使った場合は、artifact `sns-drafts` をダウンロードして展開し、次の順に進めます。既存 ID は上書きせず、import は取込件数とスキップ件数を表示します。取り込めるのは `pending` の下書きだけです。全件を検証してから保存し、ほかの状態や不正な内容のファイルが1件でもあれば、何も取り込まずにエラーで終了します。`history` は引き継がず、取り込みの記録から始めます。

```sh
uv run sns-queue queue import ~/Downloads/sns-drafts/queue
uv run sns-queue queue list --status pending
uv run sns-queue queue show <id>
uv run sns-queue queue approve <id> --note "内容を確認済み"
uv run sns-queue publish <id>
```

`publish` は `approved` のみを受け付け、X（Threads 向けの note は Threads）の intent とコピー用 md/html を `outbox/x/` に出します。投稿後は `queue mark-posted` で URL を記録します。

### 承認の確認

`queue approve` は、承認した内容（ID、種別、`meta`、`posts`、`answer_posts`）の SHA-256 を `history` に残します。`publish` は次をすべて確かめ、1つでも満たさなければファイルを作らず終了コード1を返します。

- `history` の最後が正しい形式の承認記録で、そのハッシュが現在の内容と一致する
- 投稿が空でなく、各投稿が X の重み付き280字以内である（Threads 向けの note は500字以内も）
- note の `channel` と `cta_slot` が決められた値で、リンクを置けない投稿に自動リンクがない
- 見解や note 記事 URL のプレースホルダが残っていない（`--allow-placeholder` で承認した記録がある場合は警告を出して続行）
- 禁止表現と広告表記の検査に、現在の `config.toml` の設定で合格する

次の場合は手作業が必要です。

- **承認し直す**: ハッシュを残す前の版で承認した下書きや、承認後に JSON を書き換えた下書きは `publish` できません。`queue/<id>.json` の `status` を `"pending"` に戻し、`queue show` で内容を確認してから `queue approve` を実行します。
- **バックアップから復元する**: `queue import` では承認済みや投稿済みの下書きを戻せません。自分の `queue/` のバックアップを `queue/` へ直接コピーします。

ハッシュは書き換えの見落としを防ぐためのもので、署名ではありません。`queue/` に書き込める人がハッシュごと作り直した場合は検出できません。

## 規約・法令とコンテンツ

- X の [Automation rules](https://help.x.com/en/rules-and-policies/x-automation) と [Original Content Rewards](https://help.x.com/en/using-x/original-content-rewards) の最新条件を投稿前に確認してください。後者では自動的に作成**または**投稿されたコンテンツを報酬対象外としています。人間が独自性と正確さを確認して投稿します。
- 案件・広告の場合は `config.toml` の `display.sponsored = true` に設定し、先頭に `PR` を付けます。表示要否は [消費者庁のステルスマーケティング規制](https://www.caa.go.jp/policies/policy/representation/fair_labeling/stealth_marketing/) を確認してください。
- AI 支援と人手検証の表記を解答投稿・図解メモに含めます。IPA/JSTQB とは無関係のオリジナル問題である旨も明記します。IPA の[過去問題利用条件](https://www.ipa.go.jp/shiken/mondai-kaiotu/index.html)は公表済み問題の利用を認めていますが、著作権と出典明記などの留意点があります。JSTQB の[公開資料](https://www.jstqb.jp/)も個別条件を確認してください。このツールが扱うのは `cert-study` の `verified` かつ `original` の選択式問題だけです。
- QA 記事はタイトル、出所、リンクと自分の短い見解だけを紹介し、本文は転載しません。引用が必要な場合は個別に引用要件と原著者の利用条件を確認してください。

## 設計判断

- 日付による選定は SHA-256 の順位で固定し、過去の全状態のキューにある問題 ID を避けます。使い切った試験だけ再利用します。同じ日付でもキューに新しい下書きが増えれば候補集合が変わります。
- `--exam all` は日付の通算日数を3で割った余りで FE/AP/JSTQB を循環します。
- X の URL は23文字、ASCII は1、非 ASCII（半角カナや記号・絵文字を含む）は2として数えます。cert の生成時だけ、静的 ASCII TLD 表を使ってスキームなしドメイン（例: コードや SQL 中の `x.read` や `t.ID`）の自動リンクも23文字以上として保守的に計上します。`ü.de` のようなラテン拡張文字（U+00C0〜U+024F）のラベルと、`合計-t.ID` のように日本語などの直後に `-` や `.` が続く場合も対象です（既定の `weighted_length` や非 cert 経路の挙動は変えません）。cert は段落ブロックを順に貪欲に詰め、280を超える段落だけ `。` で文分割します。コードブロックは字下げを保ったまま行境界で分割します。長い単文は URL・書記素境界を保って分割します。標準ライブラリのみでの近似のため、実在しない TLD を含むスキーム付き URL（例: `http://example.com.aa/abc/def`）、IP アドレス直打ち URL（例: `http://127.0.0.1:8080/admin`）、英数字直後の URL、非 ASCII の IDN TLD のみを持つスキームなしドメイン、ラテン文字以外のラベルや結合文字（NFD）を含むスキームなしドメインには `twitter-text` との差が残ります。実際の X 画面でも最終確認してください。
- QA の期間は Asia/Tokyo の暦日で末日を含む7日です。日本語を優先し、英語も混ぜ、同一ソースは最大2件、タグの重複を減点する決定的な貪欲選定です。RSS に言語情報がない場合はタイトル文字種で推定します。
- QA の記事1件はXの1投稿とし、長いタイトルは投稿側だけ末尾を省略記号に置き換えます。ブログ用 Markdown には元のタイトルを残します。
- `metrics add` は1行を1投稿・1計測として記録します。UU は各行の合計で、重複ユーザーの排除は計測元で行う想定です。空欄の表示数は平均から除き、フォロワーは期間内の最新値を使います。
- `PENDING` の必要表示数ペースは残り期間に1日1投稿を続ける前提で計算します。
- GitHub Actions の一時ランナーのキューは実運用の承認履歴にならないため、artifact の持ち帰りを必須にしました。

## 出典

- 問題データとテスト用フィクスチャ: [Y-Kanekoo/cert-study](https://github.com/Y-Kanekoo/cert-study) の `content/{fe,ap,jstqb}`。同リポジトリのオリジナル問題から各試験の数問を同じ構造でコピーしています。
- ニュースデータ: [Y-Kanekoo/qa-radar](https://github.com/Y-Kanekoo/qa-radar) の公開 RSS と SQLite。
- 既定の30日判定基準: 2026-10-31 の調査レポート（依頼者提供）。

`scripts/demo.sh` はフィクスチャで一連の操作を一時ディレクトリで実行し、`examples/demo/{queue,discord,x,metrics}/` にサンプルを保存します。`examples/real/{queue,discord}/` は 2026-11-01 に `~/Projects/cert-study` と公開 RSS から生成した実データのサンプルです（queue は承認前の状態）。`examples/real/x/` は、出力例を作るためにその cert 下書きを一時ディレクトリで承認して `publish` したもので、実際の投稿はしていません。Webhook は使っていません。`UV_CACHE_DIR` を設定した場合、demo.sh はその値を尊重します。

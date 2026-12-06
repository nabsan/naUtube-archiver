# naUtube-archiver 基本設計・実装指示書

- 版: 0.3 / 2026-12-03
- 対象: Windows 11 / VS Code Codex
- 開発ルート: `S:\tools\codex\naUtube-archiver\`
- 運用ルート: `F:\youtube_archiver_root\`
- GitHub: 後日ユーザーが作成・指定する。現時点では remote の作成・push を行わない。

## 1. 目的と確定要件

PC内の動画を Google main アカウントに紐づく指定 YouTube チャンネルへ、1本ずつ非公開でアップロードする。ユーザーがフォルダで大まかに仕分けし、分類・撮影情報をタイトル、説明、タグ、非公開再生リストへ反映する。動画・再生リストは private 固定。公開チャンネルへの誤投稿を防ぐ。有料 API・クラウドサーバ・AI 解析は初期版で使用しない。元動画は削除せず移動する。YouTube は原本バックアップではない。

日次上限は10本程度と想定するが固定しない。上限に達したら正常停止し翌日以降に再開する。上限を回避する複数アカウント・プロジェクトの切替は禁止。

## 2. ディレクトリ

```text
S:\tools\codex\naUtube-archiver\
  AGENTS.md
  HARNESS_GUIDE.md
  README.md
  pyproject.toml
  .gitignore
  docs/
    design.md
    decisions.md
    operations.md
  src/nautube_archiver/
    __init__.py
    cli.py
    config.py
    scanner.py
    metadata.py
    auth.py
    youtube.py
    resumable.py
    repository.py
    workflow.py
    fileops.py
    logging_setup.py
  config_examples/
    config.yaml
    categories.yaml
  scripts/
    run.ps1
    register_task.ps1
  tests/
    unit/
    integration/
  .venv/

F:\youtube_archiver_root\
  income/
    dance/2026/イベント名/
    家族日常/
    お誕生日会/
    旅行/
    未分類/
  done/
  error/
  logs/
  config/
    config.yaml
    categories.yaml
    client_secrets.json
    token.json
    upload_history.db
    run.lock
```

運用ルートを CLI `--root` または `--income` で変更可能にする。後者の場合 income の親を運用ルートとし、兄弟ディレクトリを使用する。両方の矛盾指定は拒否。初期化は明示的な init コマンドで行い、存在しないドライブや誤ったルートを勝手に代替しない。運用ルートは Git 管理外。フォルダ階層は done/error に維持する。シンボリックリンク・ジャンクションは追跡しない。

## 3. 技術構成

Python 3.12、SQLite（標準 sqlite3）、PyYAML（safe_load）、google-auth / google-auth-oauthlib / google-api-python-client、必要に応じ google-auth の AuthorizedSession による再開可能 REST 転送、pytest。FFprobe は任意依存。Windows PowerShell とタスクスケジューラ。依存バージョンは実装時に検証して固定。Python パッケージ名は `nautube_archiver`、アプリ表示名は `naUtube-archiver`。

## 4. 設定例（実値はユーザーが設定）

```yaml
youtube:
  channel_id: null # 必須。UC... をユーザーが確認して設定
  account_label: main
  privacy_status: private
  made_for_kids: null # ユーザーが内容に応じて指定。未設定時は実アップロード不可
source:
  recursive: true
  extensions: [.mp4, .mov, .avi, .m4v, .mts, .m2ts, .mkv, .wmv, .mpg, .mpeg, .3gp]
  stable_seconds: 120
upload:
  parallelism: 1
  max_uploads_per_day: null
  interval_seconds: 30
  max_retries: 3
  chunk_mib: 8
  limit_cooldown_hours: 24
  processing_poll_seconds: 60
  processing_wait_minutes: 30
metadata:
  default_category: dance
  auto_year_tags: true
  auto_season_tags: true
  auto_year_playlist: true
  use_ffprobe: true
playlist:
  auto_create: true
  privacy_status: private
  max_per_video: 3
logging:
  level: INFO
  retention_days: 365
```

設定の private 以外の値、parallelism != 1 は拒否する。設定値は提案初期値。実行時にスキーマ検証。認証ファイル・状態 DB・ログ・動画を Git や Codex の外部サービスへ送らない。Windows ACL で実行ユーザーに限定し、トークン・セッション URI をログに出さない。

## 5. 認証と初期設定

1. ユーザーが Google Cloud プロジェクトを作成し YouTube Data API v3 を有効化する。Desktop app OAuth クライアントを作成し JSON を config に配置する。課金サービスは有効化しない。
2. `auth` コマンドでブラウザを起動し main アカウントと目的のチャンネルを選択する。OAuth scope は動画・再生リスト操作を満たす `https://www.googleapis.com/auth/youtube.force-ssl` を候補とし、実装時に各メソッドの許可 scope を照合する。
3. `channels.list(mine=true)` で ID と名称を表示し、ユーザーが config に明示指定する。認証時・毎回の run 開始時に照合し、不一致なら変更系 API を一切呼ばない。アップロード応答でも channelId と private を検証する。
4. OAuth 外部アプリ Testing 状態の refresh token は通常7日で期限切れになる。長期運用に必要な公開ステータス・同意画面・検証要件はユーザーと確認する。OAuth アプリの公開状態と動画の公開範囲は別物。認証期限切れは停止し再認証を案内する。
5. 子ども向け指定は動画ごとの対象視聴者に基づきユーザーが設定する（出演者の年齢だけで推定しない）。初期設定または metadata.yaml で明示する。

## 6. 分類とメタデータ

手動フォルダ仕分けを主体とする。income 直下は dance を既定にするが、未認識のサブフォルダは未分類として扱う。フォルダ別設定例:

```yaml
categories:
  dance:
    tags: [dance, ダンス]
    hashtags: [dance, ダンス]
    playlists: [ダンス]
  家族日常:
    tags: [家族日常, family]
    hashtags: [家族日常]
    playlists: [家族の思い出]
  お誕生日会:
    tags: [お誕生日会, birthday]
    hashtags: [お誕生日会]
    playlists: [お誕生日会, 家族の思い出]
  旅行:
    tags: [旅行]
    hashtags: [旅行]
    playlists: [旅行]
  未分類:
    playlists: [未分類]
```

各フォルダに任意の `metadata.yaml` を置ける。祖先から子へ継承し、個別の `DSC_0123.MOV.metadata.yaml` を最高優先度とする。

```yaml
title_prefix: '2026 のんのこ祭り'
description: 'ダンスステージの記録'
tags: [kpop, のんのこ祭り]
hashtags: [kpop, のんのこ祭り]
playlists: [ダンス, 2026年 ダンス, のんのこ祭り2026]
recording_date: '2026-09-20'
# made_for_kids: false # 実際の対象視聴者を確認して指定する
```

単一値は個別 > 最も近いフォルダ > 祖先 > フォルダ分類・抽出情報 > 既定。配列は重複除去して結合、明示的な置換機能も設ける。再生リスト上限を超えたら明示設定を優先し dry-run に警告を表示。撮影日時は明示指定 > FFprobe の信頼可能な情報 > ファイル名 > フォルダ名 > 不明。曖昧な日付やタイムゾーンを推測しない。Windows 作成日時は使わない。年・季節タグは確定日付がある場合のみ付与（春3–5、夏6–8、秋9–11、冬12–2月）。

タイトルは prefix + ファイル名を基本にし、説明欄にユーザーの備考とハッシュタグを記載。非公開動画のコメント欄は使わない。内部タグは snippet.tags、説明欄は snippet.description、撮影日は recordingDetails.recordingDate（API仕様に合う形式）、公開範囲は status.privacyStatus。APIの文字数・タグ長制限を検証し、超過時は警告と決定的な短縮を行う。ローカルの絶対パスや認証情報を YouTube に送らない。日付・イベント等の自動反映結果は dry-run で確認可能。

## 7. ワークフローと障害復旧

```text
scan -> stable check -> SHA-256 -> plan metadata -> persist pending
 -> create/resume session -> transfer -> persist video_id immediately
 -> verify channel/private/processing -> ensure playlists
 -> write result JSON -> move to done -> mark DONE
```

- 単一プロセスロックを OS の排他機構で確保する。古いロックファイルの存在だけで判断しない。起動時に未完了状態を先に復旧する。
- スキャンは再帰・決定的な順序（既定はパス順）で行う。サイズ・更新日時を比較しコピー中の動画を除外。拡張子対象外は無視しログへ。SHA-256 はストリーミング計算。転送前後の変更を検出したら停止・要確認。
- 1ファイルずつ処理し、再開可能セッション URI を転送前に永続化。HTTP 308 と Range を処理し、再開時はサーバーに受信位置を問い合わせる。期限切れや最終応答消失で成否不明なら UNKNOWN とし、無条件で新規アップロードしない。
- 説明欄にアプリ固有の非機密な archive_id（UUID）を付与し、成否不明時の照合補助にする。自チャンネルの uploads playlist / videos.list から照合。結果が見つからないだけで未登録と断定しない。人の確認後にのみ再送許可。
- video_id 保存後は動画の再アップロード禁止。処理状態を videos.list で確認し、成功かつ private を確認後に再生リストを設定。処理が長引けば income に残し、次回は確認だけ再開。
- 再生リストは対象チャンネルの private リストのみ使用し、ID をキャッシュ。同名複数や公開リストは自動選択しない。作成・追加の応答消失時は一覧で照合し、重複作成を避ける。登録済み項目を再追加しない。
- 重複ハッシュは同じチャンネル内で照合。既存の動画が private かつ処理成功であることを確認し、必要な再生リストを追加して done へ。確認できなければ要確認。タイトル等を無断で変更しない。
- 移動前に動画ID・結果・移動先を DB に保存し、結果 JSON を一時ファイルから確定する。移動先の既存ファイルを上書きしない（衝突時は SHA-256/UUID サフィックスで一意化）。同一ボリューム内の移動を使用し、移動後の存在・サイズ等を確認して DONE を記録。クラッシュ時は元/先の存在とハッシュで復旧し、両方存在または両方欠落は要確認。個別 metadata は動画と対応を維持して移動、共通 metadata.yaml は income に残す。

### エラー分類

|事象|処置|
|---|---|
|正常完了|done へ移動、次へ|
|破損・動画形式不正・確定した動画処理失敗|error へ移動、理由 JSON、次へ|
|動画固有の恒久エラー|error へ移動、次へ|
|uploadLimitExceeded|income に残す、停止時刻と next_retry_at を保存、正常終了。既定24時間後以降|
|quotaExceeded / dailyLimitExceeded|income に残す、米国太平洋時間の次の午前0時以降に再開|
|429 / rateLimitExceeded / 5xx / 通信断|Retry-After 優先、指数バックオフ＋ジッター、上限後は income のまま延期|
|認証・権限・チャンネル不一致・非公開不一致|全体停止、ユーザー確認。公開範囲異常は重大障害として通知|
|成否不明|UNKNOWN、income に残す。照合または手動解決|
|再生リスト・移動・DB 書込失敗|income に残す、済んだ API 操作を繰り返さない。DB障害は全体停止|
|ディスク未接続・アクセス不可|全体停止。フォルダを別ドライブに生成しない|

## 8. SQLite 状態管理

`files`: id, channel_id, relative_path, size, mtime, sha256, archive_id, state, video_id, resumable_uri, uploaded_bytes, metadata_json, destination_path, retry_count, next_retry_at, last_error, created_at, updated_at。

`playlists`: channel_id, logical_name, playlist_id, privacy_status, verified_at。

`playlist_jobs`: file_id, playlist_id, state, playlist_item_id, last_error（組合せ一意）。

`runs`: run_id, started_at, ended_at, stop_reason, counters, next_retry_at。

`api_usage`: date_pt, method, estimated_units, calls。Google Cloud の実測とは異なる推計。

状態: PENDING / UPLOADING / UNKNOWN / UPLOADED / VERIFYING / PLAYLIST_PENDING / MOVE_PENDING / DONE / ERROR_PENDING / ERROR / RETRY_WAIT。RETRY_WAIT は復帰先状態も保存。DB トランザクション、スキーマ migration、バックアップを実装。API 呼び出しと DB 更新は単一トランザクションにできないため、完全な exactly-once は保証しない。

YouTube API 由来のデータについては Developer Policies の保存・更新・削除要件を実装前に確認し、必要な更新や認可失効時の削除に対応する。ローカル動画やローカルハッシュは別扱い。

## 9. 結果ファイル・ログ

成功時 `done/<相対パス>.youtube.json` に archive_id、video_id、視聴URL、元ファイル名、SHA-256、撮影日、公開範囲、処理日時、タイトル、登録再生リストIDを記録（APIデータ保持要件に従う）。error には `.error.json` にエラー分類・HTTP status/reason・発生時刻・再処理可否を記録。秘密情報は含めない。

`logs/YYYYMMDD.log` に日本時間、run_id、ファイル相対パス、状態遷移、進捗、成功/失敗/延期数、停止理由を記録。個人動画名が含まれるのでアクセス制限。日次ローテーション。終了コード: 0=正常・上限到達・空、1=システム障害、2=設定不備、3=認証/安全停止、4=ロック取得不可（案）。個別エラー件数は終了サマリーに記録。

## 10. CLI・定期実行

以下は実装予定のインターフェースで、まだ実行可能なコードではない。

```powershell
$root = 'F:\youtube_archiver_root'
python -m nautube_archiver --root $root init
python -m nautube_archiver --root $root auth
python -m nautube_archiver --root $root status
python -m nautube_archiver --root $root run --dry-run
python -m nautube_archiver --root $root run --max-files 1
python -m nautube_archiver --root $root run
```

`dry-run` は変更系 API・ファイル移動・状態変更をしない。`doctor` でパス、権限、依存、OAuth状態、チャンネルを検査。`reconcile` は未確定アップロードの照合、`retry` は明示指定された error の再投入を計画・実行（既存動画IDを保持）。

Windows タスクスケジューラは毎日 07:00 JST を既定案とし、起動し損ねたタスクを後から実行する設定、重複起動禁止、絶対パスの Python/スクリプト、同じ Windows ユーザーを使用。翌日実行時に next_retry_at 未到達なら停止。24時間待機のため次の07:00を飛ばす可能性があるので、追加の定期起動（例: 2時間毎）を選択可能とし、DBの停止期限を厳守。PCが停止中は処理できない。F: がネットワーク割当ならタスク実行ユーザーから見えるか検証。登録はユーザー承認後。

## 11. API上限・費用

公式資料の現行既定値は動画アップロード100回/日、検索100回/日、他メソッド共通10,000 units/日。実際はプロジェクトの Cloud Console で確認。チャンネル固有の上限は別で10本とは保証されない。再生リスト作成・追加は各50 units として計画し実装時に最新表を再確認。余裕を残す停止閾値を設定可能にする。課金による自動拡張は行わない。電気代・通信費は別。

## 12. テスト・受入基準

- 一時ディレクトリと fake YouTube API で自動テスト。実運用 F: や実 Google アカウントを自動テストで使わない。
- 正常1本、複数順次、空、コピー中、同一ハッシュ、同名衝突、日本語パス、長いパス、ジャンクション、ドライブ切断。
- private 固定、チャンネル不一致で変更APIゼロ、誤設定拒否、子ども向け指定未設定で停止。
- 上限発生時に対象を income に残し翌日再開、永続 cooldown、429/5xx、認証失効、処理失敗。
- 転送中断・再開、最終応答消失、video_id 保存直後のクラッシュ、再生リスト追加直後のクラッシュ、移動前後のクラッシュ、DB障害。重複アップロードを防ぐ。
- metadata 継承、撮影日不明、季節、タグ重複、再生リスト上限・同名・公開リスト拒否。
- 実機受入はユーザーの承認後、非機密のテスト動画1本で開始し、YouTube Studio で private・処理・再生リスト、F: の done、結果 JSON を確認する。

## 13. Codex Supervisor への指示

1. 開発・運用パスを read-only で確認し、既存ファイルや上位 AGENTS.md / harness ガイドを尊重。アクセス不可なら具体的な制約を報告。無断で権限を緩めない。
2. この設計書を `docs/design.md` に置く。未確定事項を `docs/decisions.md` に明記し、実装計画と受入テストを作成する。
3. Worker は scanner/metadata、SQLite/fileops、OAuth/API/resumable、CLI/運用/テストの単位で担当を分割。共有インターフェースを先に合意し、競合編集を避ける。
4. Supervisor は Worker の差分とテスト結果をレビューし、障害復旧・安全性・重複防止を重点検証。不足のみ再委任。実行コマンド、テスト結果、残課題を報告。
5. 段階: P0=骨格/config/ドライラン、P1=状態管理・ファイル移動・fake API、P2=OAuth/実API、P3=分類・再生リスト、P4=定期運用・障害テスト。各段階でテストを通す。
6. Git は既存 repo を確認し、なければローカル init を提案。remote は後日設定。`.gitignore` で token、client secrets、DB、ログ、動画、実設定、.venv、キャッシュを除外。実 credential を読み出して報告しない。実アップロード、F: への本番変更、タスク登録はユーザー承認を得てから。

## 14. 未確定事項

- main の対象チャンネルID・名称、OAuth設定、実際のチャンネル上限、API割当、子ども向け指定。
- S: / F: の実在・種類・Codex sandbox と Windows タスクの権限。
- 再生リストの最終構成、実行時間、既定カテゴリ dance、FFprobe の有無。上記は変更可能な設計初期値。
- GitHub repository URL は後日指定。
- AI分類、GUI、原本削除、公開動画投稿は対象外。実装と実機テストはまだ行っていない。

## 15. 公式資料

- https://developers.google.com/youtube/data/getting-started
- https://developers.google.com/youtube/data/determine_quota_cost
- https://developers.google.com/youtube/data/reference/rest/v3/videos/insert
- https://developers.google.com/youtube/data/reference/rest/v3/errors
- https://developers.google.com/youtube/data/guides/using_resumable_upload_protocol
- https://developers.google.com/youtube/data/guides/implementation/videos
- https://developers.google.com/youtube/data/reference/rest/v3/playlistItems/insert
- https://developers.google.com/youtube/data/reference/rest/v3/playlists/insert
- https://developers.google.com/identity/protocols/oauth2
- https://developers.google.com/identity/protocols/oauth2/native-app
- https://developers.google.com/youtube/terms/developer-policies

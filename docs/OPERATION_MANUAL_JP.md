# naUtube-archiver 運用マニュアル

更新日: 2026-12-04

## 利用範囲

Windows 11で手動起動する、個人用YouTube非公開動画アーカイブ。
実ファイル3本について、連続アップロード・API確認・done移動を確認済み。
通常のCLI `run`は安全停止するため、下記のバッチを使う。
タスクスケジューラ登録は未実施。

## 起動

PowerShellで実行する。

```powershell
cd S:\tools\codex\naUtube-archiver
powershell.exe -ExecutionPolicy Bypass -File scripts/batch_pilot.ps1 -Root F:\youtube_archiver_root
```

実行中はターミナルを閉じない。動画のコピーが完了してから起動する。
同時に複数のバッチを起動しない。

## 日常の操作

1. 動画を `F:\youtube_archiver_root\income` のカテゴリ・年月フォルダへコピーする。
2. コピー完了を確認してバッチを起動する。
3. 各動画のアップロードとYouTube処理完了を待つ。
4. 正常終了後、incomeから消え、同じ相対パスでdoneに存在することを確認する。
5. 必要に応じてYouTube Studioで再生を確認する。

例: `income\dance\2018\sample.MOV` は
`done\dance\2018\sample.MOV` へ移動する。

## 基本仕様

- バッチはincomeを再帰走査し、パス順に1本ずつ処理する。
- 自動検出拡張子: MOV、MP4、M4V、AVI、MKV、MTS、M2TS。
  CLI側のconfig.yamlにある拡張子設定にも適合する必要がある。
- 公開設定はprivate。設定チャンネルと一致することを確認する。
- 動画ID取得後、APIで処理成功・非公開・チャンネル一致を確認する。
- 未完了の場合は60秒間隔、最大30分の確認を行う。
- 検証成功後にdoneへ移動し、移動確認後に次の動画へ進む。
- 確認待ち・API失敗・移動失敗ではバッチを停止する。
- タイムアウト時のerror/pendingへの自動振り分けは未実装。
  原則incomeとチェックポイントを保持する。
- 現在のアップロードタイトルは `Private archive pilot`。
  説明にarchive_idを記録する。

## SHA-256と重複

`config/live_content_history.db` はチャンネルとSHA-256をキーに動画IDを保持する。
動画ID取得時点で登録し、既知の内容は新規送信せず既存動画をAPI確認する。
既存5ファイル・重複分を含む7動画IDは遡及登録済み。

doneの同じ相対パスが存在する場合:

- 同一内容: income側を `pending/<同じ相対パス>` へ退避する。
- 異なる内容: income側を `__duplicate-N` 付きに変更し、停止する。
- 異なる相対パスの同一内容: それぞれのパスでdoneに保持できる。

pending側も同名の場合は上書きせず停止する。
衝突後はバッチの移動先チェックによって停止する場合があるため、
退避先と履歴を確認してから再実行する。自動削除は行わない。

## ファイルと設定

| 場所 | 用途 |
|---|---|
| income | 未処理動画 |
| done | 検証後に移動した動画 |
| pending | doneと完全重複した動画の退避先 |
| config/config.yaml | チャンネル・非公開・入力拡張子等 |
| config/categories.yaml | カテゴリ設定。ライブバッチでのプレイリスト自動反映は未確認 |
| config/client_secret.json | Google OAuthクライアント |
| config/token.json | 認証トークン |
| config/pilot-upload*.jsonl | セッション・動画ID・監査履歴。機密扱い |
| config/live_content_history.db | ライブ処理の内容別履歴 |
| config/upload_history.db | 既存ワークフロー用DB。ライブ履歴DBとは別 |

認証情報、セッションURI、動画、履歴DBをGitへ追加しない。
DBと監査ログを削除して再試行しない。

## 進捗

ブラウザで `file:///S:/tools/codex/harness/progress.html` を開く。
3秒更新。バッチ開始・候補開始・候補完了・バッチ終了を記録する。
APIポーリング1回ごとの自動記録は現時点では未接続。
完了後は全体の終了イベントを確認する。

## 停止と復旧

日次上限超過をAPI応答のreasonで識別した場合、
`logs/lock_files/quota-YYYY-MM-DD.lock`（JST）を作成する。
定時起動は当日分があればSKIPを実行ログへ記録して終了する。
翌日は別日付になるためマーカーによる停止は解除される。
認証・通信エラーでは作成しない。Google側のリセット時刻はJST零時とは限らない。
上限超過後のチェックポイント復旧は別途確認が必要な場合がある。

Ctrl+Cで停止できるが、送信直後にはYouTube側だけ完了している場合がある。
元動画、DB、監査ログを保持する。

同じ候補で再実行すると、保存済み動画IDの確認、または保存済みセッションへの
問い合わせから再開する。自動走査で別候補が先頭になる場合は、元候補だけを指定する。

```powershell
cd S:\tools\codex\naUtube-archiver
.\scripts\batch_pilot.ps1 -Root F:\youtube_archiver_root -Candidate 'dance/2018/sample.MOV'
```

セッションも動画IDもないチェックポイントは自動再送しない。
API拒否、期限切れ、衝突の場合も、表示されたエラーとローカル履歴を調べる。
チェックポイントを移動して無理に再送すると重複動画ができる危険がある。
YouTube上の動画削除は自動実行しない。

## 認証

token.jsonが未作成の場合のみ:

```powershell
cd S:\tools\codex\naUtube-archiver
powershell.exe -ExecutionPolicy Bypass -File scripts/run.ps1 --root F:\youtube_archiver_root auth --init
```

Googleの画面で自分のアプリとアカウントを確認し、YouTube関連の2権限を許可する。
既存トークンを不用意に削除しない。認証情報をチャットへ貼らない。

## 検証と運用上の制限

オフラインテスト336件通過。実動画の連続投入とdone移動を確認済み。
実通信の途中切断・PC再起動からの復旧、無人スケジュール運転は未検証。
同時実行の排他制御、入力変更中の検出、衝突後の完全自動継続は
本番バッチ全体として保証していない。手動起動・単一プロセス・コピー済み動画で運用する。

# ドラフト確定バッチ仕様

2026-12-04。対象チャンネルは既存のnabチャンネルに固定。
この処理は一時的に一般公開する。通知・第三者閲覧は取り消せないため、
公開してよい動画を記載したリストだけを入力する。

## 起動（今回は未実行）

```powershell
cd S:\tools\codex\naUtube-archiver
.\.venv\Scripts\python.exe -B scripts/finalize_drafts.py docs/local/draft_videos_20261204.txt
```

引数は一覧ファイルのパス1個。UTF-8のタブ区切り一覧内のyoutu.be URL、
または1行1動画IDを受け付け、重複IDは除去して先頭から処理する。

## 件数を区切る

先頭5件:

```powershell
.\.venv\Scripts\python.exe -B scripts/finalize_drafts.py docs/local/draft_videos_20261204.txt --limit 5
```

先頭5件をスキップして6〜10件目:

```powershell
.\.venv\Scripts\python.exe -B scripts/finalize_drafts.py docs/local/draft_videos_20261204.txt --skip 5 --limit 5
```

5件目からなら `--skip 4` を指定する。選択内容だけ見る場合は
`--preview` を追加する。このモードはAPI通信・ファイル更新をしない。
範囲指定は重複ID除去後の入力順に適用し、完了済みIDは補充せずスキップする。
未完了のpublic_intentがある場合は、安全のため指定範囲外でも先に限定公開へ復旧する。

## 動作

1. 編集用token_editor.jsonで現在値と所有チャンネルを確認。
2. 既存の書き込み可能snippet・statusを保持。
3. selfDeclaredMadeForKids=false、public、snippetを同時保存。
4. 3秒待機し、statusだけunlistedに変更。
5. APIでunlistedを確認、成功を永続記録。
6. ID処理開始から最低30秒を確保して次へ。最大おおむね2ID/分。

snippetは既存値を再送し、カテゴリ・タイトルを勝手に変えない。
この組合せはVMXMFHG4SF4でユーザーがドラフト解除を確認済み。
公式APIではドラフト解除自体を判定できないため、API成功記録は
「限定公開確認済み」でありドラフト解除の保証ではない。

## ログ・再開

各動画の処理開始時に、入力 `.txt` の実際の行番号（見出し・空行を含む1始まり）と
動画IDを標準出力する。現在のタイトルをAPIで取得した後、更新直前に
`About to finalize public -> unlisted: line ... | id=... | title="..."`
を表示する。タイトル自体を変更するという意味ではなく、既存タイトルを表示して
公開状態の更新対象を知らせる。表示は即時flushする。
復旧対象は `Recovering unlisted` / `About to restore unlisted` と表示する。
重複IDは最初に出現した行番号を使い、現在の入力にない復旧対象は
`not in current input` と表示する。成功済みでスキップした動画は表示しない。
`--skip` は重複除去後の動画件数であり、この実際の行番号とは異なる。

logs/draft_finalizeに入力パス単位のJSONLをfsync保存。
verified_unlistedは再実行時にスキップ。
public_intentだけ残った動画は、先にunlistedへ戻して確認する。
running.lockで同時起動を拒否。強制終了で残った場合は、稼働プロセスが
ないことと未復旧動画を確認してから手動でロックを整理する。

API拒否・上限・通信失敗時は停止。public要求後の例外でもfinallyで
unlistedを要求する。ただしPC停止・通信断では復元保証はできない。
その場合はログの未完了IDをStudioで確認する。
速度制限はGoogleによる制裁回避の保証ではなく、割当量も別に消費する。
通常アーカイバのスケジューラには接続しない。

## クォータ超過時の表示

読み取り・更新・限定公開への復旧で `quotaExceeded` または
`dailyLimitExceeded` が返った場合、APIエラーに続けて次の文字列を表示する。

```text
Quota resets at midnight Pacific Time (PT); in December, this is 17:00 Japan Standard Time (JST).
```

クォータは太平洋時間の午前0時にリセットされる。12月は日本時間17:00。
米国夏時間の期間は日本時間16:00となる。
この表示は案内のみで、自動的にリセット時刻まで待機・再開はしない。
`restore_failed` が出た動画は公開状態が未確認のため、Studioで確認して
限定公開に戻し、クォータ回復後に同じコマンドで再開する。
根拠: [Google公式クォータ説明](https://developers.google.com/youtube/data/determine_quota_cost)。

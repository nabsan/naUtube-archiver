# naUtube-archiver

English: [README.md](README.md)

P0 は将来の非公開 YouTube アーカイブに向けて、明示的なローカル初期化、設定検証、オフラインプレビューを提供します。

## 構成

アプリは src/nautube_archiver、設定例は config_examples、テストは tests にあります。[設計書](docs/design.md) と [段階別計画](docs/implementation-plan.md) を参照してください。

## ローカルでの使用

### デスクトップのタブ画面

`run_app.bat`をダブルクリックするか、`.\run_app.ps1`を実行すると、兄弟アプリ[naUtube-Linka](../naUtube-Linka)と共通の画面を開きます。動画結合とYouTubeへの非公開アップロードをタブで切り替えます。既存のプロジェクト仮想環境と両方の兄弟フォルダが必要です。起動時はローカルのincome一覧・設定を読むだけで、アップロードは自動開始しません。

アップロードタブで動画を選び、表示された対象動画・設定済みチャンネル・非公開アップロード・検証後の元動画のdone移動を確認して開始します。GUIは既存の直列バッチを使い、再開・履歴・非公開設定のチェックを維持します。「この動画が終わったら停止」は処理中の動画の検証・保存を終えてから停止します。CLIアップローダーとは同時実行しないでください。[画面の操作手順](../naUtube-Linka/README_JP.md#非公開アップロード)も参照してください。

### コマンドライン

Supervisor による昇格後、プロジェクトの Python 3.12 仮想環境で実行します。PyYAML 6.0.3 が必要です。パッケージ作成とテストには Hatchling 1.33.0 と pytest 9.2.0 を固定しています。以下のコマンドは新規の合成テスト用ルートを初期化します。

```powershell
Set-Location 'S:/tools/codex/naUtube-archiver'
$python = Join-Path (Get-Location) '.venv/Scripts/python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$root = Join-Path ([IO.Path]::GetTempPath()) ('nautube-p0-' + [guid]::NewGuid())
& $python -B -m nautube_archiver --root $root init
& $python -B -m nautube_archiver --root $root doctor
& $python -B -m nautube_archiver --root $root status
& $python -B -m nautube_archiver --root $root run --dry-run
```

昇格後、ソース用ランチャーは PyYAML をインストール済みのプロジェクト仮想環境を使用します。PYTHONPATH が未設定でも任意の作業ディレクトリから実行できます。呼び出し元の PYTHONPATH を復元し、引数と Python の終了コードを引き継ぎます。上記の合成テスト用ルートを使い、プロジェクトディレクトリから `& .\scripts\run.ps1 --root $root run --dry-run` を実行できます。実運用ルートは Git 管理外に置いてください。

入力先を変えるにはサブコマンドの前に --income を指定します。その親が運用ルートです。--root も指定する場合は同じ親を指す必要があります。既存の設定ファイルは保持します。

## 運用

ドライランは共通の待機時間を挟んで対象ファイルを二度観測し、ファイル名とカテゴリに基づく決定的な非公開プレビューを出力します。候補があれば既定で 120 秒待機します。設定ファイルの継承、日付、FFprobe、再生リストの展開は P3 で追加します。doctor と status は OAuth、チャンネル、DB の検査が未実施であることを表示します。[運用手順](docs/operations.md) を参照してください。

Google 認証、実 API 呼び出し・アップロード、本番書き込み、タスク登録には個別のユーザー承認が必要です。P0 は実行系コマンドを停止します。P1～P4 は計画段階です。ステージングと昇格の扱いは [Harness ガイド](HARNESS_GUIDE.md) を参照してください。

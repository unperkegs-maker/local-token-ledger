# Local Token Ledger

VS Code Copilot、Copilot CLI、Codex、Claude Code が端末に記録したトークン数を CSV に出力する CLI です。画面にはツール別の入力、出力、キャッシュ読み込み・書き込みの実測値を表示します。

Python 3.10 以降の標準ライブラリだけで実行できます。価格・為替の取得、更新確認、利用枠の案内、テレメトリを含め、外部通信の機能はありません。入力ログは読み取り専用です。質問、回答、ツール引数を集計・保存したり、本文の長さからトークン数を推定したりする処理もありません。

## 使い方

このリポジトリをダウンロードして展開し、展開先のディレクトリで実行します。ダウンロード済みのディレクトリはオフラインの端末にもコピーできます。パッケージのインストールや API キーの設定は不要です。

```sh
python3 -m token_ledger -o usage.csv
```

Windows で Python ランチャーを使う場合は次のコマンドです。

```powershell
py -3 -m token_ledger -o usage.csv
```

標準の保存先を自動で調べます。入力のオプションを指定すると、指定した入力だけを読みます。同じオプションを繰り返して、別のプロファイルやアーカイブもまとめて処理できます。出力先にはログディレクトリの外にある `.csv` のパスを指定します。再実行すると、指定した CSV を新しい結果で置き換えます。

```sh
python3 -m token_ledger --codex ~/.codex/sessions --claude-code ~/.claude/projects -o usage.csv
python3 -m token_ledger --copilot-cli ~/.copilot --view sessions -o copilot-sessions.csv
```

## 入力と記録単位

| 入力 | 主な保存先と読み取る値 |
| --- | --- |
| `--vscode-copilot` | VS Code の `User/workspaceStorage/*/chatSessions/` の JSON・JSONL、`globalStorage/emptyWindowChatSessions/`、Copilot Chat の `globalStorage/github.copilot-chat/agent-traces.db`。チャット要求内のモデル別合計と、個々の呼び出しのカウンターを識別します。 |
| `--copilot-cli` | `~/.copilot/session-state/*/events.jsonl` と `~/.copilot/session-store.db`。呼び出しごとの実測イベント `session.usage_record`（`session.usage-record` にも対応）、アシスタントの応答、SQLite の使用量明細、モデル別の終了時合計、使用量チェックポイントを読み取ります。`workspace.yaml` で VS Code agent host と明示されたセッションは `vscode-copilot` に分類します。 |
| `--codex` | `~/.codex/sessions/` と `~/.codex/archived_sessions/` の rollout ログ。`token_usage_record`、`last_token_usage`、`total_token_usage` を読み、再送、フォーク元の履歴、累計のリセットを考慮します。 |
| `--claude-code` | `~/.claude/projects/` 配下の JSONL。サブエージェントも含みます。アシスタントメッセージの usage を読み、同じメッセージ ID・リクエスト ID の断片や複製を照合します。 |

`COPILOT_HOME`、`CODEX_HOME`、`CLAUDE_CONFIG_DIR` の設定を反映します。VS Code は Windows の `%APPDATA%`、macOS の `~/Library/Application Support`、Linux の `$XDG_CONFIG_HOME`（既定は `~/.config`）から Code・Insiders・VSCodium を探します。WSL や SSH 接続先にあるログを読む場合は、そのログを持つ端末で実行するか、端末内にあるコピーを指定してください。

Codex の圧縮済み rollout（`.jsonl.zst`）は Zstandard 対応の Python 3.14 以降で読み取れます。同じ場所に非圧縮のログがあればそちらを優先します。古い Python で圧縮版しかないときは、スキップ件数に含めます。

## CSV の読み方

CSV は UTF-8 です。**空欄はその行で採用できる実測値がないこと、`0` はゼロが記録されていること**を表します。たとえば入力だけが 120 と記録された呼び出しの出力欄は空欄です。端末に表示する小計には、欠測があれば、その列の実測値がある行数も添えます。該当ログがなければヘッダーだけの CSV を作成します。

| 列 | 意味 |
| --- | --- |
| `timestamp` | ログの日時を UTC に正規化した値。合計行には、その合計が記録された時刻が入ります。 |
| `source`, `record_kind` | ツール名と記録単位。`call` はモデル呼び出し、`request_total` は複数の呼び出しを含み得る VS Code の1要求、`session_total` はログにある累計（ツールによってはモデル別）です。 |
| `session_id` | 同じセッションを CSV 内で照合するための安定したハッシュ値。 |
| `workspace`, `model` | ログが示す絶対パスまたはワークスペース URI とモデル名。`/team-a/app` と `/team-b/app` は別々に出力します。VS Code がパスを記録していない場合は、特定できるものに限り `vscode-storage:` で始まる保存先の識別子を使います。 |
| `input_tokens`, `output_tokens` | ソースが報告した入力・出力トークン数。 |
| `cache_read_tokens`, `cache_write_tokens` | キャッシュから読み込んだトークン数と、キャッシュ作成に使ったトークン数。 |
| `input_basis` | `includes_cache` は入力がキャッシュ分を含み、`excludes_cache` は別計上です。`unknown` は記録から包含関係を特定できない場合です。 |
| `aggregation_status` | CSV の最終列です。`counted` は小計に使う行、`unresolved` はほかの記録と重なる可能性があり、照合用に残した行です。 |

**CSV を集計するときは、まず `aggregation_status` を `counted` に絞ってください。** たとえばワークスペース別の出力トークンを調べるには、絞り込んだ行を `workspace` でグループ化し、`output_tokens` の数値だけを合計します。`call` と `session_total` が別々の列を受け持つ場合があるので、既定の `--view auto` ではすべての `record_kind` を含めます。ある列がすべて空欄なら、その指標は欠測です。`unresolved` の行は、照合できなかった値を確認するときに表示します。端末の小計も `counted` の行だけを使います。

**キャッシュを含む入力にキャッシュ列を再加算すると二重計上になります。** 端末でも `input_basis` ごとに集計します。モデル名とワークスペースの文字列を表計算ソフトが数式として解釈しうる場合は、先頭に単一引用符を付けます。

## 明細と合計の選択

- **`--view auto`（既定）** は、同じ利用の同じ指標を小計に一度だけ含めます。Copilot では呼び出しの明細を残し、終了時合計（`session.shutdown`）は、同じモデル・期間の明細との照合や、明細に実測値がない列の補完に使います。たとえば明細に出力しかなく、終了時合計に入力と出力があれば、出力は明細、入力は合計行で計上します。終了後に再開したセッションの呼び出しも明細に残ります。明細が一部だけあり累計と一致しない場合や、対象の重なりを判定できない場合は、端末に「部分集計」の警告を表示します。
- **`--view details`** は、呼び出しと VS Code の要求の明細です。古い VS Code ログが「最後の呼び出しの入力」と「要求全体の出力」を記録している場合は、別の行になります。
- **`--view sessions`** は、ツールが実際に記録したセッション累計を出力します。同じセッション・モデルの累計は最新の有効な記録を使います。Copilot で複数の候補の前後関係が分からない場合は、候補に `unresolved` が付きます。Claude Code など、呼び出しの記録だけがあるツールでは行が出ません。

Copilot の `--view auto` では、明細の `data.usage.model`（要求モデル）と `data.usage.responseModel`（応答モデル）の両方を、呼び出しごとに終了時累計と照合します。CSV の明細には要求モデルを表示します。

| 同じセッションの記録 | 入力の小計と CSV |
| --- | --- |
| 明細 120、応答モデル名で記録された終了時累計 120 | 明細の 120 を一度だけ計上します。 |
| 明細 120、対応する累計が 150、またはモデル名の違いだけで重複を判定できない | 明細の 120 を計上し、照合できない累計は `unresolved` で残して警告します。差分は推定しません。 |
| 終了時累計 17、その後に再開して明細 120 | 両方を計上し、小計は 137 になります。 |

照合は列ごとに行います。たとえば入力の累計を `unresolved` とした場合でも、出力が累計にしか記録されていなければ、出力は別の `counted` 行で補えます。

別々の view で作った CSV には同じ利用が含まれるため、比較に使えます。通算には1つの view を使ってください。

## ログに依存する制約

- VS Code の `latestModelCall` には、親の要求中に動いたサブエージェントの使用量が入ることがあります。親の記録と混在するときは、同じ種類の `serviceRequestId` または `providerCallId` が一致し、ほかの呼び出し ID に矛盾がない場合だけ、親の空欄を補います。親に記録された `0` は保持します。`requestId` はチャット要求の ID です。`apiCallId` だけの一致でも親と同じ呼び出しとは確定できません。
- 親と独立した呼び出しは別の `call` 行で計上します。親との関係が不明な場合や、要求全体の合計に含まれる可能性がある場合は、親の欠測を空欄のままにし、`latestModelCall` の実測値を `unresolved` の別行に残します。
- Copilot は呼び出しごとの実測イベントの `data.usage` を優先します。モデルはその使用量記録から、作業ディレクトリは直近の `session.start` または `session.resume` の `data.context.cwd` から読みます。再開時にフォルダが変われば新しいパスが入り、再開時のパスが欠けていれば空欄になります。トークン数の `null`・欠落は欠測、実測されたゼロは `0` です。`cacheDetailsReported: false` は、その記録のキャッシュ内訳が未報告であることを示します。
- Copilot のイベント、SQLite、トレース、VS Code チャットの間で同じ呼び出しだと ID で確認できれば、片方に欠けた列をもう一方の実測値で補えます。同じ種類の呼び出し ID が異なる場合は、別の呼び出しとして計上できます。モデル名の違いだけでは別の呼び出しと判定しません。SQLite の行 ID とトレースの識別子など、種類の異なる ID や記録時刻の近さだけでは同一の呼び出しと判定できません。重なりを解決できない明細は `unresolved` として CSV に残ります。
- SQLite は確定済みのファイルから読みます。未反映の WAL やロールバックジャーナルがある場合、読み取り中に DB が変わった場合は、その DB をスキップします。ツールを通常終了してから再実行すると、確定した記録を読み取れます。
- 合計がリセットされたセッションやフォーク元との区別が付かない履歴から、呼び出し数や累計を逆算しません。古い Codex の累計・応答 ID がない同一ターン内の連続した同値スナップショットは再送として扱います。別の呼び出しだったことを示す識別子がなければ、その区別はできません。
- 壊れた JSONL の行はスキップし、次の行を読みます。識別できた重複で記録が矛盾すると、該当項目が空欄になることがあります。スキップや矛盾が発生した場合は端末に件数を表示します。保存形式が異なるツールのバージョンや未記録期間の使用量は取得できません。

## テスト

```sh
python3 -m unittest discover -s tests -v
```

合成データで4ツールの CSV を作成し、ソケット・DNS・外部プロセスの起動を禁止した状態での実行、元ログの内容と更新時刻の保持、質問・回答・ツール引数の非出力、同名フォルダ、明示的なゼロと欠測、重複を検証します。Copilot では明細の再送、終了時合計と再開後の呼び出し、照合できない SQLite 行の CSV 出力と小計からの除外も検証します。開発時には Linux のカーネルでもソケット通信を禁止して受け入れテストを実行しました。

## 参考実装とライセンス

CodeBurn のローカルログ探索・形式判定を参考に、4ツールのトークン記録を読み取る Python CLI として実装しました。参照したリビジョンは `75a1e57281fe1a2780a6befdcf44a47d104ab54c` です。著作権表示と MIT ライセンスを同梱しています。[CodeBurn の参照リビジョン](https://github.com/getagentseal/codeburn/tree/75a1e57281fe1a2780a6befdcf44a47d104ab54c) · [LICENSE](LICENSE)

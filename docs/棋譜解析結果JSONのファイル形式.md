# 棋譜解析結果JSONのファイル形式

棋譜解析パネルが保存する解析結果は、元棋譜と独立したBOMなしUTF-8のJSON。ファイル名の初期候補は `棋譜名.analysis.json`。読み込むには対応するKI2またはRRKIFUを先に開く。エンジン本体・評価ファイル・棋譜本文はJSONに含まれない。 [利用手順](../README.md#棋譜を解析する)・[実装](../source/kifu/record_analysis_file.py)

## バージョン1

| ルートのキー | 内容 |
| --- | --- |
| `format` | 文字列 `roku-record-analysis` |
| `version` | 整数 `1` |
| `sha256` | `analysis` 本文のSHA-256。小文字16進64桁 |
| `analysis` | `record`、`selection`、`settings`、`engine`、`positions` から成る解析データ |

チェックサムは本文をキー順に整列し、区切りに空白を入れず、非ASCII文字をエスケープしたJSONで計算する。このチェックサムでデータの破損を検出する。未知のバージョン、重複キー、未知の項目、チェックサム不一致、検証上限の64 MiBを超える入力は読み込みを拒否する。将来の勝率フィールドは形式の版で管理する。

| `analysis` のキー | 内容 |
| --- | --- |
| `record` | 棋譜の `sha256`、再生終端 `last_ply`、既知なら配置手数 `placement_plies` |
| `selection` | `scope` は `all`・`placement`・`battle`・`range`。`first`・`last` は範囲指定時の両端を含む再生位置。それ以外では `null` |
| `settings` | `mode` は `movetime`・`depth`・`nodes`。`value` はミリ秒・深さ・ノード数。`multipv` は要求候補数1〜8。`response_limit_ms` は固定深さ・固定ノード数での応答期限の指定値または `null` |
| `engine` | 表示用の実行ファイル名 `executable`、USI識別情報 `identity`（`name`・`author`・`version`）、合意した候補数 `candidates`、照合情報 `files`。未取得の識別情報と候補数は共に `null` |
| `positions` | 再生位置 `ply` の昇順に並ぶ結果。対象範囲内で行がない位置は未解析。範囲外の位置は対象外 |

`ply` は局面までに確定した着手数。配置履歴付きKI2の12は配置完了・対局0手に相当し、1行で表す。配置順未記録のKI2では、記録されている配置完了盤面が0で、以後は対局手数を使う。RRKIFUでは配置手数を使う。

| 結果行のキー | 内容 |
| --- | --- |
| `status` | `complete`（評価あり）、`no_score`（完了したが評価未取得）、`unavailable`（探索できない局面）、`failed`（解析失敗） |
| `score` | 通常評価は `kind: "cp"`、`value`、`bound`。詰みは `kind: "mate"`、`winner`、`plies`、`bound`。数値は先手基準で、詰みの `winner` は `black`・`white`・`null`。未取得の評価は `null` |
| `depth`・`progress` | 評価の深さと取得できた探索統計。統計には `depth`、`seldepth`、`nodes`、`nps`、`time_ms`、`hashfull`、`cpuload`、`tbhits`、`currmove`、`currmovenumber` を含められる |
| `bestmove`・`score_pv_first` | 最終応答と、評価を報告したPVの初手。USI着手表記で保持する。最終応答には `resign`・`win` も入る |
| `candidates` | 各候補の `rank`、`score`、`progress`、USI着手を空白で連結した `pv`、打ち切りの有無 `pv_truncated`。候補は順位順、PVは最大256トークン。日本語表示は対象局面から再生成する |
| `reason` | 探索不可や失敗時の理由 |

`bound` は `exact`・`lowerbound`・`upperbound`。上下限の向きも先手基準。未取得の値は0に補わない。

## 棋譜の照合

開始局面のフェーズ・盤・持駒・手番・成り範囲、既知の配置履歴の起点と配置順、通常着手列を正規化し、`record.sha256` に記録する。読み込み時は再生終端と配置手数も照合する。対局者名・ファイル名・時計・勝敗などの違いは棋譜の照合値に影響しない。配置順が記録されていない場合は配置履歴を補わないため、開始盤面や通常着手が同じでも、配置順が記録された棋譜と共有できない。照合・検証に失敗した場合は表示中の解析結果を保持する。

## エンジンの照合と再開

保存済み結果の閲覧にはエンジンを起動する必要がない。利用者が「照合して再開…」を選ぶと、保存された探索条件で起動し、次の条件を確認してから最初の残り局面を送る。

- 実行ファイルの実体と起動引数のSHA-256。実行ファイル名は表示用で、同じ実体の設置場所やファイル名を変えられる。
- USIの `name`・`author`・`version`、合意したMultiPV候補数、エンジンが宣言したオプション。`engine_options.txt` と、宣言から特定できる有効な定跡ファイルの実体や有無も照合対象に含む。
- 評価ファイルの名前と内容のSHA-256。`EvalFile` を宣言するエンジンの指定先と、YaneuraOu NNUEの `EvalDir/nn.bin` を識別する。検証済みの組み込み評価版は実行ファイルのハッシュで照合する。出所を確認できない評価は `null` で、再開条件を満たさない。

必要な情報を照合できない場合や値が異なる場合は閲覧だけが可能。DLLやエンジンの任意の外部資源はこの照合の対象外なので、利用者が対応する一式を用意する。照合が一致すると、`pending` に相当する未解析の位置と `failed` の位置だけが探索候補になり、確定済みの結果は保持される。再起動をまたいだ探索では、キャッシュの状態により新しく得る評価値や候補が変動することがある。 [エンジン識別](../source/engine/analysis_files.py)・[再開制御](../source/controller/record_analysis_controller.py)

保存は同じフォルダーの一時ファイルへ書き出し、同期、保存先の再照合、取消確認を経て公開する。元棋譜と同一のファイルを保存先にはできない。ファイルの公開前に保存が失敗・取消になったときは既存ファイルを保持する。別プロセスによる同時変更には、置換直前の照合と公開との間に時間差がある。元棋譜、対局時計、勝敗、対局中の評価履歴は解析ファイルの保存対象外。

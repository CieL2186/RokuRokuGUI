# 試験的WDLのマニフェスト

試験対象は `exp-m5500k-selfplay-12k-pv1-placement-r1`。対応するM5500k＋PlacementMoveOrder同士が両席とも固定12,000ノード・MultiPV 1で探索した場合に、配置5〜12手目の条件を満たす完了PV1のWDLを参考値として表示する。配置5手目の点は、横軸では4手確定後の探索開始局面に置く。正式な統計的WDLの対応条件は0件。 [Stage 3の適用条件とC0001](試験的WDL-実エンジン連携.md#配布物と適用条件)

## Stage 3の配布マニフェスト

実エンジンでは配布原文の `manifest.json`（`schema: 1`）を選ぶ。GUIは確認済み原文のSHA-256、列挙ファイルのサイズ・SHA-256、両席のエンジン識別情報、起動引数、必要なUSIオプションを確認する。C0001では指定配置 `R*1f S*3a K*4f K*5a`、両席の配置12,000ノードと通常対局50,000ノード、MultiPV 1、時間制限なし、局内でのエンジン常駐を適用する。先後両席の照合と当該対局の明示的な同意がそろったとき、試験出力を要求する。 [実配布の設定手順](試験的WDL-実エンジン連携.md#windows実デスクトップでの確認)

Stage 3の通常対局は試験出力の対象外。AI側の校正実験の配置方策と固定C0001は異なり、正式な校正基準は未達。欠測は補完しない。

## 模擬USIで使用する試験用マニフェスト v1

UTF-8 JSON。模擬USIの検証では以下の項目を持つ形式を使用する。照合値は小文字16進64桁。Stage 3には配布原本を使う。

| 項目 | 内容 |
| --- | --- |
| `format`・`version` | `roku-experimental-wdl`、整数 `1` |
| `model_id`・`profile` | 上記のモデルID、`M5500k+PlacementMoveOrder` |
| `placement` | `nodes: 12000`、`multipv: 1`、`first_move: 5`、`last_move: 12` |
| `engine` | `identity` にUSIの `name`・`author`・`version`。さらに `executable_sha256`、`evaluation_sha256`、`arguments_sha256`、`options_sha256` を保存する |
| `continuation` | 通常対局の `nodes`、`time_mode`、終局裁定の `adjudication_sha256`。この形式は固定12,000ノード、時間制限なし、標準配置開始、終局裁定一致の組み合わせを扱う |
| `accuracy` | 精度結果と適用の制約。GUIの「試験の適用条件・精度…」から閲覧できる |

実行ファイル・評価ファイルはそれぞれ実体のSHA-256を使う。起動引数とUSI設定の照合値は、既存の棋譜解析と同じ手順で取得する。終局裁定は `EndSettings` を項目名順の正規化JSONにし、裁定の列挙値をメンバー名で記録して照合する。検証用の値は模擬エンジンと同じファイル・引数から作る。 [エンジン照合](../source/engine/analysis_files.py)・[マニフェスト読込](../source/engine/experimental_wdl.py)・[模擬マニフェスト生成](../tests/experimental_wdl_support.py)

## USI交渉と採用条件

先後両AIに既定OFFの `RokuRokuShowWDL` と `RokuRokuAllowExperimentalWDL`、`PlacementMoveOrder` の有効宣言、MultiPV 1を設定できる宣言があることを確認する。両方の照合後、`usiok` と `isready` の間にMultiPV 1と試験オプションを設定する。`RokuRokuShowWDL` は通常の受信を有効にし、試験出力には別の同意と照合が必要。照合失敗時は理由を表示し、通常のUSI初期化で対局を続ける。 [USI交渉](../source/engine/ai_worker.py)

USIは `info` 行のPV直前に `rrwdl v1 MODEL_ID PHASE W D L` を置く。モデルIDはASCII英数字と `-_.` の1〜64文字、フェーズは `placement` または `match`、W/D/Lは合計1,000となる整数。値は探索開始時の手番基準で受け取り、後手番ではWとLを交換して先手基準にする。同じ候補行のPV・評価値・探索情報に結び付け、古い探索通知や別の候補の値を流用しない。未知の通信版や不正値はWDLとして扱わない。予約ID `decisive-v1` は探索判定。 [解析処理](../source/engine/usi_parser.py)・[探索情報](../source/engine/search_info.py)

試験出力は実際の探索が `go nodes 12000`、報告ノード数が12,000以上、順位1のPV初手と最終 `bestmove` が一致した場合に採用する。通常対局、対象外の配置手、未完了探索には試験値を描画しない。待った後の探索を試験対象から外す。同意は当該対局の要求にだけ持たせ、解析ファイルや次局へ引き継がない。 [探索情報](../source/engine/search_info.py)・[JSONのWDL区分](棋譜解析結果JSONのファイル形式.md#バージョン2)

## Windows実デスクトップでの確認

PowerShellで `$env:QT_QPA_PLATFORM = 'windows'` を設定する。`python -B tests/diagnostics/wdl_gui_manual.py experimental --theme dark` で対局設定を開き、コンソールに表示された検証用マニフェストを選ぶ。チェックがOFFであることを確認し、試験の説明を読んで当該対局に同意する。対局のグラフを推定勝率に切り替えると、配置の対象範囲にだけ◇が付き、点の詳細に「試験的推定」が出る。通常対局に移った後も配置の点を確認できる。新規対局ではチェックがOFFに戻る。

`python -B tests/diagnostics/wdl_gui_manual.py experimental-archive --theme light` では、コンソールに表示された試験WDL付きJSONを「解析結果を読み込む…」で開く。グラフの◇と結果一覧の「参考」、候補のモデルIDと精度説明を確認する。別名で保存・再読込すると区分と起動IDが残る。 [確認用ランチャー](../tests/diagnostics/wdl_gui_manual.py)

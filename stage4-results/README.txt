AIエンジン常駐化の開発記録

第1段階の f6108a8 で対局状態を一元化し、SearchRequest の対局ID・探索ID・席で
AIの着手やエラーを照合するようにした。第2段階の 7e3b76e で USI 通信を
QProcess に移し、初期化・探索・停止・終了を非同期化した。
第3段階の 5ebe82a で、先手・後手の各AIを対局中に常駐させた。全AIの準備後に
時計を始め、AIの手番ごとに最新の position と go depth 1 を送る。
終了時は探索を無効化し、必要に応じて stop と bestmove の回収を経て、
確定した結果がある場合に各席から見た gameover を通知し、quit で回収する。
QThread.finished の後も wait(0) が成功するまでPython参照を保持する。
終局後の待ったでは旧エンジンを回収し、局面・棋譜・残り時間を復元して新しい
対局IDでエンジンを起動する。

第4段階の結果

・常駐化直前と常駐化後を各版120着手で比較した。着手応答の中央値は
  360.11 ms → 0.77 ms（99.79%短縮）、平均は360.08 ms → 1.00 ms、
  95パーセンタイルは367.05 ms → 2.23 ms。対局開始から時計が動くまでは
  0.11 ms → 354.84 ms。10回探索する試験で起動と初期化の合計中央値は
  3.55秒 → 0.35秒。主な短縮は、各手で繰り返していた初期化を対局開始時の
  1回に集約したことによる。固定局面で測った常駐版の探索応答は、初回が
  0.95 ms、2回目以降が0.29 ms。通信を含む値で、キャッシュの寄与は未分離。
・NNUEの探索応答時に測ったエンジンのワーキングセットの合計中央値は、
  人間対AIで78.2 → 78.5 MiB、AI対AIで78.3 → 157.4 MiB。人間の手番中も
  常駐版では1基分を保持する。
・自動テスト33件と反復試験1,000サイクルが通過。反復試験では時間切れ後の
  再開500回を確認した。人間対人間、人間対AIの先後、AI対AI、合法手、
  配置・成り・駒打ち、時計、待ったと回収を確認した。
・実NNUEの30分連続稼働で自然終局80局と計3,528手を確認。模擬エンジンの
  同一対局15分試験もログあり・なしの両方で完走した。NNUEと after_GPW の
  Debug Materialの混成対局は46手で終局。NNUEツリー内のDebug Materialも
  配置と対局フェーズの探索を確認した。
・利用者の最終手動確認をもって、AIエンジン常駐化を完了とした。
  検証範囲で常駐化による新規回帰の再現は0件。

時計の初期化、投了応答、Material実行ファイル、詰み判定、千日手などの
既知の課題は ../docs/既知の課題.md に記録する。

比較対象は常駐化直前の 7e3b76e と対局単位の常駐化後の 5ebe82a。
Windows 上で実行し、Qt のオフスクリーン描画を使った。解析用スクリプトは
tests/diagnostics/stage4_*.py にある。比較スクリプトは git archive で
両版を別の一時ディレクトリへ展開する。エンジンは指定された実行ファイルの
親ディレクトリで起動し、既定のオプションと go depth 1 を使う。

パフォーマンス

benchmark-s120/ が主測定。4局面 × 30試行で各版120着手。
benchmark-fixed-position/ は13手進んだ同一局面を各試行で8回探索。
各版15試行で合計120着手。初回と再利用後の計測を分ける。
このディレクトリ直下の benchmark-*.json は10局面 × 10試行の測定。
benchmark-raw.jsonl が生データ。各 worker 行は独立のプロセス起動。
match 行の trial は、条件を固定した一連の探索と回収を表す。

・process_start_ns → process_started_ns は USIProcess.start の呼び出しから
  started の処理まで。
・usi_ns → usinewgame_ns は起動後の初期化。isready_ns → readyok_ns も記録。
・go_ns → bestmove_ns はコマンドをQProcessに渡した後からbestmove受信まで。
  パイプと応答処理の時間を含む。
・turn_ns → committed_ns は手番開始から合法手を適用し着手が通知されるまで。
・start_ns → first_clock_ns は新規対局要求から最初の時計起動まで。
・end_request_ns → all_joined_ns は常駐版の中断要求からスレッドの回収完了まで。
  毎手起動版の最後のワーカーは着手後に自動終了するため、両版に共通する
  last_move_ns → all_joined_ns も記録した。

各行の時刻は time.perf_counter_ns() で取得する。集計ファイルの単位はms。
現行と旧版は AB / BA の順番を交互にした。盤面は共有の history.json の
指定手数までを再現して比較した。各試行では新しい実エンジンを起動する。
主測定と固定局面測定の間、別プロセスの連続GUI試験も動作していた。
エンジンや評価ファイルのSHA-256、Python、PySide、設定した局面の手数は
各 benchmark-conditions.json で確認できる。

対局・互換性

gui-nnue-final.jsonl はNNUEでの先後切り替え、AI対AI、時計設定行列。
gui-human.jsonl は人間対人間の85手。配置、駒取り、駒打ち、成りと不成、
棋譜、待った、非合法手の拒否を記録する。
gui-timed.jsonl は Qt の時計更新による時間切れと待った後の再開。
gui-material-*.jsonl と gui-mixed.jsonl はMaterialと混成のGUI試験。
usi-*.jsonl はGUIを介さずに送受信したUSIの内容、終了コードと実行ファイルの
ハッシュ。nnue-mate-history.json は実際に終局したNNUE同士の44手。
usi-nnue-mate.jsonl の replay_history ではその局面でNNUEへ探索を依頼した。

memory 行は対象プロセスの Windows WorkingSetSize と PrivateUsage。
前者は物理メモリに常駐する量、後者はそのプロセス専用のコミット量。
bestmove はSEARCH応答時の観測、human_turn は人間側への手番移行後の観測。
GUI互換性試験は終了後に PID と生成時刻で対象プロセスを照合する。

長時間稼働

soak-nnue.jsonl はNNUE対NNUEを連続稼働。自然終局した場合は次局を開始。
この生ログの survivor_pids にある 27636 は、終了済みのエンジンのPIDを
WindowsがVS Codeに再利用したもの。初版の計測がPIDだけを照合したため、
この実行自体の終了コードは1になった。soak-nnue-pid-check.txt に照合結果を
残した。現行の計測は生成時刻も照合し、再試験は soak-nnue-pid-identity.jsonl。
soak-cycle-with-log.jsonl、soak-cycle-without-log.jsonl は模擬USIエンジンで
同一対局を続ける比較。history.json の16手目から、6e5d 5a4b 5d6e 4b5a
の4手で盤面・持ち駒・手番が元に戻る。AI探索依頼に500ms間隔を設けた。
100msのQtタイマーの遅延を計測し、30秒ごとにGUI・エンジンのリソースを
採取した。ログありは既存のデバッグ欄に追記し、ログなしはコールバックを
抑制した。棋譜や待った用履歴の保持は両方で稼働している。
position-memory.jsonl はQtなしの tracemalloc 測定。棋譜を1,800手追加し、
待った用の割り当て元と、局面を作り直した後のPythonの割り当て量を記録する。
repeat-summary.json は1,000サイクルの終了試験。全試行の原本はローカル保管。

再実行例（66GUIのルートでPowerShellから実行）

$py = '.\.venv\Scripts\python.exe'
$engine = '../RokuRokuShogi_nnue/build/NNUE/YaneuraOu-NNUE.exe'
$out = Join-Path 'stage4-results/local' (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
New-Item -ItemType Directory -Path $out -Force | Out-Null
& $py -X faulthandler -m unittest discover -s tests --buffer
& $py tests/diagnostics/repeat_engine_shutdown.py --repeats 5 --cycles 200 --timeout 120 --out (Join-Path $out 'repeat')
& $py tests/diagnostics/stage4_benchmark.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'benchmark-s120') --trials 30 --plies-before 1 11 13 19
& $py tests/diagnostics/stage4_benchmark.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'benchmark-10-positions') --trials 10
& $py tests/diagnostics/stage4_benchmark.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'benchmark-fixed-position') --trials 15 --plies-before 13 13 13 13 13 13 13 13
& $py tests/diagnostics/stage4_gui.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'gui-nnue-final.jsonl') --plies 48 --scenarios clock ha ah aa
& $py tests/diagnostics/stage4_gui.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'gui-human.jsonl') --plies 85 --scenarios hh
& $py tests/diagnostics/stage4_gui.py --engine $engine --history stage4-results/history.json --out (Join-Path $out 'gui-timed.jsonl') --scenarios timed-main timed-byoyomi timed-increment
& $py tests/diagnostics/stage4_gui.py --engine $engine --white-engine ../RokuRokuShogi-after_GPW/build/Material/YaneuraOu-Debug-Material.exe --history stage4-results/history.json --out (Join-Path $out 'gui-mixed.jsonl') --plies 48 --scenarios aa
& $py tests/diagnostics/stage4_usi.py $engine (Join-Path $out 'usi-nnue-mate.jsonl') --replay-history stage4-results/nnue-mate-history.json
& $py tests/diagnostics/stage4_position_memory.py stage4-results/history.json | Set-Content -Encoding UTF8 (Join-Path $out 'position-memory.jsonl')
& $py -X faulthandler tests/diagnostics/stage4_soak.py --engine $engine --seconds 1800 --out (Join-Path $out 'soak-nnue.jsonl')
& $py -X faulthandler tests/diagnostics/stage4_soak.py --engine $py --history stage4-results/history.json --seed-plies 16 --cycle 6e5d 5a4b 5d6e 4b5a --seconds 900 --out (Join-Path $out 'soak-cycle-with-log.jsonl')
& $py -X faulthandler tests/diagnostics/stage4_soak.py --engine $py --history stage4-results/history.json --seed-plies 16 --cycle 6e5d 5a4b 5d6e 4b5a --seconds 900 --no-debug-log --out (Join-Path $out 'soak-cycle-without-log.jsonl')

Materialの異常を再現する場合の単体試験。Releaseの試験ではWindowsの
アクセス違反ダイアログが表示されることがある。

& $py tests/diagnostics/stage4_usi.py ../RokuRokuShogi/build/Material/YaneuraOu-Debug-Material.exe (Join-Path $out 'usi-material-original.jsonl')
& $py tests/diagnostics/stage4_usi.py ../RokuRokuShogi_nnue/build/Material/YaneuraOu-Material.exe (Join-Path $out 'usi-material-nnue-release.jsonl')

Gitでの保存方針

・検証プログラムは tests/diagnostics/stage4_*.py と
  tests/fixtures/stage4_cycle_engine.py を保存する。
・この説明、局面データ history.json と nnue-mate-history.json、3組の
  benchmark-conditions.json・benchmark-summary.json・benchmark-raw.jsonl を
  保存する。3組の計測生データは合計約0.45 MiBで、集計を再検証できる。
・unittest.txt、repeat-summary.json、soak-*.jsonl と PID 照合記録、
  position-memory.jsonl を保存する。長時間試験は定期サンプルなので、
  集計だけでは確認できないメモリ推移と終了前後の状態を確認できる。
・互換性の代表記録は gui-nnue-final.jsonl、gui-human.jsonl、
  gui-timed.jsonl、gui-mixed.jsonl、usi-nnue-mate.jsonl、
  usi-material-original.jsonl、usi-material-nnue-release.jsonl、
  gui-material-original.jsonl、gui-material-nnue-release.jsonl を保存する。
  実行ファイルが同じ名前でも識別できるよう、パスとハッシュの行を残す。
・反復試験の全ログ、重複するUSI・GUI全文ログ、絶対パスを含む原本は
  stage4-results/local/ に保管する。repeat-summary.json の log 欄は
  ローカル保管時の相対パス。Gitに残したログのパス表記はこのリポジトリの
  ルート基準で、標準ライブラリとVS Codeの場所は <python-stdlib>/ と
  <vscode-installation>/ で表す。
  実行ファイルのハッシュ、測定値、コマンドは保持する。
・再実行結果の出力先には stage4-results/local/<run-id>/ または
  Windowsの一時フォルダーを使い、この記録とは別に保管する。

Release Materialのアクセス違反の照合

usi-material-nnue-release.jsonl に、外部から強制終了していない
0xC0000005 が4試行分ある。ログのSHA-256は調査時点の
RokuRokuShogi_nnue/build/Material/YaneuraOu-Material.exe と一致した。
gui-material-nnue-release.jsonl では常駐化前後とも、後手の最初の探索で
プロセス異常終了となり、GUIはエンジンを回収した。
エンジンの ASSERT は失敗時にアドレス 0x1 への書き込みを実行する。
Windowsの書き込みアクセス違反の表示はこの経路と整合する。
調査時点のPEヘッダーでは DYNAMIC_BASE が有効。
各ダイアログの命令アドレスを照合できるWindowsイベントは取得できなかった。

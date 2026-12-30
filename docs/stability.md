# Windowsでの検証と計測

項目17の基準は `d3e0a401077a1071cf21a19ba05423afc9c9825d`、Python 3.12.10、PySide6・Qt 6.11.0。リポジトリのルートから、既存の仮想環境で実行する。Windowsの対話デスクトップ、Meiryo UI、Gitが必要。実行中はモーダル画面に触れず、電源設定と表示条件を揃える。実行器はWindows Job Objectを使用する。親ジョブによる制約で子を登録できない場合は失敗として扱う。

## 日常の確認と全件回帰

```powershell
$python = '.\.venv\Scripts\python.exe'
$runner = 'tests/diagnostics/stability.py'
& $python -B $runner quick
& $python -B $runner quick --test test_stability_runner --test test_record_analysis_gui
& $python -B $runner full
& $python -B $runner test-memory
& $python -B $runner gui
& $python -B $runner abnormal
```

- `quick` は時計、一時停止、USI、対局・検討の通信、基本GUI、PVを実行する。`--test` はモジュール、クラス、メソッドを追加指定できる。
- `full` はWindowsネイティブとオフスクリーンで独立に全件を実行する。`baseline-872.txt` は項目16統合後のIDを固定したもの。基準の欠落、重複、両環境の不一致、スキップ、期待失敗を含む未成功、実行数の不一致を失敗とする。追加テストは自動検出する。基準を現行の検出結果で自動更新しない。
- `gui` はオフスクリーンのFusion・Meiryo UIでライト／ダークと倍率1、1.25、1.5、2の8条件を別プロセスで実行する。画面の実デスクトップ確認は別途行う。
- `abnormal` は模擬USIの起動失敗、初期化、応答なし、異常終了、送信詰まり、stdout・stderrの大量受信、取消、アプリ終了などを試す。別の21試行で、パイプ保持なし・stdout・stderr・両方・親の異常終了、起動中の取消と起動期限超過を各3回観測する。

## 実エンジンと公開前の確認

下記は例。手元の検証用入力のパスに置き換える。エンジン、評価ファイル、配布物、GATの棋譜、負荷用データは別途用意する。NNUEの実行ファイルの隣に必要なDLL、オプション、`eval/nn.bin` を置く。WDLは検証済みStage 3配布ディレクトリ、GATは17局のZIP、denseは5,000手・4,985局面の棋譜と `dense.analysis.json` を含むディレクトリ。エンジンを作業用に複製し、元の配布物を保全する。入力とコードは実行前後でハッシュを照合する。

```powershell
$inputs = @(
    '--nnue', '.\engines\NNUE\YaneuraOu-NNUE.exe',
    '--material', '.\engines\Material\YaneuraOu-Debug-Material.exe',
    '--wdl', '.\engines\RokuRokuShogi-WDL-Experimental',
    '--gat', '.\fixtures\GAT2026.zip',
    '--dense', './fixtures/dense-input'
)
& $python -B $runner clock @inputs
& $python -B $runner compat @inputs
& $python -B $runner measure @inputs --repeats 3
& $python -B $runner profile @inputs --repeats 3
& $python -B $runner pressure-check @inputs
& $python -B $runner pressure @inputs
& $python -B $runner memory-short @inputs --repeats 3
& $python -B $runner memory-long @inputs
& $python -B $runner rehearsal @inputs
& $python -B $runner soak @inputs
& $python -B $runner endurance @inputs
& $python -B $runner release @inputs --repeats 3
```

- `clock` は制御時刻23条件と実NNUEの持ち時間・加算・秒読み・最短着手を検証する。手番開始、go、受信、通知、精算を別々に記録する。停止前後の手は通常手の集計から外し、元データには残す。各試行の終局時に拡張KI2を保存し、再読込した残高と時計設定を照合する。
- `compat` は別プロセスでの解析保存・再開、GATの実エンジン2種、C0001同意OFF／ON各3局、実エンジン2種での検討、Debug Materialの対局を実行する。棋譜・解析形式の回帰は `full` でも確認する。正式な統計的WDL対応は0件。
- `measure` は実NNUE対局、8,003行の模擬対局、同じPVと異なるPV各80,260行、大容量JSON、検討・解析12周を各試行で独立に実行する。標準は各3試行。終了時にウィンドウ破棄後の状態も記録する。
- `rehearsal` は検討・解析と混合操作を各3周実行する。`soak` はNNUEの持ち時間付き対局、閲覧、検討、棋譜解析を単一画面で1,800秒以上繰り返す。`endurance` はAI対AI、検討・解析、混合操作を各1,800秒以上実行する。`release` は全件・表示8条件・時計・異常系・互換性・反復計測・Material対局・長時間試験を順に実行する。90分以上を確保し、個別の所要時間も見込む。途中失敗で後続を止める。

## 最終総合検証（項目17 第6段階）

[総合検証記録](総合安定化・検証基盤の整備-総合検証.md)に各試行の条件と集計値を記載した。実行条件をそろえる場合は `run.json` の入力ハッシュ、コード、Qt環境、タスクを照合する。日常の試験に加えて、公開前に次を実行する。

```powershell
& $python -B $runner test-memory
& $python -B $runner gui
& $python -B $runner clock @inputs
& $python -B $runner abnormal
& $python -B $runner compat @inputs
& $python -B $runner measure @inputs --repeats 3
& $python -B $runner profile @inputs --repeats 3
& $python -B $runner endurance @inputs
```

- `test-memory` の両環境の `ids.txt` を、基準872件と直前の合格記録の891件に照合する。IDの欠落・重複、失敗・スキップ、追加の有無を別々に記録する。検証済みのIDは[最終891件の一覧](../tests/diagnostics/final-891.txt)にある。
- この回の耐久は `endurance` の3タスクを独立した実行に分けて並行した。各試行の実働1,800秒以上を `result.json` で確認する。Aは `wdl/B/games.jsonl`、BとCは `events.jsonl` で操作数、受信・保存、終了状態を照合する。時間比較のための単独計測は並行試験と分ける。
- 第6段階の追加診断は `tests/diagnostics` に収録し、結果を `artifacts/stability` に保存する。検証専用のスクリプトで、製品の起動時には読み込まれない。下記の `$nnue` は実行ファイルの絶対パス。実行したスクリプトのハッシュは `task.json` に記録する。

```powershell
$stage = 'tests/diagnostics'
$nnue = (Resolve-Path $inputs[1]).Path
& $python -B "$stage/stability_pause.py" pause windows 6 $nnue
& $python -B "$stage/stability_pause.py" pause offscreen 6 $nnue
& $python -B "$stage/stability_pause.py" clock windows 5 $nnue
& $python -B "$stage/stability_restart.py" windows $nnue 3
& $python -B "$stage/stability_restart.py" offscreen $nnue 3
```

- `stability_pause.py` の `pause` は模擬USIの通知順を固定し、`clock` は実NNUEで同じ時計試験に観測だけを追加する。`pause.jsonl` の `request` と `returned` を対にして、局面、探索ID、着手、終局理由、時計、メニューとボタンを比較する。状態の更新タイマーが予約中なら更新後の値も確認する。要求拒否は、停止済み・停止処理中・時間切れ・終局などの理由を確認してから判定する。
- `stability_restart.py` は実際の `main.main()` を別プロセスで起動し、試験用の設定で対局・中断・待った・新規対局・終了を検査する。停止処理中は再開できないため `can_resume_match()` を使う。
- `verify` は成功した試行の記録を照合する。失敗・中断は `summary.json`、`status.json`、`console.log` と診断ログで追跡する。成功記録で上書きしない。結果を比較する際は並行負荷、実行時刻、実際の手数、探索回数も併記する。

全件回帰の実行後、`$runPath` に `RUN` 行の出力先を設定し、次の照合を行う。差分が表示された場合はIDの変更理由を調べる。

```powershell
$stage = 'tests/diagnostics'
& $python -B $runner verify --run $runPath
if ($LASTEXITCODE -ne 0) { throw "Verification failed" }
foreach ($platform in 'windows', 'offscreen') {
    $ids = Get-Content (Join-Path $runPath "full-$platform/ids.txt") -Encoding utf8
    foreach ($file in 'baseline-872.txt', 'final-891.txt') {
        $expected = Get-Content (Join-Path $stage $file) -Encoding utf8
        $diff = Compare-Object $expected $ids -CaseSensitive
        if ($file -eq 'baseline-872.txt') { $diff = $diff | Where-Object SideIndicator -eq '<=' }
        if ($diff) {
            $diff
            throw "ID mismatch: $platform / $file"
        }
    }
}
```

## 応答性の比較（項目17 第5段階）

- `measure` の修正前後を `compare` で照合する。試行ごとの中央値、P95、P99、最大値を集約し、50／100／500msを超えた回数は分母も示す。試行が短い対局は標本数の差を記録する。大容量の描画は初回と選択後、読込はグラフと結果一覧を分ける。
- `profile` は同じ長いPV、異なる8種類のPV、模擬対局10探索、4,985局面のJSONを各3試行。対象関数を計測して `profile.json` に元の標本、`result.json` に統計を記録する。USIの受信時刻から、同じスナップショットの変換済み候補が表示されるまでを計測する。関数の計測は入れ子で、`_info` の一部で `_flush` が呼ばれる。詳細計測を `measure` の結果に混ぜない。
- `pressure-check` は2周、`pressure` は1,800秒以上。持ち時間付きNNUE、検討、解析、途中保存・再開に加え、各周で同じ5,000手の棋譜と大容量JSONを開き、2種類のグラフの各3点を選択する。固定32手の棋譜で模擬USIの異なる8種類の長いPVも検証する。採取は `events.jsonl` の `dense`、`long-pv`、`cycle`、`closed`、`destroyed` を比較する。照合用の結果と棋譜を試験中に1組保持する。
- 標準の長時間試験の外部監視枠は `pressure` が2,400秒、`memory-long` が3,000秒。関連試験と同時に動かすと総実行時間が延びるため、並行数・試行数・終了条件を記録する。タイムアウトの結果を成功から除外し、失敗履歴は残す。

## メモリ比較（項目17 第4段階）

- `test-memory` は `full` と同じ検査を各環境で実行し、`memory.json` にテストID単位の開始前・終了後のPrivate Bytes、Working Set、Pythonの割当ブロック数、ウィジェット数、トップレベルの型、スレッドと所要時間を記録する。テスト終了後のクリーンアップも測定に含む。ウィジェット全列挙の負荷があるので、通常の `full` の所要時間と混ぜない。最後の `resources.json` と `status.json` の一時ファイルも確認する。
- `memory-short` はAI対AI、検討、解析、混合を各12周ずつ独立したプロセスで反復。既定は各3試行。対局は5分の持ち時間、両側ともNNUEの12,000ノード。14手以降に停止、再開後に20手以上または終局まで進める。単独の検討・解析には固定32手の棋譜を使用。混合はその周の対局を使用する。解析範囲は11～14、検討は14手目から、120ms・MultiPV 2。途中保存、再読み込み、再開、変化手順、盤面反転、表示切替を含む。
- `memory-long` は同じ混合操作を単一画面で750周、かつ1,800秒以上実行する。基準と候補は同一環境で順に実行し、双方の `run.json` の入力、計画、計測コードのハッシュを確認する。周回数を固定し、エンジンの実際の着手数・探索数・読み込んだ棋譜の差は別に記載する。既存の `compare` は `measure` 用。これらのプロファイルでは `verify` 後に各記録を比較する。
- `events.jsonl` の `sample` を段階別に取り出す。短時間は `tracemalloc` の現在値、ピーク、計測器自体の使用量を記録。長時間では `tracemalloc` を使わず、Python割当ブロック、GC追跡数、製品型別の個数、GUIとエンジン別のメモリを記録する。診断は10周ごと、閉じた後、破棄後に循環GCを実施する。製品には定期GCを追加しない。
- ウォームアップ後の比較には6周目と12周目、長時間では375周目と750周目の差を使う。ログ行数・索引が上限到達前かどうかも記す。ピークは標本の最大Private Bytes、OSのピークコミットと区別する。終了時の `closed` と `destroyed` を分けて、メイン画面と独立したデバッグ画面の破棄、タイマー停止、ワーカー終了、回収済みのPIDと生成時刻、残留ファイルを確認する。GUIの診断用タイマーは試験中だけ稼働する。

- 固定棋譜で検討・解析を比較する場合は、隔離したコピーで `stability_cycles.py` の `request_current_replay()` を `request_file_replay(self.root / "original.ki2")` に置き換え、各周の入力を照合する。第4段階では実行時の補助コードと入力を記録に保存した。通信順序・探索条件と対局は共通。並行試験で負荷が増える場合は事前に監視枠を確認する。監視期限到達は失敗で、完了周数、時間、回収を別に記録する。
- 全件回帰終了後は `resources.json` のウィジェット、稼働タイマー、ワーカーを確認する。終了時は0を期待する。テスト内の `close()` で非表示と終了を確認し、保存・回収の終了後に `destroy_main_window` でその試験が所有する2画面を破棄する。独立した画面は所有する試験が `destroy_widgets` で破棄する。全画面の一括破棄は行わない。
- タイムアウト後に検証用の複製が残った場合は、PID・生成時刻とJob終了、実行ディレクトリの範囲、`status.json` と原本のハッシュを確認する。ログは上書きせず、一意の途中結果は保管し、当該試験が生成した複製だけを回収する。エンジンの原本に触れない。

## 証跡の読み方

既定の出力先は `artifacts/stability`。`--out` で親ディレクトリを指定できる。その下にUTC日時とUUIDを組み合わせた実行ごとのディレクトリができる。同時実行でも別の出力先となる。ディレクトリを丸ごと保管する。入力の絶対パスや棋譜を含むため公開対象から除外する。

- `run.json` はGit、差分の有無とハッシュ、入力と実行計画を保持する。`task.json` と `environment.json` は個別の条件、PIDと版を記録する。
- `console.log`、`unittest.txt`、`ids.txt`、`passed.json`、`counts.json` で進行・結果を照合する。`stacks.txt` は監視期限の80%でのスタック用で、正常終了時は空でもよい。
- `resources.json` はワーカー終了直前の状態。Jobへの登録はテスト開始前に済ませる。子孫の終了をチェックし、期限超過時はそのJobを閉じる。対象外のPIDの一括終了は行わない。`status.json` は終了コード、時間、所有プロセス数、残った設定ファイル、ログのハッシュを持つ。
- `summary.json` は計画と各結果を結び付ける。中断でこれが生成されなかった場合も失敗。実行器の終了コードと検証結果を両方確認する。`passed` は試行が成立したことを示す。現行版の不具合を再現する試行では観測値を別に判定する。

```powershell
& $python -B $runner verify --run $runPath
& $python -B $runner compare --reference $baselinePath --run $candidatePath
```

各変数には実行器の `RUN` 行に出たディレクトリを渡す。`verify` は保存結果を読み直し、必要ファイル、ID、件数、終了状態、ハッシュを照合する。`compare` は入力、試験条件、試行数、Python・Qt環境の一致を確認し、負荷別に試行の中央値と観測幅を返す。PC、電源設定、並行負荷なども揃え、計測コードが変わった場合は基準版で測り直す。連続試験は単独で実行する。

## 時計と異常時の判定

- `clock` の `receipt_elapsed_ns` は手番開始から受信までの時間。通知待ちを除いて合法性確認を加算する。通常手の消費0msは受信までが1ms未満かを照合する。制御試験で0.9ms、4ms、4.9msを100回ずつ入力した場合の精算はそれぞれ0、400、400ms。停止前後の区間は手番内で合算する。
- `pipes/cases.jsonl` の `reap_ms` は終了要求から通信回収まで。`pending` は途中の状態で、`final` は回収を確認した状態。パイプ保持では `ERROR` の後に `FINISHED` が届き、無関係な子を終了させずに通信を回収できることを確認する。模擬の子自身の終了も確認する。起動を保留している間は `STARTING`、回収未完了であることを検証する。

## 判定の手順

- `samples.json`、`dense.json`、`events.jsonl`、`result.json` を参照する。時間単位はms。P95・P99は昇順の切り上げ順位。50・100・500msを厳密に超えた回数と標本数を併記する。端数を丸めたタイマー試料は0.1ms刻み。読み込みは各試行4標本なので上位分位は最大値と一致する。
- 各試行の指標の中央値を中心に、基準試行の最大絶対偏差を許容幅とする。3試行での暫定値であり、統計的な信頼区間ではない。上側を超えた場合は同一条件で基準と候補を再計測し、再現する悪化の原因を確認する。通常時の操作不能、時計・結果の不整合、回収失敗は数値比較に先立ち不合格とする。
- メモリは各周のPrivate Bytes、Working Set、Python割当、計測器自身の使用量、関連オブジェクト、ウィジェット、スレッド、タイマー、エンジンを分けて見る。初回からの増加、観測ピーク、後半の1周当たりの差分を比較する。計測器を有効にした短時間試験と無効の長時間試験を分ける。増加が持続する場合は長時間の同一操作で再確認する。
- 長時間試験では操作数、探索数、棋譜の一致、終了後の回収、途中の応答を確認する。新しいPCや新しい負荷で過去の数値を直接合否に使わない。

# `morino` ブランチ: 上りのみのトラフィック + ACK で測る下り PER

`icc` ブランチをコピーし、**トラフィックと PER の測り方だけ**を変えたブランチ。
干渉判定の3手法 (提案手法 / ΔPER のみ / RSSI のみ)、AUC とブートストラップ、
作図は `icc` のものをそのまま使う。

## 1. 目的

`icc` は各 PAN で次の2方向にデータを流し、端末ごとの
ΔPER = 下りPER − 上りPER を干渉の材料にしていた。

- 下り: コーディネータ → 各端末 (30アプリ)
- 上り: 各端末 → コーディネータ (30アプリ)

実際の IoT のトラフィックは上り (センサ値の報告) が主で、下りのデータはほとんど無い。
そこで `morino` では **下りのデータを流さず、上りだけ (ACK あり)** にする。
下りの PER は、コーディネータが上りのデータに返す **ACK フレーム**から測る。
この条件で干渉検知の AUC がどう変わるかを見る。

## 2. トラフィック

| 項目 | icc | morino |
|---|---|---|
| 下りデータ (コーディネータ → 端末) | 30アプリ | **なし** |
| 上りデータ (端末 → コーディネータ) | 30アプリ、ACK あり | 30アプリ、ACK あり (同じ) |
| 負荷の換算で PAN の容量を分け合うアプリ数 `APPS_PER_PAN` | 60 | **30** |

`offered_load_pps()` は「PAN 全体の提供負荷が飽和容量の x % になる、1アプリあたりの
送信レート」を返す。アプリ数を 30 に直すので、**負荷 x % の意味 (飽和容量に対する比)
は icc と同じ**になる (1端末あたりの上りのレートは icc の2倍になる)。
飽和容量の計算 (`exchange_cycle_sec()`) は、データ1フレームと ACK のやり取りの
所要時間なのでそのまま使う。

負荷のグリッド (20〜100%)、帯域 12 パターン、seed 100、端末の配置は icc と同じで、
合計 12 × 5 × 5 × 100 = 30,000 ラン。

## 3. PER の定義

どちらも**送信1回ごと**の誤り率。

```
上り PER = 1 − (コーディネータが受信した Data フレーム数) / (端末が送信した Data フレーム数)
下り PER = 1 − (端末が受信した ACK 数)                    / (コーディネータが送信した ACK 数)
```

| 量 | トレースのイベント | 数えるノード |
|---|---|---|
| 端末が送信した Data | `DrIotMac … Tx-DATA` (再送も1回として数える) | 端末 |
| コーディネータが受信した Data | `DrIotMac … RxFrame … FrameType= Data` | コーディネータ (自分の PAN の端末から来たものだけ) |
| コーディネータが送信した ACK | `DrIotMac … Tx-ACK … ForPktId= <端末>_<番号>` | コーディネータ (宛先は ForPktId の端末) |
| 端末が受信した ACK | `DrIotMac … RxFrame … FrameType= ACK` | 端末 |

- ACK は再送されないので、ACK の数え方は自然に「送信1回ごと」になる。上りもそれに
  合わせて、icc の「決着したフレーム数」(MAC カウンタ4種の和) ではなく
  **送信の試行回数** (Tx-DATA の行数) を分母にする。これで両方向とも
  「1回送ったものが届く確率」で揃い、ΔPER = 下り − 上り が同じ尺度の差になる。
- 分子はどちらも受信の回数で、分母の送信の回数を超えない (重複受信も1回の送信に
  1回しか対応しない)。icc の one-side の定義で起きていた「受信数 > 分母で PER が負になる」
  ことは構造上起きない。`analyze_csv.py` の `CLIP_STATS` は健全性チェックとして残し、
  0 件であることを確認する。
- 端末が受信する ACK の `RxFrame` は、MAC が自分の送ったフレームに対する ACK と
  照合できたときにしか出ない (`driot_mac.cpp:1245`)。
- RSSI は icc と同じく、コーディネータが各端末から受信した Data フレームの平均。
- **driot / base_simulator の C++ は変えない。** 必要なイベントはすでにトレースに出ている。

## 4. 時間軸 (simultaneous のみ)

新しい PER は MAC カウンタ (macTxSuccessCount など) を使わないので、icc の
sequential (5つのカウンタを 200 s ずつ順に測る) は意味を持たない。
測定は 200 s の窓1つ (simultaneous、図での呼び名は single-query) だけにする。

```
    0 –  20   ウォームアップ (送信なし)
   20 – 220   測定窓 (アプリが上りのデータを生成し、全カウントをここで数える)
  220 – 260   ドレイン (キューに残ったフレームを捌き切る)
```

1ランは 1060 s → **260 s** になり、計算時間はおよそ 1/4 になる。
カウントはイベント (送信または受信) の時刻が測定窓 [20, 220) に入るものだけ。
窓の境界をまたぐ Data と ACK のずれは数 ms で、200 s の窓に対しては無視できる。

sequential の解析と図 (`detection_lines_sequential/`、モード比較の図など) は出さない。
`analyze_csv.MEASUREMENT_MODES` を `("simultaneous",)` にし、`run_analysis.sh` と
`sbatch_reanalyze.sh` のモードのループも simultaneous だけにする。
`plot_figures.sh` は検知結果 CSV が無いモードを自分で飛ばすので変えていない。

## 5. 変更したファイル

| ファイル | 変更 |
|---|---|
| `script/interference_2pan_config.py` | コーディネータの CBR を外す、`APPS_PER_PAN = NUM_DEVICE`、時間軸を窓1つ (260 s) に |
| `script/create_csv.py` | トレースから端末ごとに UL_Tx / UL_Rx / ACK_Tx / ACK_Rx / RSSI を数える形に書き直し |
| `script/analyze_csv.py` | PER を `_ul_per()` / `_ack_per()` に置き換え、測定モードを simultaneous のみに |
| `script/run_analysis.sh`, `script/sbatch_reanalyze.sh` | モードのループを simultaneous だけに |

`sbatch_jobs.sh` と作図のスクリプトは変えていない。

## 6. 検証

### 済み (手元の Mac、シミュレータは動かさずに)

- **生成**: `interference_2pan_config.py` で干渉あり／なしの対を1組生成した。
  `simulation-time = 260.0`、CBR は端末の 60 アプリだけ (`driotcbr_1_*` / `driotcbr_2_*` は無い)、
  `traffic-end-time = 220.0`。全組み合わせは 30,000。
- **トレースの書式**: `source/driot/sim` に `ForPktId=`、`RxDupFrame` の文字列が入っていることを
  確認した (`strings`)。列の位置は `driot_mac.cpp` の出力コードと照合した。
- **パーサ**: 書式どおりの合成トレース (ACK が落ちて再送 → RxDupFrame、Data が落ちて再送、
  窓の外の送信、PAN2 の端末) で `create_csv.py` を回し、
  UL_Tx=4 / UL_Rx=3 (うち Dup 1) / ACK_Tx=3 / ACK_Rx=2 / 窓外は数えない、と手計算どおりになった。
- **解析と作図**: 合成した `simulation_results.csv` (全条件 × 8 seed) で `run_analysis.sh` を
  最後まで回した。検知結果 900 行、クリップ 0 件、折れ線・ヒートマップ・ROC・スコア分布が出力された。

### 未 (クラスタか Docker で実機のトレースを使って確かめる)

1. 1ランだけ `./sim` で回し、`.trace` で `Tx-ACK … ForPktId=` と `RxDupFrame` の行を目視確認する。
2. `create_csv.py` の出力で、各端末について `ACK_Tx == UL_Rx`、`UL_Rx ≤ UL_Tx`、`ACK_Rx ≤ ACK_Tx`、
   診断値 (`CoordRxFromOtherPan` など) が 0 であることを確認する。
3. 干渉ありの条件で ACK の PER が 0 より大きくなっていることを確認する。

import os
import sys
import glob
import re
import csv

# =====================================================================
# morino ブランチ: 上りのみのトラフィック + ACK で測る下り PER
# =====================================================================
# 端末ごとに、測定窓の中で起きた次の4つのイベントを数える (docs/morino.md §3)。
#
#   UL_Tx   端末の Ev= Tx-DATA の行数 (再送も1回として数える = 送信の試行回数)
#   UL_Rx   コーディネータが受信した上りの Data フレーム数
#           = Ev= RxFrame (FrameType= Data) + Ev= RxDupFrame (FrameType= Data)
#   ACK_Tx  コーディネータの Ev= Tx-ACK のうち、ForPktId の送信元がその端末のもの
#   ACK_Rx  端末の Ev= RxFrame (FrameType= ACK)
#
#   上り PER = 1 - UL_Rx  / UL_Tx
#   下り PER = 1 - ACK_Rx / ACK_Tx      (analyze_csv.py の _ul_per() / _ack_per())
#
# UL_Rx に RxDupFrame を足す理由:
#   driot_mac.cpp の ProcessDataFrame() は、既に受け取ったフレームの再送 (ACK が
#   失われたために端末が送り直したもの) を RxFrame ではなく RxDupFrame として出す。
#   それでも ACK は毎回返す。RxFrame だけを数えると、ACK が落ちて再送された分が
#   上りの損失として二重に数えられ、上り PER が ACK 損失で膨らむ。電波としては
#   届いているので、送信1回ごとの PER では受信に数える。
#   この結果、ACK_Tx と UL_Rx は (同じ時刻に起きるイベントなので) 一致するはずで、
#   これが健全性チェックになる。
#
# 端末が受け取る ACK の RxFrame は、MAC が自分の送ったフレームの Seq と照合できた
# ときにしか出ない (driot_mac.cpp:1245)。ImmAck にはアドレスが無いので、
# 他 PAN のコーディネータの ACK と Seq が偶然一致すれば受理される (規格どおりの挙動)。
# その場合 ACK_Rx > ACK_Tx となり得るが、analyze_csv.py の CLIP_STATS で件数を出す。
#
# コーディネータは自分に関連付いていない端末の Data を RxFrame/RxDupFrame を出す前に
# 捨てる (ProcessDataFrame の IsAssociatedDevice) ので、他 PAN の端末のフレームは
# 原理的に数えられない。念のため PAN の対応 (コーディネータ1 <-> PAN1 の端末) を
# 確かめ、合わないものは診断値に回す。
#
# RSSI は icc と同じく、コーディネータが RxFrame (Data) で受信したフレームの平均。
# RxDupFrame には RSSI が出ないので含めない。

# 測定窓は生成側 (interference_2pan_config) を唯一の定義元にする。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from interference_2pan_config import simultaneous_window  # noqa: E402

# 測定窓 [start, end)
MEASURE_WINDOW = simultaneous_window()

# コーディネータのノードID -> PAN 番号
COORDINATOR_PAN = {1: 1, 2: 2}


def _in_window(t, window):
    """時刻 t が窓 [start, end) に入っているか。終端は含まない。"""
    return window[0] <= t < window[1]


def _src_node_of(pkt_id):
    """'3_15' のような PktId から送信元ノードIDを取り出す。読めなければ None。"""
    try:
        return int(pkt_id.split('_')[0])
    except (ValueError, AttributeError):
        return None


def parse_trace_file(filepath, num_device):
    pan1_devices = list(range(3, 3 + num_device))
    pan2_devices = list(range(3 + num_device, 3 + 2 * num_device))
    all_devices = pan1_devices + pan2_devices
    device_pan = {dev: 1 for dev in pan1_devices}
    device_pan.update({dev: 2 for dev in pan2_devices})

    ul_tx = {dev: 0 for dev in all_devices}      # 端末の Tx-DATA
    ul_rx = {dev: 0 for dev in all_devices}      # コーディネータの RxFrame + RxDupFrame (Data)
    ul_rx_dup = {dev: 0 for dev in all_devices}  # うち RxDupFrame (内訳の確認用)
    ack_tx = {dev: 0 for dev in all_devices}     # コーディネータの Tx-ACK (その端末宛て)
    ack_rx = {dev: 0 for dev in all_devices}     # 端末の RxFrame (ACK)
    deq = {dev: 0 for dev in all_devices}        # 端末の DataFrameDequeued (新規フレーム数)
    rssi_sum = {dev: 0.0 for dev in all_devices}
    rssi_n = {dev: 0 for dev in all_devices}

    # 診断値 (いずれも 0 になるはず)
    diag = {
        "CoordRxFromOtherPan": 0,   # コーディネータが他 PAN の端末の Data を受信した
        "CoordTxAckUnknownDst": 0,  # Tx-ACK の宛先が自 PAN の端末として読めなかった
        "CoordTxData": 0,           # コーディネータが Data を送信した (下りは流さないはず)
    }

    # ファイル名からメタデータを抽出
    filename = os.path.basename(filepath)
    match = re.search(r'dist_(\d+)m_channel_(\d+)_vs_(\d+)_pan1_(\d+)_pan2_(\d+)_seed(\d+)', filename)
    if not match:
        return None  # 形式が違うファイルはスキップ

    distance = int(match.group(1))
    pan1_ch = int(match.group(2))
    pan2_ch = int(match.group(3))
    pan1_offload = int(match.group(4))
    pan2_offload = int(match.group(5))
    seed = int(match.group(6))

    # 行の形 (空白区切り):
    #   T= <t> N= <node> M= DrIotMac Id= driot Ev= <event> <key>= <value> ...
    #   parts[1]=時刻, parts[3]=ノード, parts[5]=モデル, parts[9]=イベント
    #   Tx-DATA    : PktId= [11] Retry= [13] Seq= [15] DestN= [17]
    #   Tx-ACK     : PktId= [11] Seq= [13] ForPktId= [15]
    #   RxFrame    : PktId= [11] FrameBytes= [13] FrameType= [15] Seq= [17] ... RSSI [19]
    #   RxDupFrame : PktId= [11] FrameBytes= [13] FrameType= [15] Seq= [17]
    with open(filepath, 'r') as f:
        for line in f:
            parts = line.split()
            if len(parts) < 10 or parts[5] != "DrIotMac":
                continue
            ev = parts[9]
            if ev not in ("Tx-DATA", "Tx-ACK", "RxFrame", "RxDupFrame", "DataFrameDequeued"):
                continue
            try:
                t_sec = float(parts[1])
                node_id = int(parts[3])
            except ValueError:
                continue
            if not _in_window(t_sec, MEASURE_WINDOW):
                continue

            if ev == "Tx-DATA":
                if node_id in device_pan:
                    ul_tx[node_id] += 1
                elif node_id in COORDINATOR_PAN:
                    diag["CoordTxData"] += 1

            elif ev == "DataFrameDequeued":
                if node_id in device_pan:
                    deq[node_id] += 1

            elif ev == "Tx-ACK":
                if node_id not in COORDINATOR_PAN or len(parts) < 16:
                    continue
                dst = _src_node_of(parts[15])
                if dst in device_pan and device_pan[dst] == COORDINATOR_PAN[node_id]:
                    ack_tx[dst] += 1
                else:
                    diag["CoordTxAckUnknownDst"] += 1

            else:  # RxFrame / RxDupFrame
                if len(parts) < 16:
                    continue
                frame_type = parts[15]
                if frame_type == "ACK":
                    if ev == "RxFrame" and node_id in device_pan:
                        ack_rx[node_id] += 1
                    continue
                if frame_type != "Data" or node_id not in COORDINATOR_PAN:
                    continue
                src = _src_node_of(parts[11])
                if src not in device_pan:
                    continue
                if device_pan[src] != COORDINATOR_PAN[node_id]:
                    diag["CoordRxFromOtherPan"] += 1
                    continue
                ul_rx[src] += 1
                if ev == "RxDupFrame":
                    ul_rx_dup[src] += 1
                elif len(parts) > 19:
                    try:
                        rssi_sum[src] += float(parts[19])
                        rssi_n[src] += 1
                    except ValueError:
                        pass

    # 受信0の端末は RSSI を 0.0 にする (analyze_csv.py が「受信できなかった端末」の
    # 番兵として使う。dBm の実測値がちょうど 0 になることはない)。
    rssi_avg = {dev: (rssi_sum[dev] / rssi_n[dev] if rssi_n[dev] > 0 else 0.0)
                for dev in all_devices}

    row = [pan1_ch, pan2_ch, distance, pan1_offload, pan2_offload, seed]
    # 並び順は generate_header() と厳密に一致させること
    for devs in (pan1_devices, pan2_devices):
        row.extend([ul_tx[d] for d in devs])
        row.extend([ul_rx[d] for d in devs])
        row.extend([ul_rx_dup[d] for d in devs])
        row.extend([ack_tx[d] for d in devs])
        row.extend([ack_rx[d] for d in devs])
        row.extend([deq[d] for d in devs])
        row.extend([round(rssi_avg[d], 4) for d in devs])
    row.extend([diag[k] for k in DIAG_NAMES])
    return row


DIAG_NAMES = ["CoordRxFromOtherPan", "CoordTxAckUnknownDst", "CoordTxData"]


def generate_header(num_device):
    pan1_devs = list(range(3, 3 + num_device))
    pan2_devs = list(range(3 + num_device, 3 + 2 * num_device))

    header = ["PAN1_CH", "PAN2_CH", "Distance", "PAN1_Offload", "PAN2_Offload", "Seed"]
    for pan, devs in (("PAN1", pan1_devs), ("PAN2", pan2_devs)):
        header.extend([f"{pan}_Dev{d}_UL_Tx" for d in devs])
        header.extend([f"{pan}_Dev{d}_UL_Rx" for d in devs])
        header.extend([f"{pan}_Dev{d}_UL_RxDup" for d in devs])
        header.extend([f"{pan}_Co_to_Dev{d}_ACK_Tx" for d in devs])
        header.extend([f"{pan}_Dev{d}_ACK_Rx" for d in devs])
        header.extend([f"{pan}_Dev{d}_Deq" for d in devs])
        # 接尾辞 _simultaneous は analyze_csv.py の COLUMN_SUFFIX に合わせたもの
        header.extend([f"{pan}_PC_RSSI_Avg_from_Dev{d}_simultaneous" for d in devs])
    header.extend(DIAG_NAMES)
    return header

def main():
    # --- ヘッダーだけを書き出すモード (並列マージ用) ---
    # 使い方: python3 create_csv.py --header-only <num_device> <output_csv>
    if len(sys.argv) >= 2 and sys.argv[1] == "--header-only":
        if len(sys.argv) < 4:
            print("Usage: python3 create_csv.py --header-only <num_device> <output_csv>")
            sys.exit(1)
        num_device = int(sys.argv[2])
        output_csv = sys.argv[3]
        header = generate_header(num_device)
        with open(output_csv, 'a', newline='') as f:
            csv.writer(f).writerow(header)
        print(f"Header written to {output_csv}")
        return

    if len(sys.argv) < 4:
        print("Usage: python3 create_csv.py <trace_dir> <num_device> <output_csv> [manifest_file]")
        sys.exit(1)

    trace_dir = sys.argv[1]
    num_device = int(sys.argv[2])
    output_csv = sys.argv[3]
    # manifest_file が渡された場合は、そこに列挙された .trace ファイルだけを処理する
    # (並列実行の各チャンクが自分の担当ファイルだけを処理するための引数)
    manifest_file = sys.argv[4] if len(sys.argv) > 4 else None

    if manifest_file:
        with open(manifest_file, 'r') as mf:
            trace_files = [line.strip() for line in mf if line.strip()]
        # チャンクの部分CSVにはヘッダーを書かない（後でマージ時に1回だけ書く）
        write_header = False
    else:
        trace_files = glob.glob(os.path.join(trace_dir, "*.trace"))
        write_header = not os.path.isfile(output_csv)

    if not trace_files:
        print(f"No .trace files found for {manifest_file or trace_dir}")
        sys.exit(1)

    header = generate_header(num_device)

    # CSV書き込み
    with open(output_csv, 'a', newline='') as f:
        writer = csv.writer(f)

        if write_header:
            writer.writerow(header)

        for filepath in trace_files:
            row = parse_trace_file(filepath, num_device)
            if row:
                writer.writerow(row)

    print(f"Successfully aggregated {len(trace_files)} trace files to {output_csv}")

if __name__ == "__main__":
    main()

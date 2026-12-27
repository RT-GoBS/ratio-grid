#!/usr/bin/env python3
"""ratio_midi.py — 整数比を MIDI ノートの「長さ」に変換するツール。

役割分担:
  - 姉妹ツール groove_shift.py（~/workspace/tools/groove-midi-tool/）は
    ノートの「位置」をずらす担当で、ノート長は保存する設計。
  - 本ツールは「長さ」担当。開始位置は変えず、ノート長だけを比率で決める。

理論の約束事（整数比の方法論）:
  - 周期 span（何拍分か）の長さを比率の総和で割り、各区間の長さを出す。
    区間長の総和は span と厳密に一致する（整数化の誤差は最後の区間に
    寄せて吸収する）。そのため周期の開始位置はテンポ位置からドリフト
    しない。
  - PPQ（ticks per beat）は 480 を既定にする。

モード:
  - convert: 既存 MIDI の各ノートについて、開始位置が属する比率区間を
    求め、ノート長を「その区間の長さ × length_scale」に書き換える。
  - generate: 比率区間の開始位置にノートを置く MIDI を直接生成する。

MIDI の読み書きは標準ライブラリのみで自前実装する（mido 不要）。
読みは SMF format 0/1、書き出しは format 0。
変換・生成のあと、出力 MIDI を読み戻して比率どおりかを自動検証し、
結果を標準出力に出す。
"""
import argparse
import struct
import sys


# ================================================================ 比率まわり
def parse_ratio(text):
    """'3:2' のような文字列を [3, 2] のリストにする。"""
    try:
        parts = [int(x) for x in text.split(":") if x.strip() != ""]
    except ValueError:
        raise ValueError(f"比率の形式が不正です: {text!r}（例: \"3:2\"）")
    if len(parts) < 2 or any(p <= 0 for p in parts):
        raise ValueError(f"比率は 2 つ以上の正の整数が必要です: {text!r}")
    return parts


def interval_ticks(ratio, span_ticks):
    """span_ticks を比率で割った区間長（整数 tick）の列。

    丸め誤差は最後の区間に寄せ、総和を span_ticks と厳密に一致させる。
    """
    total = sum(ratio)
    iv = []
    acc = 0
    for r in ratio[:-1]:
        v = span_ticks * r // total
        iv.append(v)
        acc += v
    iv.append(span_ticks - acc)
    if any(v <= 0 for v in iv):
        raise ValueError("区間長が 0 以下になりました"
                         "（span が短すぎるか比率が極端です）")
    return iv


def resolve_span_ticks(ratio, span_beats, per_beat, ppq):
    """周期 span の tick 数を決める。

    既定: 1 拍に全要素を収める（span = 1 拍）。
    --per-beat: 1 要素 = 1 拍（span = 要素数 拍）。
    --span-beats があればそれを優先する。
    """
    if span_beats is not None:
        beats = span_beats
    elif per_beat:
        beats = len(ratio)
    else:
        beats = 1
    ticks = int(round(beats * ppq))
    if ticks <= 0:
        raise ValueError("span が 0 以下です")
    return ticks


def interval_index(pos_in_span, iv):
    """span 内位置 pos_in_span が属する区間のインデックス。"""
    acc = 0
    for j, v in enumerate(iv):
        if pos_in_span < acc + v:
            return j
        acc += v
    return len(iv) - 1


# ================================================================ 最小 SMF 入出力
def _read_vlq(data, pos):
    value = 0
    while True:
        b = data[pos]
        pos += 1
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            return value, pos


def _write_vlq(value):
    if value < 0:
        raise ValueError("負のデルタタイムは書けません")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append(0x80 | (value & 0x7F))
        value >>= 7
    return bytes(reversed(out))


class Event:
    """絶対 tick 付きイベント。kind は 'note_on' / 'note_off' / 'other'。"""
    __slots__ = ("tick", "kind", "channel", "note", "velocity", "raw")

    def __init__(self, tick, kind, channel=0, note=0, velocity=0, raw=None):
        self.tick = tick
        self.kind = kind
        self.channel = channel
        self.note = note
        self.velocity = velocity
        self.raw = raw  # 'other' 用: ステータス以降の生バイト列（デルタ除く）


def read_smf(path):
    """SMF を読み、(ppq, [Event, ...]) を返す。全トラックを絶対 tick で統合する。

    テンポ等のメタイベントは 'other' として生バイトのまま保持する。
    ノートオフは note_on(velocity=0) も note_off に正規化する。
    """
    with open(path, "rb") as f:
        data = f.read()
    if data[0:4] != b"MThd":
        raise ValueError("MIDI ファイルではありません（MThd が無い）")
    hlen = struct.unpack(">I", data[4:8])[0]
    _fmt, ntrk, division = struct.unpack(">HHH", data[8:14])
    if division & 0x8000:
        raise ValueError("SMPTE 分解能の MIDI は未対応です")
    ppq = division
    pos = 8 + hlen
    events = []
    for _ in range(ntrk):
        if data[pos:pos + 4] != b"MTrk":
            raise ValueError("MTrk チャンクが見つかりません")
        tlen = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        tend = pos + 8 + tlen
        pos += 8
        tick = 0
        status = None
        while pos < tend:
            delta, pos = _read_vlq(data, pos)
            tick += delta
            b = data[pos]
            if b & 0x80:
                status = b
                pos += 1
            if status is None:
                raise ValueError("ランニングステータスが先行していません")
            hi = status & 0xF0
            if status == 0xFF:  # メタイベント
                mtype = data[pos]
                mlen, p2 = _read_vlq(data, pos + 1)
                raw = bytes([0xFF, mtype]) + _write_vlq(mlen) \
                    + data[p2:p2 + mlen]
                events.append(Event(tick, "other", raw=raw))
                pos = p2 + mlen
            elif status in (0xF0, 0xF7):  # SysEx
                mlen, p2 = _read_vlq(data, pos)
                raw = bytes([status]) + _write_vlq(mlen) + data[p2:p2 + mlen]
                events.append(Event(tick, "other", raw=raw))
                pos = p2 + mlen
            elif hi in (0x80, 0x90):  # note_off / note_on
                note, vel = data[pos], data[pos + 1]
                pos += 2
                ch = status & 0x0F
                if hi == 0x90 and vel > 0:
                    events.append(Event(tick, "note_on", ch, note, vel))
                else:
                    events.append(Event(tick, "note_off", ch, note, vel))
            elif hi in (0xA0, 0xB0, 0xE0):  # 2 データバイト
                raw = bytes([status, data[pos], data[pos + 1]])
                events.append(Event(tick, "other", raw=raw))
                pos += 2
            elif hi in (0xC0, 0xD0):  # 1 データバイト
                raw = bytes([status, data[pos]])
                events.append(Event(tick, "other", raw=raw))
                pos += 1
            else:
                raise ValueError(f"未対応のステータスです: {status:#x}")
        pos = tend
    events.sort(key=lambda e: e.tick)  # 安定ソート（同 tick は元の順序）
    return ppq, events


def write_smf(path, ppq, events):
    """format 0 で書き出す。events は絶対 tick 付き Event の列。"""
    ordered = sorted(events, key=lambda e: e.tick)
    body = bytearray()
    prev = 0
    for ev in ordered:
        body += _write_vlq(ev.tick - prev)
        prev = ev.tick
        if ev.kind == "note_on":
            body += bytes([0x90 | ev.channel, ev.note, ev.velocity])
        elif ev.kind == "note_off":
            body += bytes([0x80 | ev.channel, ev.note, 0])
        else:
            body += ev.raw
    body += _write_vlq(0) + b"\xff\x2f\x00"  # End of Track
    with open(path, "wb") as f:
        f.write(b"MThd" + struct.pack(">IHHH", 6, 0, 1, ppq))
        f.write(b"MTrk" + struct.pack(">I", len(body)) + bytes(body))


def pair_notes(events):
    """note_on/note_off をペアリングしノートの列を返す。

    戻り値: [(start, end, channel, note, velocity), ...]（開始順）。
    ペアの無い note_off は捨て、閉じていない note_on はファイル終端で閉じる。
    """
    stacks = {}
    notes = []
    last_tick = 0
    for ev in events:
        last_tick = max(last_tick, ev.tick)
        key = (ev.channel, ev.note)
        if ev.kind == "note_on":
            stacks.setdefault(key, []).append(ev)
        elif ev.kind == "note_off":
            if stacks.get(key):
                on = stacks[key].pop(0)
                notes.append((on.tick, ev.tick, on.channel, on.note,
                              on.velocity))
    for (ch, note), queue in stacks.items():
        for on in queue:
            notes.append((on.tick, max(last_tick, on.tick + 1), ch, note,
                          on.velocity))
    notes.sort(key=lambda n: n[0])
    return notes


# ================================================================ 変換・生成
def expected_duration(start_tick, iv, span_ticks, length_scale):
    """開始位置が属する区間から決まるノート長（tick、最小 1）。"""
    j = interval_index(start_tick % span_ticks, iv)
    return max(1, int(round(iv[j] * length_scale)))


def trim_overlaps(notes):
    """同じ (channel, pitch) の次のノートオンと重なるノートオフを切り詰める。

    notes は [start, end, channel, note, velocity] のリスト（変更する）。
    """
    by_key = {}
    for n in notes:
        by_key.setdefault((n[2], n[3]), []).append(n)
    for group in by_key.values():
        group.sort(key=lambda n: n[0])
        for cur, nxt in zip(group, group[1:]):
            if cur[1] > nxt[0]:
                cur[1] = max(cur[0] + 1, nxt[0]) if nxt[0] > cur[0] \
                    else cur[0] + 1


def notes_to_events(notes):
    evs = []
    for start, end, ch, note, vel in notes:
        evs.append(Event(start, "note_on", ch, note, vel))
        evs.append(Event(end, "note_off", ch, note, 0))
    return evs


def convert(in_path, out_path, ratio, span_beats, per_beat, length_scale):
    ppq, events = read_smf(in_path)
    span_ticks = resolve_span_ticks(ratio, span_beats, per_beat, ppq)
    iv = interval_ticks(ratio, span_ticks)
    notes = [list(n) for n in pair_notes(events)]
    for n in notes:
        dur = expected_duration(n[0], iv, span_ticks, length_scale)
        n[1] = n[0] + dur
    trim_overlaps(notes)
    others = [e for e in events if e.kind == "other"]
    write_smf(out_path, ppq, others + notes_to_events(notes))
    return ppq, span_ticks, iv, len(notes)


def generate(out_path, ratio, span_beats, per_beat, length_scale,
             bars, beats_per_bar, pitches, bpm, ppq, velocity):
    span_ticks = resolve_span_ticks(ratio, span_beats, per_beat, ppq)
    iv = interval_ticks(ratio, span_ticks)
    total_ticks = bars * beats_per_bar * ppq
    # テンポメタイベント（µs/拍）
    tempo = int(round(60_000_000 / bpm))
    tempo_ev = Event(0, "other", raw=b"\xff\x51\x03" + tempo.to_bytes(3, "big"))
    notes = []
    starts = []
    pos = 0
    while pos < total_ticks:
        for v in iv:
            if pos < total_ticks:
                starts.append((pos, v))
            pos += v
    for start, seg in starts:
        dur = max(1, int(round(seg * length_scale)))
        end = min(start + dur, total_ticks)
        for p in pitches:
            notes.append([start, end, 0, p, velocity])
    trim_overlaps(notes)
    write_smf(out_path, ppq, [tempo_ev] + notes_to_events(notes))
    return span_ticks, iv, len(notes)


# ================================================================ 検証
def verify(path, ratio, span_ticks, iv, length_scale, mode):
    """出力 MIDI を読み戻し、比率どおりかをチェックする。

    - 区間長の総和が span と一致すること（構造チェック）
    - 各ノート長が「開始位置の属する区間長 × length_scale」と
      許容誤差 1 tick 以内で一致すること。ただし convert で次の
      ノートオンに切り詰められたノートはその分だけ短くなりうるので、
      「期待長以下かつ（期待長と一致するか、次の同ピッチノートの
      開始で切れている）」を合格条件にする。
    """
    ppq, events = read_smf(path)
    notes = pair_notes(events)
    lines = []
    ok = True
    sum_ok = sum(iv) == span_ticks
    lines.append(f"  区間総和: {sum(iv)} ticks (span = {span_ticks}) "
                 f"-> {'OK' if sum_ok else 'NG'}")
    ok &= sum_ok
    bad = 0
    by_key = {}
    for n in notes:
        by_key.setdefault((n[2], n[3]), []).append(n[0])
    for starts in by_key.values():
        starts.sort()
    for start, end, ch, note, _vel in notes:
        exp = expected_duration(start, iv, span_ticks, length_scale)
        dur = end - start
        if abs(dur - exp) <= 1:
            continue
        # 切り詰めによる短縮かを確認する
        later = [s for s in by_key[(ch, note)] if s > start]
        if dur < exp and later and end == later[0]:
            continue
        bad += 1
        if bad <= 5:
            lines.append(f"  不一致: start={start} pitch={note} "
                         f"長さ={dur} 期待={exp}")
    lines.append(f"  ノート数: {len(notes)} / 不一致: {bad} "
                 f"-> {'OK' if bad == 0 else 'NG'}")
    ok &= bad == 0
    lines.append(f"  [{mode}] 検証結果: {'OK' if ok else 'NG'}"
                 f"（PPQ={ppq}, 比率={':'.join(map(str, ratio))}, "
                 f"区間={iv}）")
    return ok, lines


# ================================================================ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="整数比を MIDI ノートの長さに変換するツール"
                    "（位置は変えず長さだけを比率で決める）")
    sub = ap.add_subparsers(dest="mode", required=True)

    def add_ratio_args(p):
        p.add_argument("--ratio", required=True,
                       help='整数比（例: "3:2", "5:4:5:4", "1:2:1"）')
        p.add_argument("--span-beats", type=float, default=None,
                       help="周期 span の拍数（既定: 1拍に全要素。"
                            "--per-beat 時は要素数）")
        p.add_argument("--per-beat", action="store_true",
                       help="1 要素 = 1 拍にする（span 既定 = 要素数 拍）")
        p.add_argument("--length-scale", type=float, default=1.0,
                       help="ノート長 = 区間長 × この値（既定 1.0）")

    pc = sub.add_parser("convert", help="既存 MIDI のノート長を書き換える")
    pc.add_argument("input")
    pc.add_argument("output")
    add_ratio_args(pc)

    pg = sub.add_parser("generate", help="比率から MIDI を生成する")
    pg.add_argument("output")
    add_ratio_args(pg)
    pg.add_argument("--bars", type=int, default=4, help="小節数（既定 4）")
    pg.add_argument("--beats-per-bar", type=int, default=4,
                    help="1 小節の拍数（既定 4）")
    pg.add_argument("--pitch", type=int, action="append", default=None,
                    help="ピッチ（複数指定可、既定 60 = C4）")
    pg.add_argument("--bpm", type=float, default=120.0,
                    help="テンポ（既定 120）")
    pg.add_argument("--ppq", type=int, default=480,
                    help="ticks per beat（既定 480）")
    pg.add_argument("--velocity", type=int, default=100,
                    help="ベロシティ（既定 100）")

    args = ap.parse_args(argv)
    ratio = parse_ratio(args.ratio)

    if args.mode == "convert":
        ppq, span_ticks, iv, n = convert(
            args.input, args.output, ratio, args.span_beats,
            args.per_beat, args.length_scale)
        print(f"convert: {args.input} -> {args.output}")
        print(f"  PPQ={ppq} span={span_ticks} ticks 区間={iv} "
              f"ノート {n} 件の長さを書き換え")
        ok, lines = verify(args.output, ratio, span_ticks, iv,
                           args.length_scale, "convert")
    else:
        pitches = args.pitch if args.pitch else [60]
        span_ticks, iv, n = generate(
            args.output, ratio, args.span_beats, args.per_beat,
            args.length_scale, args.bars, args.beats_per_bar, pitches,
            args.bpm, args.ppq, args.velocity)
        print(f"generate: -> {args.output}")
        print(f"  PPQ={args.ppq} span={span_ticks} ticks 区間={iv} "
              f"ノート {n} 件を生成（{args.bars} 小節, BPM {args.bpm:g}）")
        ok, lines = verify(args.output, ratio, span_ticks, iv,
                           args.length_scale, "generate")
    print("検証:")
    for line in lines:
        print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

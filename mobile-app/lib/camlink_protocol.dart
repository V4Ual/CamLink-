import 'dart:convert';
import 'dart:typed_data';

class CamLinkProtocol {
  static const int defaultPort = 19520;
  static const int protocolVersion = 1;
  static const int headerSize = 24;
  static const int maxPayloadBytes = 8 * 1024 * 1024;
  static final List<int> magic = utf8.encode('CAML');

  static const int msgHello = 1;
  static const int msgWelcome = 2;
  static const int msgVideoFrame = 3;
  static const int msgAudioFrame = 4;
  static const int msgControlCmd = 5;
  static const int msgTelemetry = 6;

  static const int flagNone = 0x00;
  static const int flagKeyframe = 0x01;
  static const int flagConfigSpsPps = 0x02;
  static const int flagEndOfStream = 0x04;

  static Uint8List encodePacket({
    required int msgType,
    required int flags,
    required int seq,
    required int ptsUs,
    required Uint8List payload,
  }) {
    if (payload.length > maxPayloadBytes) {
      throw ArgumentError('Payload exceeds max $maxPayloadBytes bytes');
    }
    final out = Uint8List(headerSize + payload.length);
    final bd = ByteData.sublistView(out);
    out[0] = magic[0];
    out[1] = magic[1];
    out[2] = magic[2];
    out[3] = magic[3];
    out[4] = protocolVersion;
    out[5] = msgType & 0xFF;
    bd.setUint16(6, flags & 0xFFFF, Endian.big);
    bd.setUint32(8, seq & 0xFFFFFFFF, Endian.big);
    bd.setUint64(12, ptsUs, Endian.big);
    bd.setUint32(20, payload.length, Endian.big);
    out.setRange(headerSize, out.length, payload);
    return out;
  }

  static Uint8List encodeJsonPacket({
    required int msgType,
    required int seq,
    required int ptsUs,
    required Map<String, dynamic> jsonMap,
  }) {
    final payload = Uint8List.fromList(utf8.encode(jsonEncode(jsonMap)));
    return encodePacket(
      msgType: msgType,
      flags: flagNone,
      seq: seq,
      ptsUs: ptsUs,
      payload: payload,
    );
  }
}

class ParsedHeader {
  final int msgType;
  final int flags;
  final int seq;
  final int ptsUs;
  final int payloadLen;

  const ParsedHeader({
    required this.msgType,
    required this.flags,
    required this.seq,
    required this.ptsUs,
    required this.payloadLen,
  });

  static ParsedHeader? tryDecode(Uint8List buffer) {
    if (buffer.length < CamLinkProtocol.headerSize) return null;
    if (buffer[0] != 0x43 ||
        buffer[1] != 0x41 ||
        buffer[2] != 0x4D ||
        buffer[3] != 0x4C) {
      throw const FormatException('Invalid CAML magic');
    }
    final version = buffer[4];
    if (version != CamLinkProtocol.protocolVersion) {
      throw FormatException('Unsupported protocol version: $version');
    }
    final bd = ByteData.sublistView(buffer);
    return ParsedHeader(
      msgType: buffer[5],
      flags: bd.getUint16(6, Endian.big),
      seq: bd.getUint32(8, Endian.big),
      ptsUs: bd.getUint64(12, Endian.big),
      payloadLen: bd.getUint32(20, Endian.big),
    );
  }
}

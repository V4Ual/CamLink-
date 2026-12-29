import 'dart:typed_data';
import 'package:flutter_test/flutter_test.dart';
import 'package:camlink_mobile/camlink_protocol.dart';

void main() {
  test('encodes and decodes CAML header', () {
    final payload = Uint8List.fromList([0x00, 0x00, 0x00, 0x01, 0x67]);
    final pkt = CamLinkProtocol.encodePacket(
      msgType: CamLinkProtocol.msgVideoFrame,
      flags: CamLinkProtocol.flagKeyframe | CamLinkProtocol.flagConfigSpsPps,
      seq: 42,
      ptsUs: 1234567890,
      payload: payload,
    );

    expect(pkt.length, CamLinkProtocol.headerSize + payload.length);
    final hdr = ParsedHeader.tryDecode(pkt);
    expect(hdr, isNotNull);
    expect(hdr!.msgType, CamLinkProtocol.msgVideoFrame);
    expect(hdr.flags, 0x03);
    expect(hdr.seq, 42);
    expect(hdr.ptsUs, 1234567890);
    expect(hdr.payloadLen, payload.length);
  });
}

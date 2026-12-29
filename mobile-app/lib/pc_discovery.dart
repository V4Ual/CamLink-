import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'camlink_protocol.dart';

class DiscoveredPc {
  final String name;
  final String ip;
  final int port;
  final bool isUsb;
  final DateTime lastSeen;

  const DiscoveredPc({
    required this.name,
    required this.ip,
    required this.port,
    required this.isUsb,
    required this.lastSeen,
  });

  String get key => '$ip:$port';
}

class PcDiscoveryClient {
  static const int discoveryPort = 19521;
  static const String discoverMagic = 'CAMLINK_DISCOVER';

  RawDatagramSocket? _udpSocket;
  Timer? _probeTimer;
  bool paused = false;
  bool _scanning = false;

  final Map<String, DiscoveredPc> _found = {};
  final StreamController<List<DiscoveredPc>> _controller =
      StreamController<List<DiscoveredPc>>.broadcast();

  Stream<List<DiscoveredPc>> get stream => _controller.stream;
  List<DiscoveredPc> get currentPcs => _found.values.toList();

  Future<void> _ensureUdpSocket() async {
    if (_udpSocket != null) return;
    try {
      final sock = await RawDatagramSocket.bind(
        InternetAddress.anyIPv4,
        discoveryPort,
        reuseAddress: true,
      );
      sock.broadcastEnabled = true;
      _attachSocket(sock);
      return;
    } catch (_) {}

    try {
      final sock = await RawDatagramSocket.bind(InternetAddress.anyIPv4, 0);
      sock.broadcastEnabled = true;
      _attachSocket(sock);
    } catch (_) {}
  }

  void _attachSocket(RawDatagramSocket sock) {
    _udpSocket = sock;
    sock.listen(
      (event) {
        if (event == RawSocketEvent.read) {
          final dg = sock.receive();
          if (dg != null) _handleDatagram(dg);
        } else if (event == RawSocketEvent.closed) {
          if (identical(_udpSocket, sock)) {
            _udpSocket = null;
          }
        }
      },
      onError: (_) {
        if (identical(_udpSocket, sock)) {
          _udpSocket = null;
        }
      },
      onDone: () {
        if (identical(_udpSocket, sock)) {
          _udpSocket = null;
        }
      },
    );
  }

  Future<void> start() async {
    await stop();
    paused = false;
    await _ensureUdpSocket();
    unawaited(scanNow());
    _probeTimer = Timer.periodic(const Duration(seconds: 2), (_) {
      unawaited(scanNow());
    });
  }

  Future<void> restart() async {
    paused = false;
    _found.clear();
    _emitCurrent();
    await start();
  }

  Future<void> scanNow() async {
    if (paused || _scanning) return;
    _scanning = true;
    try {
      await _ensureUdpSocket();
      final sock = _udpSocket;
      if (sock != null) {
        final payload = utf8.encode(discoverMagic);
        final targets = <InternetAddress>{
          InternetAddress('255.255.255.255'),
          InternetAddress('10.0.2.2'),
        };
        try {
          final ifaces = await NetworkInterface.list(
            type: InternetAddressType.IPv4,
            includeLoopback: false,
          );
          for (final iface in ifaces) {
            for (final addr in iface.addresses) {
              final parts = addr.address.split('.');
              if (parts.length == 4) {
                targets.add(
                  InternetAddress('${parts[0]}.${parts[1]}.${parts[2]}.255'),
                );
              }
            }
          }
        } catch (_) {}

        for (final target in targets) {
          try {
            sock.send(payload, target, discoveryPort);
          } catch (_) {}
        }
      }

      if (paused) return;
      // Probe USB adb reverse tunnel (127.0.0.1:19520) and Android Emulator host (10.0.2.2:19520)
      await Future.wait([
        _probeDirect(ip: '127.0.0.1', name: 'USB Cable (PC)', isUsb: true),
        _probeDirect(ip: '10.0.2.2', name: 'Host PC (Emulator)', isUsb: false),
      ]);
      _pruneAndEmit();
    } finally {
      _scanning = false;
    }
  }

  Future<void> _probeDirect({
    required String ip,
    required String name,
    required bool isUsb,
  }) async {
    final key = '$ip:${CamLinkProtocol.defaultPort}';
    try {
      final testSock = await Socket.connect(
        ip,
        CamLinkProtocol.defaultPort,
        timeout: const Duration(milliseconds: 350),
      );
      await testSock.close();
      _found[key] = DiscoveredPc(
        name: name,
        ip: ip,
        port: CamLinkProtocol.defaultPort,
        isUsb: isUsb,
        lastSeen: DateTime.now(),
      );
    } catch (_) {
      _found.remove(key);
    }
  }

  void _handleDatagram(Datagram dg) {
    try {
      final text = utf8.decode(dg.data).trim();
      final obj = jsonDecode(text);
      if (obj is! Map<String, dynamic> || obj['type'] != 'CAMLINK_PC') return;

      final name = (obj['name'] as String?) ?? dg.address.address;
      final port = (obj['port'] as num?)?.toInt() ?? CamLinkProtocol.defaultPort;
      final ip = dg.address.address.isNotEmpty
          ? dg.address.address
          : ((obj['ip'] as String?) ?? '');
      if (ip.isEmpty) return;

      final pc = DiscoveredPc(
        name: name,
        ip: ip,
        port: port,
        isUsb: false,
        lastSeen: DateTime.now(),
      );
      _found[pc.key] = pc;
      _pruneAndEmit();
    } catch (_) {}
  }

  void _pruneAndEmit() {
    final cutoff = DateTime.now().subtract(const Duration(seconds: 7));
    _found.removeWhere((_, pc) => pc.lastSeen.isBefore(cutoff));
    _emitCurrent();
  }

  void _emitCurrent() {
    if (!_controller.isClosed) {
      final list = _found.values.toList()
        ..sort((a, b) {
          if (a.isUsb != b.isUsb) return a.isUsb ? -1 : 1;
          return a.name.compareTo(b.name);
        });
      _controller.add(list);
    }
  }

  Future<void> stop() async {
    _probeTimer?.cancel();
    _probeTimer = null;
    _udpSocket?.close();
    _udpSocket = null;
  }

  Future<void> dispose() async {
    await stop();
    await _controller.close();
  }
}

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'camlink_protocol.dart';
import 'pc_discovery.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  runApp(const CamLinkApp());
}

class CamLinkApp extends StatelessWidget {
  const CamLinkApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'CamLink Mobile',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(
          seedColor: const Color(0xFF38BDF8),
          brightness: Brightness.dark,
        ),
        useMaterial3: true,
      ),
      home: const StreamerPage(),
    );
  }
}

class StreamerPage extends StatefulWidget {
  const StreamerPage({super.key});

  @override
  State<StreamerPage> createState() => _StreamerPageState();
}

class _StreamerPageState extends State<StreamerPage>
    with SingleTickerProviderStateMixin, WidgetsBindingObserver {
  static const MethodChannel _camChannel = MethodChannel('com.camlink/camera');
  static const EventChannel _frameChannel = EventChannel('com.camlink/h264');
  static const EventChannel _audioChannel = EventChannel('com.camlink/audio');

  late final AnimationController _pulseController;
  final TextEditingController _manualHostController = TextEditingController();

  final PcDiscoveryClient _discovery = PcDiscoveryClient();
  StreamSubscription<List<DiscoveredPc>>? _discoverySub;
  List<DiscoveredPc> _nearbyPcs = [];
  DiscoveredPc? _connectedPc;
  bool _autoConnect = true;
  bool _manualDisconnect = false;
  DateTime _lastAttemptAt = DateTime.fromMillisecondsSinceEpoch(0);

  int? _textureId;
  bool _streaming = false;
  bool _connecting = false;
  bool _useBackCamera = true;
  bool _torchOn = false;
  bool _audioEnabled = true;
  bool _micMuted = false;
  double _audioGain = 1.0;
  String _audioSource = 'auto';
  bool _noiseSuppression = true;
  bool _echoCancellation = true;
  bool _autoGainControl = false;
  bool _nsSupported = true;
  bool _aecSupported = true;
  bool _agcSupported = true;
  bool _preferJpeg = false;
  bool _shutterFlash = false;
  int _orientationLockMode = 0; // 0 = Auto, 1 = Portrait Lock, 2 = Landscape Lock
  double _zoom = 1.0;
  int _width = 1280;
  int _height = 720;
  final int _fps = 30;
  int _bitrateKbps = 6000;

  String _statusText = 'Searching nearby PC...';
  String _deviceName = 'Android CamLink';
  double _measuredFps = 0;

  Socket? _socket;
  StreamSubscription<dynamic>? _frameSub;
  StreamSubscription<dynamic>? _audioSub;
  StreamSubscription<Uint8List>? _sockSub;
  Timer? _telemetryTimer;

  int _seq = 0;
  int _fpsWindowFrames = 0;
  DateTime _fpsWindowStart = DateTime.now();
  final BytesBuilder _rxBuffer = BytesBuilder(copy: false);
  final ValueNotifier<double> _micLevel = ValueNotifier<double>(0.0);

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _pulseController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1600),
    )..repeat(reverse: true);
    _fetchDeviceName();
    _fetchAudioCapabilities();
    _startDiscovery();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && !_streaming && !_connecting) {
      _discovery.paused = false;
      unawaited(_discovery.scanNow());
    }
  }

  Future<void> _fetchDeviceName() async {
    try {
      final name = await _camChannel.invokeMethod<String>('getDeviceName');
      if (mounted && name != null && name.isNotEmpty) {
        _deviceName = name;
      }
    } catch (_) {}
  }

  Future<void> _fetchAudioCapabilities() async {
    try {
      final caps = await _camChannel.invokeMethod<Map<dynamic, dynamic>>('getAudioCapabilities');
      if (mounted && caps != null) {
        setState(() {
          _nsSupported = caps['noiseSuppression'] as bool? ?? true;
          _aecSupported = caps['echoCancellation'] as bool? ?? true;
          _agcSupported = caps['autoGainControl'] as bool? ?? true;
        });
      }
    } catch (_) {}
  }

  void _startDiscovery() {
    _discoverySub = _discovery.stream.listen((pcs) {
      if (!mounted) return;
      setState(() {
        _nearbyPcs = pcs;
        if (!_streaming && !_connecting && pcs.isEmpty) {
          _statusText = 'Searching nearby PC...';
        }
      });

      if (_autoConnect &&
          !_manualDisconnect &&
          !_streaming &&
          !_connecting &&
          pcs.isNotEmpty &&
          DateTime.now().difference(_lastAttemptAt).inSeconds >= 3) {
        _connectToPc(pcs.first);
      }
    });
    unawaited(_discovery.start());
  }

  void _connectToPc(DiscoveredPc pc) {
    _manualDisconnect = false;
    unawaited(_startStreaming(host: pc.ip, port: pc.port, pc: pc));
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _pulseController.dispose();
    _discoverySub?.cancel();
    unawaited(_discovery.dispose());
    _stopStreaming(userInitiated: false);
    _manualHostController.dispose();
    _micLevel.dispose();
    super.dispose();
  }

  Future<void> _trySearchAndConnect() async {
    if (_streaming || _connecting) return;
    _manualDisconnect = false;
    _lastAttemptAt = DateTime.fromMillisecondsSinceEpoch(0);
    setState(() {
      _statusText = 'Searching for nearby PC...';
    });
    await _discovery.restart();
    final pcs = _discovery.currentPcs;
    if (!_streaming && !_connecting && pcs.isNotEmpty) {
      _connectToPc(pcs.first);
    }
  }

  Future<void> _startStreaming({
    required String host,
    int port = CamLinkProtocol.defaultPort,
    DiscoveredPc? pc,
  }) async {
    if (_streaming || _connecting || host.trim().isEmpty) return;

    _manualDisconnect = false;
    _lastAttemptAt = DateTime.now();
    _discovery.paused = true;

    setState(() {
      _connecting = true;
      _connectedPc = pc;
      _statusText = 'Connecting to ${pc?.name ?? host}...';
    });

    try {
      final sock = await Socket.connect(
        host.trim(),
        port,
        timeout: const Duration(seconds: 4),
      );
      sock.setOption(SocketOption.tcpNoDelay, true);
      _socket = sock;

      _rxBuffer.clear();
      _sockSub = sock.listen(
        _onSocketData,
        onError: (Object err) {
          if (mounted) {
            setState(() => _statusText = 'Connection lost — retrying...');
          }
          _stopStreaming(userInitiated: false);
        },
        onDone: () {
          if (mounted) {
            setState(() => _statusText = 'Disconnected — searching nearby PC...');
          }
          _stopStreaming(userInitiated: false);
        },
      );

      // Send Hello handshake
      _seq += 1;
      final hello = {
        'protocol_version': CamLinkProtocol.protocolVersion,
        'device_id': 'android-$_deviceName-${Platform.localHostname}',
        'device_name': _deviceName,
        'platform': 'android',
        'app_version': '0.1.0',
        'pairing_token': '',
        'capabilities': ['h264', 'torch', 'zoom', 'switch_camera', 'audio', 'audio_control'],
      };
      sock.add(
        CamLinkProtocol.encodeJsonPacket(
          msgType: CamLinkProtocol.msgHello,
          seq: _seq,
          ptsUs: 0,
          jsonMap: hello,
        ),
      );

      // Attach stream listeners before starting native capture
      _frameSub ??= _frameChannel.receiveBroadcastStream().listen(_onEncodedFrame);
      _audioSub ??= _audioChannel.receiveBroadcastStream().listen(_onAudioFrame);

      // Start native Camera2 + H.264/JPEG + AudioRecord streamer
      final int? tid = await _camChannel.invokeMethod<int>('startStream', {
        'width': _width,
        'height': _height,
        'fps': _fps,
        'bitrate': _bitrateKbps * 1000,
        'backCamera': _useBackCamera,
        'preferJpeg': _preferJpeg,
        'enableAudio': _audioEnabled,
        'micMuted': _micMuted,
        'audioGain': _audioGain,
        'audioSource': _audioSource,
        'noiseSuppression': _noiseSuppression,
        'echoCancellation': _echoCancellation,
        'autoGainControl': _autoGainControl,
      });
      if (tid != null && mounted) {
        setState(() => _textureId = tid);
      }

      _fpsWindowFrames = 0;
      _fpsWindowStart = DateTime.now();
      _telemetryTimer = Timer.periodic(const Duration(seconds: 2), (_) {
        _sendTelemetry();
      });

      if (mounted) {
        setState(() {
          _connecting = false;
          _streaming = true;
          _statusText = '${pc?.name ?? host} • ${_width}x$_height';
        });
      }
      _sendAudioState();
    } catch (e) {
      await _stopStreaming(userInitiated: false);
      if (mounted) {
        setState(() {
          _connecting = false;
          _statusText = 'Searching nearby PC...';
        });
      }
    }
  }

  void _onEncodedFrame(dynamic event) {
    final sock = _socket;
    if (sock == null || !_streaming || event is! Map) return;

    final Uint8List data = event['data'] as Uint8List;
    final bool isConfig = (event['isConfig'] as bool?) ?? false;
    final bool isKeyframe = (event['isKeyframe'] as bool?) ?? false;
    final int ptsUs = (event['ptsUs'] as int?) ?? 0;

    int flags = CamLinkProtocol.flagNone;
    if (isConfig) flags |= CamLinkProtocol.flagConfigSpsPps;
    if (isKeyframe) flags |= CamLinkProtocol.flagKeyframe;

    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodePacket(
          msgType: CamLinkProtocol.msgVideoFrame,
          flags: flags,
          seq: _seq,
          ptsUs: ptsUs,
          payload: data,
        ),
      );
      _fpsWindowFrames += 1;
      final elapsedMs = DateTime.now().difference(_fpsWindowStart).inMilliseconds;
      if (elapsedMs >= 1000 && mounted) {
        setState(() {
          _measuredFps = (_fpsWindowFrames * 1000.0) / elapsedMs;
        });
        _fpsWindowFrames = 0;
        _fpsWindowStart = DateTime.now();
      }
    } catch (_) {
      _stopStreaming(userInitiated: false);
    }
  }

  void _onAudioFrame(dynamic event) {
    if (event is! Map) return;
    final bool nativeMuted = (event['muted'] as bool?) ?? false;
    final double level = (event['level'] as num?)?.toDouble() ?? 0.0;
    if (!_audioEnabled || _micMuted || nativeMuted) {
      _micLevel.value = 0.0;
      return;
    }
    _micLevel.value = level.clamp(0.0, 1.0);

    final sock = _socket;
    final rawData = event['data'];
    if (sock == null || !_streaming || rawData is! Uint8List) return;

    final int ptsUs = (event['ptsUs'] as int?) ?? 0;
    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodePacket(
          msgType: CamLinkProtocol.msgAudioFrame,
          flags: CamLinkProtocol.flagNone,
          seq: _seq,
          ptsUs: ptsUs,
          payload: rawData,
        ),
      );
    } catch (_) {}
  }

  void _sendAudioState() {
    final sock = _socket;
    if (sock == null || !_streaming) return;
    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodeJsonPacket(
          msgType: CamLinkProtocol.msgTelemetry,
          seq: _seq,
          ptsUs: DateTime.now().microsecondsSinceEpoch,
          jsonMap: {
            'event': 'audio_state',
            'enabled': _audioEnabled,
            'muted': _micMuted,
            'gain': _audioGain,
            'source': _audioSource,
            'noise_suppression': _noiseSuppression,
            'echo_cancellation': _echoCancellation,
            'auto_gain': _autoGainControl,
          },
        ),
      );
    } catch (_) {}
  }

  void _triggerTakePhoto() {
    final sock = _socket;
    if (sock == null || !_streaming) return;
    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodeJsonPacket(
          msgType: CamLinkProtocol.msgTelemetry,
          seq: _seq,
          ptsUs: DateTime.now().microsecondsSinceEpoch,
          jsonMap: {'event': 'take_photo'},
        ),
      );
      setState(() => _shutterFlash = true);
      Timer(const Duration(milliseconds: 180), () {
        if (mounted) setState(() => _shutterFlash = false);
      });
    } catch (_) {}
  }

  void _sendPcEvent(String eventName) {
    final sock = _socket;
    if (sock == null || !_streaming) return;
    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodeJsonPacket(
          msgType: CamLinkProtocol.msgTelemetry,
          seq: _seq,
          ptsUs: DateTime.now().microsecondsSinceEpoch,
          jsonMap: {'event': eventName},
        ),
      );
    } catch (_) {}
  }

  Future<void> _cycleOrientationLock() async {
    final next = (_orientationLockMode + 1) % 3;
    setState(() => _orientationLockMode = next);
    if (next == 1) {
      await SystemChrome.setPreferredOrientations([
        DeviceOrientation.portraitUp,
        DeviceOrientation.portraitDown,
      ]);
    } else if (next == 2) {
      await SystemChrome.setPreferredOrientations([
        DeviceOrientation.landscapeLeft,
        DeviceOrientation.landscapeRight,
      ]);
    } else {
      await SystemChrome.setPreferredOrientations([]);
    }
  }

  void _sendTelemetry() {
    final sock = _socket;
    if (sock == null || !_streaming) return;
    _seq += 1;
    try {
      sock.add(
        CamLinkProtocol.encodeJsonPacket(
          msgType: CamLinkProtocol.msgTelemetry,
          seq: _seq,
          ptsUs: DateTime.now().microsecondsSinceEpoch,
          jsonMap: {
            'battery_pct': 100,
            'temp_c': 35.0,
            'actual_fps': _measuredFps,
            'bitrate_kbps': _bitrateKbps,
            'rtt_ms': 5,
            'audio_enabled': _audioEnabled,
            'mic_muted': _micMuted,
          },
        ),
      );
    } catch (_) {}
  }

  void _onSocketData(Uint8List chunk) {
    _rxBuffer.add(chunk);
    while (true) {
      final bytes = _rxBuffer.toBytes();
      if (bytes.length < CamLinkProtocol.headerSize) break;
      final hdr = ParsedHeader.tryDecode(bytes);
      if (hdr == null) break;
      final totalLen = CamLinkProtocol.headerSize + hdr.payloadLen;
      if (bytes.length < totalLen) break;

      final payload = Uint8List.sublistView(bytes, CamLinkProtocol.headerSize, totalLen);
      final remaining = Uint8List.sublistView(bytes, totalLen);
      _rxBuffer.clear();
      if (remaining.isNotEmpty) {
        _rxBuffer.add(remaining);
      }

      _handleServerMessage(hdr.msgType, payload);
    }
  }

  void _handleServerMessage(int msgType, Uint8List payload) {
    try {
      final decoded = jsonDecode(utf8.decode(payload));
      if (msgType == CamLinkProtocol.msgWelcome && decoded is Map<String, dynamic>) {
        final accepted = decoded['accepted'] == true;
        if (!accepted) {
          if (mounted) {
            setState(() => _statusText = 'Rejected: ${decoded['reason'] ?? 'busy'}');
          }
          _stopStreaming(userInitiated: true);
        } else {
          final wantJpeg = decoded['preferred_codec'] == 'jpeg';
          if (wantJpeg && !_preferJpeg && _streaming) {
            _preferJpeg = true;
            unawaited(_camChannel.invokeMethod('startStream', {
              'width': _width,
              'height': _height,
              'fps': _fps,
              'bitrate': _bitrateKbps * 1000,
              'backCamera': _useBackCamera,
              'preferJpeg': true,
              'enableAudio': _audioEnabled,
              'micMuted': _micMuted,
              'audioGain': _audioGain,
              'audioSource': _audioSource,
              'noiseSuppression': _noiseSuppression,
              'echoCancellation': _echoCancellation,
              'autoGainControl': _autoGainControl,
            }));
          }
        }
      } else if (msgType == CamLinkProtocol.msgControlCmd) {
        _applyRemoteControl(decoded);
      }
    } catch (_) {}
  }

  Future<void> _applyRemoteControl(dynamic cmd) async {
    if (cmd == 'switch_camera') {
      await _toggleCamera();
    } else if (cmd == 'request_idr') {
      await _camChannel.invokeMethod('requestIdr');
    } else if (cmd is Map<String, dynamic>) {
      if (cmd.containsKey('set_torch')) {
        await _setTorch(cmd['set_torch'] == true);
      } else if (cmd.containsKey('set_mic_muted')) {
        await _setMicMuted(cmd['set_mic_muted'] == true, notifyPc: true);
      } else if (cmd.containsKey('set_audio_config')) {
        final cfg = cmd['set_audio_config'] as Map<String, dynamic>;
        await _applyAudioConfig(
          enabled: cfg['enabled'] as bool?,
          muted: cfg['muted'] as bool?,
          gain: (cfg['gain'] as num?)?.toDouble(),
          source: cfg['source'] as String?,
          noiseSuppression: cfg['noise_suppression'] as bool?,
          echoCancellation: cfg['echo_cancellation'] as bool?,
          autoGainControl: cfg['auto_gain'] as bool?,
          notifyPc: true,
        );
      } else if (cmd.containsKey('set_zoom')) {
        final z = (cmd['set_zoom'] as num).toDouble().clamp(1.0, 5.0);
        await _setZoom(z);
      } else if (cmd.containsKey('set_video_config')) {
        final cfg = cmd['set_video_config'] as Map<String, dynamic>;
        setState(() {
          _width = (cfg['width'] as num?)?.toInt() ?? _width;
          _height = (cfg['height'] as num?)?.toInt() ?? _height;
          _bitrateKbps = (cfg['bitrate_kbps'] as num?)?.toInt() ?? _bitrateKbps;
        });
      }
    }
  }

  Future<void> _stopStreaming({bool userInitiated = true}) async {
    _discovery.paused = false;
    if (userInitiated) {
      _manualDisconnect = true;
    }
    _telemetryTimer?.cancel();
    _telemetryTimer = null;
    await _frameSub?.cancel();
    _frameSub = null;
    await _audioSub?.cancel();
    _audioSub = null;
    await _sockSub?.cancel();
    _sockSub = null;
    try {
      await _socket?.close();
    } catch (_) {}
    _socket = null;
    try {
      await _camChannel.invokeMethod('stopStream');
    } catch (_) {}

    if (mounted) {
      setState(() {
        _streaming = false;
        _connecting = false;
        _torchOn = false;
        _connectedPc = null;
        if (userInitiated) {
          _statusText = 'Paused — tap Connect or pick a nearby PC';
        }
      });
    }
    _micLevel.value = 0.0;
    if (_orientationLockMode != 0) {
      _orientationLockMode = 0;
      unawaited(SystemChrome.setPreferredOrientations([]));
    }
  }

  Future<void> _toggleCamera() async {
    setState(() => _useBackCamera = !_useBackCamera);
    await _camChannel.invokeMethod('switchCamera', {'backCamera': _useBackCamera});
  }

  Future<void> _setTorch(bool enabled) async {
    setState(() => _torchOn = enabled);
    await _camChannel.invokeMethod('setTorch', {'enabled': enabled});
  }

  Future<void> _setMicMuted(bool muted, {bool notifyPc = true}) async {
    setState(() => _micMuted = muted);
    if (muted) {
      _micLevel.value = 0.0;
    }
    await _camChannel.invokeMethod('setMicMuted', {'muted': muted});
    if (notifyPc) {
      _sendAudioState();
    }
  }

  Future<void> _setAudioEnabled(bool enabled, {bool notifyPc = true}) async {
    if (enabled && _streaming) {
      final granted = await _camChannel.invokeMethod<bool>('setAudioEnabled', {'enabled': true});
      if (granted == false) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(content: Text('Microphone permission is required for phone audio')),
          );
        }
        return;
      }
    } else if (!enabled) {
      _micLevel.value = 0.0;
      if (_streaming) {
        await _camChannel.invokeMethod('setAudioEnabled', {'enabled': false});
      }
    }
    if (mounted) {
      setState(() => _audioEnabled = enabled);
    }
    if (notifyPc) {
      _sendAudioState();
    }
  }

  Future<void> _applyAudioConfig({
    bool? enabled,
    bool? muted,
    double? gain,
    String? source,
    bool? noiseSuppression,
    bool? echoCancellation,
    bool? autoGainControl,
    bool notifyPc = true,
  }) async {
    if (enabled != null && enabled != _audioEnabled) {
      await _setAudioEnabled(enabled, notifyPc: false);
    }
    if (mounted) {
      setState(() {
        if (muted != null) _micMuted = muted;
        if (gain != null) _audioGain = gain.clamp(0.0, 2.5);
        if (source != null) _audioSource = source;
        if (noiseSuppression != null) _noiseSuppression = noiseSuppression;
        if (echoCancellation != null) _echoCancellation = echoCancellation;
        if (autoGainControl != null) _autoGainControl = autoGainControl;
      });
    }
    if (_micMuted || !_audioEnabled) {
      _micLevel.value = 0.0;
    }
    await _camChannel.invokeMethod('setAudioConfig', {
      'enabled': _audioEnabled,
      'muted': _micMuted,
      'gain': _audioGain,
      'source': _audioSource,
      'noiseSuppression': _noiseSuppression,
      'echoCancellation': _echoCancellation,
      'autoGainControl': _autoGainControl,
    });
    if (notifyPc) {
      _sendAudioState();
    }
  }

  String _audioSummaryText() {
    if (!_audioEnabled) return 'Audio Disabled';
    if (_micMuted) return 'Mic Muted • 48 kHz PCM';
    final gainPct = (_audioGain * 100).round();
    return 'Active • 48 kHz PCM • Gain $gainPct%';
  }

  void _openAudioSheet() {
    showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setSheetState) {
            final statusColor = !_audioEnabled
                ? Colors.white54
                : (_micMuted ? Colors.redAccent : Colors.greenAccent);
            final statusLabel = !_audioEnabled
                ? 'Disabled'
                : (_micMuted ? 'Muted' : (_streaming ? 'Live 48 kHz' : 'Ready'));

            return SafeArea(
              child: SingleChildScrollView(
                padding: const EdgeInsets.fromLTRB(20, 4, 20, 24),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      children: [
                        const Icon(Icons.mic_rounded, color: Color(0xFF38BDF8)),
                        const SizedBox(width: 10),
                        const Text(
                          'Audio & Microphone',
                          style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                        ),
                        const Spacer(),
                        Container(
                          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                          decoration: BoxDecoration(
                            color: statusColor.withValues(alpha: 0.14),
                            borderRadius: BorderRadius.circular(12),
                            border: Border.all(color: statusColor.withValues(alpha: 0.5)),
                          ),
                          child: Text(
                            statusLabel,
                            style: TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.w600,
                              color: statusColor,
                            ),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 14),
                    ValueListenableBuilder<double>(
                      valueListenable: _micLevel,
                      builder: (_, lvl, __) {
                        final effective = (_audioEnabled && !_micMuted) ? lvl.clamp(0.0, 1.0) : 0.0;
                        final barColor = effective > 0.85
                            ? Colors.redAccent
                            : (effective > 0.55 ? Colors.amberAccent : Colors.greenAccent);
                        return Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Row(
                              mainAxisAlignment: MainAxisAlignment.spaceBetween,
                              children: [
                                const Text('Mic Input Level', style: TextStyle(fontSize: 12, color: Colors.white70)),
                                Text(
                                  !_audioEnabled
                                      ? 'Off'
                                      : (_micMuted ? 'Muted' : '${(effective * 100).round()}%'),
                                  style: const TextStyle(fontSize: 12, color: Colors.white70),
                                ),
                              ],
                            ),
                            const SizedBox(height: 6),
                            ClipRRect(
                              borderRadius: BorderRadius.circular(6),
                              child: LinearProgressIndicator(
                                value: effective,
                                minHeight: 8,
                                backgroundColor: Colors.white12,
                                valueColor: AlwaysStoppedAnimation<Color>(barColor),
                              ),
                            ),
                          ],
                        );
                      },
                    ),
                    const SizedBox(height: 10),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('Stream Phone Microphone'),
                      subtitle: const Text('Send 48 kHz mono audio to CamLink PC'),
                      value: _audioEnabled,
                      onChanged: (v) async {
                        await _setAudioEnabled(v);
                        setSheetState(() {});
                      },
                    ),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('Mute Microphone'),
                      subtitle: const Text('Pause audio transmission while keeping camera live'),
                      value: _micMuted,
                      onChanged: _audioEnabled
                          ? (v) async {
                              await _setMicMuted(v);
                              setSheetState(() {});
                            }
                          : null,
                    ),
                    const SizedBox(height: 4),
                    Row(
                      children: [
                        Text('Mic Gain (${(_audioGain * 100).round()}%)', style: const TextStyle(fontSize: 14)),
                        Expanded(
                          child: Slider(
                            value: _audioGain,
                            min: 0.0,
                            max: 2.5,
                            divisions: 25,
                            onChanged: _audioEnabled
                                ? (g) {
                                    setSheetState(() {});
                                    unawaited(_applyAudioConfig(gain: g));
                                  }
                                : null,
                          ),
                        ),
                      ],
                    ),
                    Row(
                      children: [
                        const Text('Audio Source', style: TextStyle(fontSize: 14)),
                        const Spacer(),
                        DropdownButton<String>(
                          value: _audioSource,
                          items: const [
                            DropdownMenuItem(value: 'auto', child: Text('Default Mic')),
                            DropdownMenuItem(value: 'voice_communication', child: Text('Clear Voice (Call)')),
                            DropdownMenuItem(value: 'camcorder', child: Text('Camcorder Mic')),
                            DropdownMenuItem(value: 'unprocessed', child: Text('Raw / Unprocessed')),
                          ],
                          onChanged: _audioEnabled
                              ? (val) {
                                  if (val == null) return;
                                  setSheetState(() {});
                                  unawaited(_applyAudioConfig(source: val));
                                }
                              : null,
                        ),
                      ],
                    ),
                    const Divider(height: 20),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('Noise Suppression'),
                      subtitle: Text(
                        _nsSupported ? 'Reduce background fan/room noise' : 'Not supported on this device',
                        style: const TextStyle(fontSize: 12),
                      ),
                      value: _noiseSuppression,
                      onChanged: (_audioEnabled && _nsSupported)
                          ? (v) {
                              setSheetState(() {});
                              unawaited(_applyAudioConfig(noiseSuppression: v));
                            }
                          : null,
                    ),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('Echo Cancellation'),
                      subtitle: Text(
                        _aecSupported ? 'Reduce speaker echo feedback' : 'Not supported on this device',
                        style: const TextStyle(fontSize: 12),
                      ),
                      value: _echoCancellation,
                      onChanged: (_audioEnabled && _aecSupported)
                          ? (v) {
                              setSheetState(() {});
                              unawaited(_applyAudioConfig(echoCancellation: v));
                            }
                          : null,
                    ),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('Auto Gain Control (AGC)'),
                      subtitle: Text(
                        _agcSupported ? 'Automatically balance speech volume' : 'Not supported on this device',
                        style: const TextStyle(fontSize: 12),
                      ),
                      value: _autoGainControl,
                      onChanged: (_audioEnabled && _agcSupported)
                          ? (v) {
                              setSheetState(() {});
                              unawaited(_applyAudioConfig(autoGainControl: v));
                            }
                          : null,
                    ),
                  ],
                ),
              ),
            );
          },
        );
      },
    );
  }

  Future<void> _setZoom(double zoom) async {
    setState(() => _zoom = zoom);
    await _camChannel.invokeMethod('setZoom', {'zoom': zoom});
  }

  void _openSettingsSheet() {
    showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setSheetState) {
            return Padding(
              padding: const EdgeInsets.fromLTRB(20, 4, 20, 24),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(
                    children: [
                      const Text('Auto-Connect Nearby PC', style: TextStyle(fontSize: 15)),
                      const Spacer(),
                      Switch(
                        value: _autoConnect,
                        onChanged: (v) {
                          setSheetState(() {});
                          setState(() {
                            _autoConnect = v;
                            _manualDisconnect = false;
                          });
                          if (v && !_streaming && _nearbyPcs.isNotEmpty) {
                            _connectToPc(_nearbyPcs.first);
                          }
                        },
                      ),
                    ],
                  ),
                  Row(
                    children: [
                      const Text('Resolution', style: TextStyle(fontSize: 15)),
                      const Spacer(),
                      DropdownButton<String>(
                        value: '${_width}x$_height',
                        items: const [
                          DropdownMenuItem(value: '640x480', child: Text('480p')),
                          DropdownMenuItem(value: '1280x720', child: Text('720p')),
                          DropdownMenuItem(value: '1920x1080', child: Text('1080p')),
                        ],
                        onChanged: _streaming
                            ? null
                            : (val) {
                                if (val == null) return;
                                final parts = val.split('x');
                                setSheetState(() {});
                                setState(() {
                                  _width = int.parse(parts[0]);
                                  _height = int.parse(parts[1]);
                                });
                              },
                      ),
                    ],
                  ),
                  Row(
                    children: [
                      Text('Zoom (${_zoom.toStringAsFixed(1)}x)'),
                      Expanded(
                        child: Slider(
                          value: _zoom,
                          min: 1.0,
                          max: 4.0,
                          divisions: 12,
                          onChanged: (z) {
                            setSheetState(() {});
                            _setZoom(z);
                          },
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 6),
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    leading: Icon(
                      !_audioEnabled || _micMuted ? Icons.mic_off : Icons.mic,
                      color: !_audioEnabled || _micMuted ? Colors.redAccent : Colors.greenAccent,
                    ),
                    title: const Text('Audio & Microphone'),
                    subtitle: Text(_audioSummaryText()),
                    trailing: const Icon(Icons.chevron_right),
                    onTap: () {
                      Navigator.pop(ctx);
                      _openAudioSheet();
                    },
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: TextField(
                          controller: _manualHostController,
                          decoration: const InputDecoration(
                            labelText: 'Manual PC IP (optional)',
                            border: OutlineInputBorder(),
                            isDense: true,
                          ),
                        ),
                      ),
                      const SizedBox(width: 8),
                      FilledButton(
                        onPressed: () {
                          final ip = _manualHostController.text.trim();
                          if (ip.isNotEmpty) {
                            Navigator.pop(ctx);
                            _startStreaming(host: ip);
                          }
                        },
                        child: const Text('Connect'),
                      ),
                    ],
                  ),
                ],
              ),
            );
          },
        );
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    if (!_streaming) {
      return _buildSearchingScreen();
    }
    return _buildLiveCameraScreen();
  }

  Widget _buildSearchingScreen() {
    return Scaffold(
      backgroundColor: const Color(0xFF0B1120),
      appBar: AppBar(
        backgroundColor: Colors.transparent,
        elevation: 0,
        title: const Text('CamLink Mobile', style: TextStyle(fontWeight: FontWeight.w600)),
        actions: [
          IconButton(
            tooltip: 'Audio & Microphone',
            icon: Icon(
              !_audioEnabled || _micMuted ? Icons.mic_off : Icons.mic,
              color: !_audioEnabled || _micMuted ? Colors.redAccent : Colors.greenAccent,
            ),
            onPressed: _openAudioSheet,
          ),
          IconButton(
            tooltip: 'Settings',
            icon: const Icon(Icons.tune),
            onPressed: _openSettingsSheet,
          ),
        ],
      ),
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(20, 8, 20, 20),
          child: Column(
            children: [
              const SizedBox(height: 12),
              AnimatedBuilder(
                animation: _pulseController,
                builder: (context, _) {
                  final p = _pulseController.value;
                  final accent = _connecting
                      ? Colors.amberAccent
                      : (_nearbyPcs.isNotEmpty ? Colors.greenAccent : const Color(0xFF38BDF8));
                  return SizedBox(
                    width: 184,
                    height: 184,
                    child: Stack(
                      alignment: Alignment.center,
                      children: [
                        Container(
                          width: 150 + p * 30,
                          height: 150 + p * 30,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: accent.withValues(alpha: 0.12),
                          ),
                        ),
                        Container(
                          width: 112 + p * 16,
                          height: 112 + p * 16,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: accent.withValues(alpha: 0.24),
                          ),
                        ),
                        Container(
                          width: 72,
                          height: 72,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: const Color(0xFF0F172A),
                            border: Border.all(color: accent, width: 2.5),
                          ),
                          child: Icon(
                            _connecting
                                ? Icons.sync
                                : (_nearbyPcs.isNotEmpty ? Icons.laptop_windows : Icons.wifi_tethering),
                            size: 32,
                            color: accent,
                          ),
                        ),
                      ],
                    ),
                  );
                },
              ),
              const SizedBox(height: 16),
              Text(
                _connecting
                    ? _statusText
                    : (_nearbyPcs.isEmpty
                        ? 'Searching for nearby PC...'
                        : '${_nearbyPcs.length} PC found nearby'),
                textAlign: TextAlign.center,
                style: const TextStyle(
                  fontSize: 20,
                  fontWeight: FontWeight.w600,
                  color: Colors.white,
                ),
              ),
              const SizedBox(height: 6),
              Text(
                _nearbyPcs.isEmpty
                    ? 'Open CamLink on your PC (same Wi-Fi or USB), then tap Try Again'
                    : 'Tap a PC below to connect and open your camera',
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 13, color: Colors.white60),
              ),
              const SizedBox(height: 16),
              Expanded(
                child: _nearbyPcs.isEmpty
                    ? Center(
                        child: Container(
                          padding: const EdgeInsets.all(16),
                          decoration: BoxDecoration(
                            color: const Color(0xFF111827),
                            borderRadius: BorderRadius.circular(14),
                            border: Border.all(color: Colors.white12),
                          ),
                          child: const Column(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Icon(Icons.info_outline, color: Colors.white54, size: 22),
                              SizedBox(height: 8),
                              Text(
                                '1. Start CamLink on PC (start_camlink_pc.bat)\n'
                                '2. Keep phone & PC on same Wi-Fi or plug USB\n'
                                '3. Tap Try Again below if PC started after app',
                                textAlign: TextAlign.center,
                                style: TextStyle(fontSize: 12, color: Colors.white60, height: 1.5),
                              ),
                            ],
                          ),
                        ),
                      )
                    : ListView.separated(
                        itemCount: _nearbyPcs.length,
                        separatorBuilder: (_, __) => const SizedBox(height: 10),
                        itemBuilder: (context, idx) {
                          final pc = _nearbyPcs[idx];
                          return Card(
                            margin: EdgeInsets.zero,
                            color: const Color(0xFF1E293B),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(14),
                              side: BorderSide(
                                color: const Color(0xFF38BDF8).withValues(alpha: 0.55),
                              ),
                            ),
                            child: ListTile(
                              leading: CircleAvatar(
                                backgroundColor: const Color(0xFF0F172A),
                                child: Icon(
                                  pc.isUsb ? Icons.usb : Icons.laptop_windows,
                                  color: const Color(0xFF38BDF8),
                                ),
                              ),
                              title: Text(
                                pc.name,
                                style: const TextStyle(fontWeight: FontWeight.w600),
                              ),
                              subtitle: Text('${pc.ip}:${pc.port}'),
                              trailing: FilledButton(
                                onPressed: _connecting ? null : () => _connectToPc(pc),
                                child: Text(_connecting ? '...' : 'Connect'),
                              ),
                              onTap: _connecting ? null : () => _connectToPc(pc),
                            ),
                          );
                        },
                      ),
              ),
              const SizedBox(height: 12),
              Row(
                children: [
                  Expanded(
                    child: Container(
                      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 4),
                      decoration: BoxDecoration(
                        color: const Color(0xFF1E293B),
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: Row(
                        children: [
                          const Text('Auto-Connect', style: TextStyle(fontSize: 13)),
                          const Spacer(),
                          Switch(
                            value: _autoConnect,
                            onChanged: (v) {
                              setState(() {
                                _autoConnect = v;
                                _manualDisconnect = false;
                              });
                              if (v && !_streaming && !_connecting && _nearbyPcs.isNotEmpty) {
                                _connectToPc(_nearbyPcs.first);
                              }
                            },
                          ),
                        ],
                      ),
                    ),
                  ),
                  const SizedBox(width: 10),
                  SizedBox(
                    height: 48,
                    child: FilledButton.icon(
                      onPressed: _connecting ? null : () => unawaited(_trySearchAndConnect()),
                      icon: const Icon(Icons.refresh),
                      label: const Text('Try Again'),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildLiveCameraScreen() {
    final isPortrait = MediaQuery.orientationOf(context) == Orientation.portrait;
    final double previewW =
        (isPortrait ? (_width < _height ? _width : _height) : (_width > _height ? _width : _height))
            .toDouble();
    final double previewH =
        (isPortrait ? (_width > _height ? _width : _height) : (_width < _height ? _width : _height))
            .toDouble();

    return Scaffold(
      backgroundColor: Colors.black,
      body: Stack(
        fit: StackFit.expand,
        children: [
          if (_textureId != null)
            ClipRect(
              child: FittedBox(
                fit: BoxFit.cover,
                child: SizedBox(
                  width: previewW,
                  height: previewH,
                  child: Texture(textureId: _textureId!),
                ),
              ),
            )
          else
            const Center(child: CircularProgressIndicator()),
          if (_shutterFlash)
            Container(color: Colors.white.withValues(alpha: 0.65)),
          Positioned(
            top: 0,
            left: 0,
            right: 0,
            child: SafeArea(
              bottom: false,
              child: Padding(
                padding: const EdgeInsets.fromLTRB(12, 8, 12, 0),
                child: Row(
                  children: [
                    Expanded(
                      child: Align(
                        alignment: Alignment.centerLeft,
                        heightFactor: 1.0,
                        child: Container(
                          padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 7),
                          decoration: BoxDecoration(
                            color: Colors.black.withValues(alpha: 0.58),
                            borderRadius: BorderRadius.circular(24),
                            border: Border.all(
                              color: Colors.greenAccent.withValues(alpha: 0.7),
                            ),
                          ),
                          child: Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Container(
                                width: 8,
                                height: 8,
                                decoration: const BoxDecoration(
                                  shape: BoxShape.circle,
                                  color: Colors.greenAccent,
                                ),
                              ),
                              const SizedBox(width: 7),
                              Flexible(
                                child: Text(
                                  _connectedPc?.name ?? 'PC',
                                  overflow: TextOverflow.ellipsis,
                                  maxLines: 1,
                                  style: const TextStyle(
                                    fontSize: 12,
                                    fontWeight: FontWeight.w600,
                                    color: Colors.white,
                                  ),
                                ),
                              ),
                              Text(
                                ' • ${_measuredFps.toStringAsFixed(0)} fps',
                                style: const TextStyle(
                                  fontSize: 12,
                                  fontWeight: FontWeight.w500,
                                  color: Colors.white70,
                                ),
                              ),
                              const SizedBox(width: 6),
                              GestureDetector(
                                onTap: _openAudioSheet,
                                child: Icon(
                                  !_audioEnabled || _micMuted ? Icons.mic_off : Icons.mic,
                                  size: 15,
                                  color: !_audioEnabled
                                      ? Colors.white54
                                      : (_micMuted ? Colors.redAccent : Colors.greenAccent),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 6),
                    CircleAvatar(
                      radius: 18,
                      backgroundColor: Colors.black.withValues(alpha: 0.58),
                      child: IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        tooltip: _orientationLockMode == 0
                            ? 'Orientation: Auto (tap to lock)'
                            : (_orientationLockMode == 1 ? 'Locked Portrait' : 'Locked Landscape'),
                        icon: Icon(
                          _orientationLockMode == 0
                              ? Icons.screen_rotation
                              : (_orientationLockMode == 1
                                  ? Icons.screen_lock_portrait
                                  : Icons.screen_lock_landscape),
                          color: _orientationLockMode == 0 ? Colors.white : Colors.amberAccent,
                          size: 18,
                        ),
                        onPressed: _cycleOrientationLock,
                      ),
                    ),
                    const SizedBox(width: 5),
                    CircleAvatar(
                      radius: 18,
                      backgroundColor: Colors.black.withValues(alpha: 0.58),
                      child: IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        tooltip: 'Rotate PC View 90°',
                        icon: const Icon(Icons.rotate_right, color: Colors.white, size: 19),
                        onPressed: () => _sendPcEvent('rotate_90'),
                      ),
                    ),
                    const SizedBox(width: 5),
                    CircleAvatar(
                      radius: 18,
                      backgroundColor: Colors.black.withValues(alpha: 0.58),
                      child: IconButton(
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(),
                        tooltip: 'Flip PC View Vertically',
                        icon: const Icon(Icons.flip, color: Colors.white, size: 18),
                        onPressed: () => _sendPcEvent('flip_v'),
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
          Positioned(
            bottom: 0,
            left: 0,
            right: 0,
            child: SafeArea(
              top: false,
              child: Padding(
                padding: const EdgeInsets.fromLTRB(12, 0, 12, 16),
                child: Container(
                  padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                  decoration: BoxDecoration(
                    color: Colors.black.withValues(alpha: 0.58),
                    borderRadius: BorderRadius.circular(36),
                  ),
                  child: Row(
                    mainAxisAlignment: MainAxisAlignment.spaceEvenly,
                    children: [
                      IconButton(
                        tooltip: 'Switch Camera',
                        padding: const EdgeInsets.all(6),
                        constraints: const BoxConstraints(minWidth: 36, minHeight: 36),
                        icon: const Icon(Icons.cameraswitch, color: Colors.white, size: 22),
                        onPressed: _toggleCamera,
                      ),
                      IconButton(
                        tooltip: 'Torch',
                        padding: const EdgeInsets.all(6),
                        constraints: const BoxConstraints(minWidth: 36, minHeight: 36),
                        icon: Icon(
                          _torchOn ? Icons.flash_on : Icons.flash_off,
                          color: _torchOn ? Colors.amber : Colors.white,
                          size: 22,
                        ),
                        onPressed: () => _setTorch(!_torchOn),
                      ),
                      IconButton(
                        tooltip: 'Take Photo (saves to PC)',
                        padding: const EdgeInsets.all(6),
                        constraints: const BoxConstraints(minWidth: 36, minHeight: 36),
                        icon: const Icon(Icons.camera_alt, color: Colors.white, size: 23),
                        onPressed: _triggerTakePhoto,
                      ),
                      GestureDetector(
                        onTap: () => _stopStreaming(userInitiated: true),
                        child: Container(
                          width: 46,
                          height: 46,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: Colors.redAccent,
                            border: Border.all(color: Colors.white, width: 2.5),
                          ),
                          child: const Icon(Icons.stop, color: Colors.white, size: 22),
                        ),
                      ),
                      GestureDetector(
                        onLongPress: _openAudioSheet,
                        child: ValueListenableBuilder<double>(
                          valueListenable: _micLevel,
                          builder: (_, lvl, __) {
                            final active = _audioEnabled && !_micMuted;
                            final borderColor = !active
                                ? Colors.transparent
                                : Colors.greenAccent.withValues(alpha: (0.3 + lvl * 0.7).clamp(0.3, 1.0));
                            return Container(
                              width: 38,
                              height: 38,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                border: Border.all(color: borderColor, width: 2),
                              ),
                              child: IconButton(
                                tooltip: !_audioEnabled
                                    ? 'Audio Disabled (tap to open Audio)'
                                    : (_micMuted ? 'Unmute Mic (hold for Audio Settings)' : 'Mute Mic (hold for Audio Settings)'),
                                padding: EdgeInsets.zero,
                                constraints: const BoxConstraints(),
                                icon: Icon(
                                  !active ? Icons.mic_off : Icons.mic,
                                  color: !_audioEnabled
                                      ? Colors.white54
                                      : (_micMuted ? Colors.redAccent : Colors.greenAccent),
                                  size: 21,
                                ),
                                onPressed: () {
                                  if (!_audioEnabled) {
                                    _openAudioSheet();
                                  } else {
                                    _setMicMuted(!_micMuted);
                                  }
                                },
                              ),
                            );
                          },
                        ),
                      ),
                      IconButton(
                        tooltip: 'Audio Settings',
                        padding: const EdgeInsets.all(6),
                        constraints: const BoxConstraints(minWidth: 36, minHeight: 36),
                        icon: const Icon(Icons.graphic_eq, color: Colors.white, size: 21),
                        onPressed: _openAudioSheet,
                      ),
                      IconButton(
                        tooltip: 'Settings',
                        padding: const EdgeInsets.all(6),
                        constraints: const BoxConstraints(minWidth: 36, minHeight: 36),
                        icon: const Icon(Icons.tune, color: Colors.white, size: 22),
                        onPressed: _openSettingsSheet,
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

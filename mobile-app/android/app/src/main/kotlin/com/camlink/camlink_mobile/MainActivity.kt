package com.camlink.camlink_mobile

import android.Manifest
import android.content.pm.PackageManager
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    companion object {
        private const val CAMERA_CHANNEL = "com.camlink/camera"
        private const val FRAME_CHANNEL = "com.camlink/h264"
        private const val AUDIO_CHANNEL = "com.camlink/audio"
        private const val REQ_PERMS_STREAM = 9001
        private const val REQ_CAMERA_PREVIEW = 9002
        private const val REQ_AUDIO_PERMISSION = 9003
    }

    private var streamer: CameraH264Streamer? = null
    private var audioStreamer: AudioStreamer? = null
    private var pendingStartArgs: Map<String, Any>? = null
    private var pendingResult: MethodChannel.Result? = null

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)

        val camStreamer = CameraH264Streamer(this, flutterEngine.renderer)
        val micStreamer = AudioStreamer()
        streamer = camStreamer
        audioStreamer = micStreamer

        EventChannel(flutterEngine.dartExecutor.binaryMessenger, FRAME_CHANNEL)
            .setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    camStreamer.eventSink = events
                }

                override fun onCancel(arguments: Any?) {
                    camStreamer.eventSink = null
                }
            })

        EventChannel(flutterEngine.dartExecutor.binaryMessenger, AUDIO_CHANNEL)
            .setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    micStreamer.eventSink = events
                }

                override fun onCancel(arguments: Any?) {
                    micStreamer.eventSink = null
                }
            })

        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, CAMERA_CHANNEL)
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "initPreview" -> {
                        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                            pendingResult = result
                            requestPermissions(arrayOf(Manifest.permission.CAMERA), REQ_CAMERA_PREVIEW)
                        } else {
                            result.success(camStreamer.startPreviewOnly())
                        }
                    }
                    "startStream" -> {
                        @Suppress("UNCHECKED_CAST")
                        val args = (call.arguments as? Map<String, Any>) ?: emptyMap()
                        val missing = mutableListOf<String>()
                        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                            missing.add(Manifest.permission.CAMERA)
                        }
                        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                            missing.add(Manifest.permission.RECORD_AUDIO)
                        }
                        if (missing.isNotEmpty()) {
                            pendingStartArgs = args
                            pendingResult = result
                            requestPermissions(missing.toTypedArray(), REQ_PERMS_STREAM)
                        } else {
                            startWithArgs(args, result)
                        }
                    }
                    "stopStream" -> {
                        CamLinkForegroundService.stop(this)
                        micStreamer.stop()
                        camStreamer.stop()
                        result.success(null)
                    }
                    "switchCamera" -> {
                        val back = call.argument<Boolean>("backCamera") ?: true
                        camStreamer.switchCamera(back)
                        result.success(null)
                    }
                    "setTorch" -> {
                        val enabled = call.argument<Boolean>("enabled") ?: false
                        camStreamer.setTorch(enabled)
                        result.success(null)
                    }
                    "setZoom" -> {
                        val zoom = (call.argument<Number>("zoom") ?: 1.0).toFloat()
                        camStreamer.setZoom(zoom)
                        result.success(null)
                    }
                    "setMicMuted" -> {
                        val muted = call.argument<Boolean>("muted") ?: false
                        micStreamer.setMuted(muted)
                        result.success(null)
                    }
                    "setAudioEnabled" -> {
                        val enabled = call.argument<Boolean>("enabled") ?: true
                        if (!enabled) {
                            micStreamer.stop()
                            result.success(true)
                        } else if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                            pendingResult = result
                            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO_PERMISSION)
                        } else {
                            if (!micStreamer.isRunning()) {
                                micStreamer.start()
                            }
                            result.success(true)
                        }
                    }
                    "setAudioConfig" -> {
                        val gain = (call.argument<Number>("gain"))?.toFloat()
                        val source = call.argument<String>("source")
                        val ns = call.argument<Boolean>("noiseSuppression")
                        val aec = call.argument<Boolean>("echoCancellation")
                        val agc = call.argument<Boolean>("autoGainControl")
                        val muted = call.argument<Boolean>("muted")
                        val enabled = call.argument<Boolean>("enabled")

                        micStreamer.configure(
                            gain = gain,
                            sourceMode = source,
                            noiseSuppression = ns,
                            echoCancellation = aec,
                            autoGainControl = agc,
                            muted = muted
                        )
                        if (enabled == false) {
                            micStreamer.stop()
                        } else if (enabled == true && !micStreamer.isRunning()) {
                            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                                micStreamer.start()
                            }
                        }
                        result.success(micStreamer.activeSampleRate)
                    }
                    "getAudioCapabilities" -> {
                        val caps = HashMap<String, Any>(AudioStreamer.capabilitiesMap())
                        caps["hasMicPermission"] =
                            checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
                        caps["sampleRate"] = micStreamer.activeSampleRate
                        caps["isRunning"] = micStreamer.isRunning()
                        result.success(caps)
                    }
                    "requestIdr" -> {
                        camStreamer.requestIdr()
                        result.success(null)
                    }
                    "getDeviceName" -> {
                        val name = "${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}".trim()
                        result.success(name)
                    }
                    else -> result.notImplemented()
                }
            }
    }

    private fun startWithArgs(args: Map<String, Any>, result: MethodChannel.Result) {
        val width = (args["width"] as? Number)?.toInt() ?: 1280
        val height = (args["height"] as? Number)?.toInt() ?: 720
        val fps = (args["fps"] as? Number)?.toInt() ?: 30
        val bitrate = (args["bitrate"] as? Number)?.toInt() ?: 6_000_000
        val backCamera = (args["backCamera"] as? Boolean) ?: true
        val preferJpeg = (args["preferJpeg"] as? Boolean) ?: false
        val enableAudio = (args["enableAudio"] as? Boolean) ?: true
        val micMuted = (args["micMuted"] as? Boolean) ?: false
        val audioGain = (args["audioGain"] as? Number)?.toFloat() ?: 1.0f
        val audioSource = (args["audioSource"] as? String) ?: "auto"
        val noiseSuppression = (args["noiseSuppression"] as? Boolean) ?: true
        val echoCancellation = (args["echoCancellation"] as? Boolean) ?: true
        val autoGainControl = (args["autoGainControl"] as? Boolean) ?: false

        CamLinkForegroundService.start(this)
        val tid = streamer?.start(width, height, fps, bitrate, backCamera, preferJpeg)
        audioStreamer?.configure(
            gain = audioGain,
            sourceMode = audioSource,
            noiseSuppression = noiseSuppression,
            echoCancellation = echoCancellation,
            autoGainControl = autoGainControl,
            muted = micMuted
        )
        if (enableAudio &&
            checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
        ) {
            audioStreamer?.start()
        } else {
            audioStreamer?.stop()
        }
        result.success(tid)
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        val res = pendingResult
        val args = pendingStartArgs
        pendingResult = null
        pendingStartArgs = null

        if (res == null) return
        if (requestCode == REQ_AUDIO_PERMISSION) {
            val micGranted = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
            if (micGranted) {
                audioStreamer?.start()
            }
            res.success(micGranted)
            return
        }

        val camGranted = checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED
        if (!camGranted) {
            res.error("CAMERA_DENIED", "Camera permission denied", null)
            return
        }

        when (requestCode) {
            REQ_CAMERA_PREVIEW -> res.success(streamer?.startPreviewOnly())
            REQ_PERMS_STREAM -> startWithArgs(args ?: emptyMap(), res)
        }
    }

    override fun onDestroy() {
        CamLinkForegroundService.stop(this)
        audioStreamer?.stop()
        streamer?.stop()
        super.onDestroy()
    }
}

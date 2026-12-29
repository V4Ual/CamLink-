package com.camlink.camlink_mobile

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.ImageFormat
import android.graphics.Rect
import android.graphics.SurfaceTexture
import android.graphics.YuvImage
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.Image
import android.media.ImageReader
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.util.Range
import android.util.Size
import android.view.Surface
import io.flutter.plugin.common.EventChannel
import io.flutter.view.TextureRegistry
import java.io.ByteArrayOutputStream
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs

class CameraH264Streamer(
    private val context: Context,
    private val textureRegistry: TextureRegistry
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private var bgThread: HandlerThread? = null
    private var bgHandler: Handler? = null

    private var surfaceEntry: TextureRegistry.SurfaceTextureEntry? = null
    private var previewSurface: Surface? = null

    private var cameraDevice: CameraDevice? = null
    private var captureSession: CameraCaptureSession? = null
    private var previewBuilder: CaptureRequest.Builder? = null

    private var encoder: MediaCodec? = null
    private var encoderInputSurface: Surface? = null
    private var drainThread: Thread? = null

    private var imageReader: ImageReader? = null
    private val streaming = AtomicBoolean(false)
    private val previewing = AtomicBoolean(false)

    @Volatile
    var eventSink: EventChannel.EventSink? = null

    private var width = 1280
    private var height = 720
    private var fps = 30
    private var bitrate = 6_000_000
    private var useBackCamera = true
    private var useJpeg = false
    private var torchEnabled = false
    private var zoomRatio = 1.0f
    private var sensorRect: Rect? = null
    private var maxZoom = 1.0f
    private var bestFpsRange: Range<Int>? = null
    private var supportedYuvSize: Size = Size(1280, 720)
    private var lastJpegSendNs = 0L

    fun ensureTextureId(): Long {
        if (surfaceEntry == null) {
            surfaceEntry = textureRegistry.createSurfaceTexture()
        }
        return surfaceEntry!!.id()
    }

    @SuppressLint("MissingPermission")
    fun startPreviewOnly(width: Int = 1280, height: Int = 720, backCamera: Boolean = true): Long {
        if (streaming.get()) return ensureTextureId()
        stop()
        this.width = width
        this.height = height
        this.useBackCamera = backCamera

        val tid = ensureTextureId()
        ensureBgThread()
        previewing.set(true)
        openCamera(withEncoder = false)
        return tid
    }

    @SuppressLint("MissingPermission")
    fun start(
        width: Int,
        height: Int,
        fps: Int,
        bitrate: Int,
        backCamera: Boolean,
        preferJpeg: Boolean = false
    ): Long {
        stop()

        this.width = width
        this.height = height
        this.fps = fps
        this.bitrate = bitrate
        this.useBackCamera = backCamera
        this.useJpeg = preferJpeg

        val tid = ensureTextureId()
        ensureBgThread()

        if (!this.useJpeg) {
            try {
                setupH264Encoder()
            } catch (_: Throwable) {
                // Automatic fallback to JPEG if device/emulator H.264 surface encoder fails
                this.useJpeg = true
                releaseH264Encoder()
            }
        }

        if (this.useJpeg) {
            setupJpegReader()
        }

        streaming.set(true)
        previewing.set(true)

        if (!this.useJpeg) {
            startH264DrainLoop()
        }

        openCamera(withEncoder = true)
        return tid
    }

    private fun ensureBgThread() {
        if (bgThread == null) {
            bgThread = HandlerThread("CamLinkCameraBg").apply { start() }
            bgHandler = Handler(bgThread!!.looper)
        }
    }

    private fun setupH264Encoder() {
        val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height).apply {
            setInteger(
                MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface
            )
            setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
            setInteger(MediaFormat.KEY_FRAME_RATE, fps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
        }
        val codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        encoderInputSurface = codec.createInputSurface()
        codec.start()
        encoder = codec
    }

    private fun releaseH264Encoder() {
        try {
            encoder?.signalEndOfInputStream()
        } catch (_: Exception) {}
        try {
            drainThread?.join(400)
        } catch (_: Exception) {}
        drainThread = null
        try {
            encoder?.stop()
        } catch (_: Exception) {}
        try {
            encoder?.release()
        } catch (_: Exception) {}
        encoder = null
        encoderInputSurface?.release()
        encoderInputSurface = null
    }

    private fun setupJpegReader() {
        imageReader?.close()
        val w = supportedYuvSize.width
        val h = supportedYuvSize.height
        val reader = ImageReader.newInstance(w, h, ImageFormat.YUV_420_888, 2)
        reader.setOnImageAvailableListener({ r ->
            val img = r.acquireLatestImage() ?: return@setOnImageAvailableListener
            try {
                if (!streaming.get()) return@setOnImageAvailableListener
                val nowNs = System.nanoTime()
                val minIntervalNs = 1_000_000_000L / fps.coerceAtLeast(1)
                if (nowNs - lastJpegSendNs < minIntervalNs) return@setOnImageAvailableListener
                lastJpegSendNs = nowNs

                val jpeg = yuv420ToJpeg(img, 75)
                if (jpeg.isNotEmpty()) {
                    emitFrame(
                        data = jpeg,
                        isConfig = false,
                        isKeyframe = true,
                        ptsUs = img.timestamp / 1000L
                    )
                }
            } finally {
                img.close()
            }
        }, bgHandler)
        imageReader = reader
    }

    private fun yuv420ToJpeg(image: Image, quality: Int): ByteArray {
        val w = image.width
        val h = image.height
        val yPlane = image.planes[0]
        val uPlane = image.planes[1]
        val vPlane = image.planes[2]

        val nv21 = ByteArray(w * h * 3 / 2)
        val yBuf = yPlane.buffer
        val yRowStride = yPlane.rowStride
        var pos = 0
        for (row in 0 until h) {
            yBuf.position(row * yRowStride)
            yBuf.get(nv21, pos, w)
            pos += w
        }

        val uBuf = uPlane.buffer
        val vBuf = vPlane.buffer
        val uvRowStride = uPlane.rowStride
        val uvPixelStride = uPlane.pixelStride
        val chromaH = h / 2
        val chromaW = w / 2
        for (row in 0 until chromaH) {
            val rowOffset = row * uvRowStride
            for (col in 0 until chromaW) {
                val idx = rowOffset + col * uvPixelStride
                nv21[pos++] = vBuf.get(idx)
                nv21[pos++] = uBuf.get(idx)
            }
        }

        val out = ByteArrayOutputStream()
        val yuv = YuvImage(nv21, ImageFormat.NV21, w, h, null)
        yuv.compressToJpeg(Rect(0, 0, w, h), quality, out)
        return out.toByteArray()
    }

    private fun startH264DrainLoop() {
        drainThread = Thread({
            val info = MediaCodec.BufferInfo()
            var cachedConfig: ByteArray? = null
            var seenKeyframe = false

            while (streaming.get()) {
                val codec = encoder ?: break
                val outIdx = try {
                    codec.dequeueOutputBuffer(info, 10_000)
                } catch (_: IllegalStateException) {
                    break
                }

                if (outIdx >= 0) {
                    val outBuf = codec.getOutputBuffer(outIdx)
                    if (outBuf != null && info.size > 0) {
                        outBuf.position(info.offset)
                        outBuf.limit(info.offset + info.size)
                        val bytes = ByteArray(info.size)
                        outBuf.get(bytes)

                        val isConfig = (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                        val isKeyframe = (info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0

                        if (isConfig) {
                            // Cache SPS+PPS and attach to the upcoming IDR keyframe
                            cachedConfig = bytes
                        } else if (isKeyframe) {
                            seenKeyframe = true
                            val payload = if (cachedConfig != null) cachedConfig!! + bytes else bytes
                            emitFrame(
                                payload,
                                isConfig = cachedConfig != null,
                                isKeyframe = true,
                                ptsUs = info.presentationTimeUs
                            )
                        } else if (seenKeyframe) {
                            emitFrame(
                                bytes,
                                isConfig = false,
                                isKeyframe = false,
                                ptsUs = info.presentationTimeUs
                            )
                        }
                    }
                    try {
                        codec.releaseOutputBuffer(outIdx, false)
                    } catch (_: IllegalStateException) {
                        break
                    }
                }
            }
        }, "CamLinkEncoderDrain").apply { start() }
    }

    private fun emitFrame(data: ByteArray, isConfig: Boolean, isKeyframe: Boolean, ptsUs: Long) {
        val map = HashMap<String, Any>(4)
        map["data"] = data
        map["isConfig"] = isConfig
        map["isKeyframe"] = isKeyframe
        map["ptsUs"] = ptsUs
        mainHandler.post {
            if (streaming.get()) {
                eventSink?.success(map)
            }
        }
    }

    private fun chooseSupportedSize(sizes: Array<Size>?, reqW: Int, reqH: Int): Size {
        if (sizes == null || sizes.isEmpty()) return Size(reqW, reqH)
        for (s in sizes) {
            if (s.width == reqW && s.height == reqH) return s
        }
        return sizes.minByOrNull { abs(it.width - reqW) + abs(it.height - reqH) } ?: Size(reqW, reqH)
    }

    private fun chooseFpsRange(ranges: Array<Range<Int>>?, targetFps: Int): Range<Int>? {
        if (ranges == null || ranges.isEmpty()) return null
        return ranges.firstOrNull { it.lower <= targetFps && it.upper >= targetFps }
            ?: ranges.maxByOrNull { it.upper }
    }

    @SuppressLint("MissingPermission")
    private fun openCamera(withEncoder: Boolean) {
        val mgr = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
        val targetFacing = if (useBackCamera) {
            CameraCharacteristics.LENS_FACING_BACK
        } else {
            CameraCharacteristics.LENS_FACING_FRONT
        }

        var chosenId: String? = null
        var chosenChars: CameraCharacteristics? = null
        for (id in mgr.cameraIdList) {
            val chars = mgr.getCameraCharacteristics(id)
            if (chars.get(CameraCharacteristics.LENS_FACING) == targetFacing) {
                chosenId = id
                chosenChars = chars
                break
            }
        }
        if (chosenId == null && mgr.cameraIdList.isNotEmpty()) {
            chosenId = mgr.cameraIdList[0]
            chosenChars = mgr.getCameraCharacteristics(chosenId)
        }
        val camId = chosenId ?: return

        if (chosenChars != null) {
            sensorRect = chosenChars.get(CameraCharacteristics.SENSOR_INFO_ACTIVE_ARRAY_SIZE)
            maxZoom = chosenChars.get(CameraCharacteristics.SCALER_AVAILABLE_MAX_DIGITAL_ZOOM) ?: 1.0f
            bestFpsRange = chooseFpsRange(
                chosenChars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES),
                fps
            )

            val map = chosenChars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
            supportedYuvSize = chooseSupportedSize(
                map?.getOutputSizes(ImageFormat.YUV_420_888),
                width,
                height
            )
            if (useJpeg) {
                setupJpegReader()
            }
            val previewSize = chooseSupportedSize(
                map?.getOutputSizes(SurfaceTexture::class.java),
                width,
                height
            )
            val st = surfaceEntry!!.surfaceTexture()
            st.setDefaultBufferSize(previewSize.width, previewSize.height)
            previewSurface?.release()
            previewSurface = Surface(st)
        } else {
            val st = surfaceEntry!!.surfaceTexture()
            st.setDefaultBufferSize(width, height)
            previewSurface?.release()
            previewSurface = Surface(st)
        }

        mgr.openCamera(camId, object : CameraDevice.StateCallback() {
            override fun onOpened(camera: CameraDevice) {
                if (!previewing.get()) {
                    camera.close()
                    return
                }
                cameraDevice = camera
                createCaptureSession(camera, withEncoder)
            }

            override fun onDisconnected(camera: CameraDevice) {
                camera.close()
            }

            override fun onError(camera: CameraDevice, error: Int) {
                camera.close()
            }
        }, bgHandler)
    }

    private fun createCaptureSession(camera: CameraDevice, withEncoder: Boolean) {
        val targets = mutableListOf<Surface>()
        previewSurface?.let { targets.add(it) }
        if (withEncoder) {
            if (useJpeg) {
                imageReader?.surface?.let { targets.add(it) }
            } else {
                encoderInputSurface?.let { targets.add(it) }
            }
        }
        if (targets.isEmpty()) return

        val template = if (withEncoder) CameraDevice.TEMPLATE_RECORD else CameraDevice.TEMPLATE_PREVIEW
        val builder = camera.createCaptureRequest(template)
        targets.forEach { builder.addTarget(it) }
        builder.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO)
        bestFpsRange?.let { builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, it) }
        applyBuilderControls(builder)
        previewBuilder = builder

        @Suppress("DEPRECATION")
        camera.createCaptureSession(targets, object : CameraCaptureSession.StateCallback() {
            override fun onConfigured(session: CameraCaptureSession) {
                if (!previewing.get()) return
                captureSession = session
                updateRepeatingRequest()
            }

            override fun onConfigureFailed(session: CameraCaptureSession) {
                // If hardware H.264 surface failed to configure (e.g., emulator HAL), retry with JPEG
                if (withEncoder && !useJpeg) {
                    useJpeg = true
                    releaseH264Encoder()
                    setupJpegReader()
                    createCaptureSession(camera, true)
                }
            }
        }, bgHandler)
    }

    private fun applyBuilderControls(builder: CaptureRequest.Builder) {
        builder.set(
            CaptureRequest.FLASH_MODE,
            if (torchEnabled && useBackCamera) CaptureRequest.FLASH_MODE_TORCH else CaptureRequest.FLASH_MODE_OFF
        )
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            builder.set(CaptureRequest.CONTROL_ZOOM_RATIO, zoomRatio.coerceIn(1.0f, maxZoom.coerceAtLeast(1.0f)))
        } else {
            val rect = sensorRect
            if (rect != null && zoomRatio > 1.0f) {
                val z = zoomRatio.coerceIn(1.0f, maxZoom.coerceAtLeast(1.0f))
                val cx = rect.width() / 2
                val cy = rect.height() / 2
                val hw = (rect.width() / (2.0f * z)).toInt()
                val hh = (rect.height() / (2.0f * z)).toInt()
                builder.set(CaptureRequest.SCALER_CROP_REGION, Rect(cx - hw, cy - hh, cx + hw, cy + hh))
            } else if (rect != null) {
                builder.set(CaptureRequest.SCALER_CROP_REGION, rect)
            }
        }
    }

    private fun updateRepeatingRequest() {
        val session = captureSession ?: return
        val builder = previewBuilder ?: return
        try {
            applyBuilderControls(builder)
            session.setRepeatingRequest(builder.build(), null, bgHandler)
        } catch (_: Exception) {
        }
    }

    fun switchCamera(backCamera: Boolean) {
        if (this.useBackCamera == backCamera) return
        this.useBackCamera = backCamera
        if (!previewing.get()) return
        try {
            captureSession?.close()
            captureSession = null
            cameraDevice?.close()
            cameraDevice = null
            openCamera(withEncoder = streaming.get())
        } catch (_: Exception) {
        }
    }

    fun setTorch(enabled: Boolean) {
        torchEnabled = enabled
        updateRepeatingRequest()
    }

    fun setZoom(zoom: Float) {
        zoomRatio = zoom
        updateRepeatingRequest()
    }

    fun requestIdr() {
        val codec = encoder ?: return
        try {
            val params = Bundle().apply {
                putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
            }
            codec.setParameters(params)
        } catch (_: Exception) {
        }
    }

    fun stopStreamKeepPreview() {
        streaming.set(false)
        releaseH264Encoder()
        imageReader?.close()
        imageReader = null
        if (previewing.get()) {
            try {
                captureSession?.close()
                captureSession = null
                cameraDevice?.close()
                cameraDevice = null
                openCamera(withEncoder = false)
            } catch (_: Exception) {}
        }
    }

    fun stop() {
        streaming.set(false)
        previewing.set(false)
        try {
            captureSession?.close()
        } catch (_: Exception) {}
        captureSession = null
        try {
            cameraDevice?.close()
        } catch (_: Exception) {}
        cameraDevice = null
        previewBuilder = null

        releaseH264Encoder()

        imageReader?.close()
        imageReader = null

        previewSurface?.release()
        previewSurface = null

        bgThread?.quitSafely()
        try {
            bgThread?.join(300)
        } catch (_: Exception) {}
        bgThread = null
        bgHandler = null
    }
}

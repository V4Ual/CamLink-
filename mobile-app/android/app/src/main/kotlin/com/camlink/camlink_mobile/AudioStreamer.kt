package com.camlink.camlink_mobile

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.Handler
import android.os.Looper
import io.flutter.plugin.common.EventChannel
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.min
import kotlin.math.sqrt

class AudioStreamer {
    companion object {
        const val TARGET_SAMPLE_RATE = 48_000
        const val CHUNK_SAMPLES = 960 // 20ms @ 48kHz

        fun capabilitiesMap(): Map<String, Boolean> {
            val ns = try { NoiseSuppressor.isAvailable() } catch (_: Throwable) { false }
            val aec = try { AcousticEchoCanceler.isAvailable() } catch (_: Throwable) { false }
            val agc = try { AutomaticGainControl.isAvailable() } catch (_: Throwable) { false }
            return mapOf(
                "noiseSuppression" to ns,
                "echoCancellation" to aec,
                "autoGainControl" to agc
            )
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val running = AtomicBoolean(false)
    private val muted = AtomicBoolean(false)
    private var recorder: AudioRecord? = null
    private var thread: Thread? = null

    private var noiseSuppressor: NoiseSuppressor? = null
    private var echoCanceler: AcousticEchoCanceler? = null
    private var autoGainControl: AutomaticGainControl? = null

    @Volatile
    var eventSink: EventChannel.EventSink? = null

    @Volatile
    var gain: Float = 1.0f
        private set

    @Volatile
    var sourceMode: String = "auto"
        private set

    @Volatile
    var noiseSuppressionEnabled: Boolean = true
        private set

    @Volatile
    var echoCancellationEnabled: Boolean = true
        private set

    @Volatile
    var autoGainControlEnabled: Boolean = false
        private set

    @Volatile
    var activeSampleRate: Int = TARGET_SAMPLE_RATE
        private set

    fun isRunning(): Boolean = running.get()

    fun setMuted(value: Boolean) {
        muted.set(value)
    }

    fun configure(
        gain: Float? = null,
        sourceMode: String? = null,
        noiseSuppression: Boolean? = null,
        echoCancellation: Boolean? = null,
        autoGainControl: Boolean? = null,
        muted: Boolean? = null
    ) {
        if (gain != null) {
            this.gain = gain.coerceIn(0.0f, 3.0f)
        }
        val prevSource = this.sourceMode
        if (sourceMode != null) {
            this.sourceMode = sourceMode
        }
        if (noiseSuppression != null) {
            this.noiseSuppressionEnabled = noiseSuppression
        }
        if (echoCancellation != null) {
            this.echoCancellationEnabled = echoCancellation
        }
        if (autoGainControl != null) {
            this.autoGainControlEnabled = autoGainControl
        }
        if (muted != null) {
            this.muted.set(muted)
        }

        if (running.get()) {
            if (sourceMode != null && sourceMode != prevSource) {
                start()
            } else {
                applyAudioEffects()
            }
        }
    }

    private fun resolveAudioSources(mode: String): IntArray {
        val unprocessed = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            MediaRecorder.AudioSource.UNPROCESSED
        } else {
            MediaRecorder.AudioSource.VOICE_RECOGNITION
        }
        return when (mode) {
            "voice_communication" -> intArrayOf(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                MediaRecorder.AudioSource.MIC
            )
            "camcorder" -> intArrayOf(
                MediaRecorder.AudioSource.CAMCORDER,
                MediaRecorder.AudioSource.MIC
            )
            "unprocessed" -> intArrayOf(
                unprocessed,
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                MediaRecorder.AudioSource.MIC
            )
            "mic" -> intArrayOf(
                MediaRecorder.AudioSource.MIC,
                MediaRecorder.AudioSource.VOICE_COMMUNICATION
            )
            else -> intArrayOf(
                MediaRecorder.AudioSource.MIC,
                MediaRecorder.AudioSource.VOICE_COMMUNICATION
            )
        }
    }

    private fun applyAudioEffects() {
        val rec = recorder ?: return
        val sessionId = rec.audioSessionId

        try {
            if (NoiseSuppressor.isAvailable()) {
                if (noiseSuppressor == null) {
                    noiseSuppressor = NoiseSuppressor.create(sessionId)
                }
                noiseSuppressor?.enabled = noiseSuppressionEnabled
            }
        } catch (_: Throwable) {}

        try {
            if (AcousticEchoCanceler.isAvailable()) {
                if (echoCanceler == null) {
                    echoCanceler = AcousticEchoCanceler.create(sessionId)
                }
                echoCanceler?.enabled = echoCancellationEnabled
            }
        } catch (_: Throwable) {}

        try {
            if (AutomaticGainControl.isAvailable()) {
                if (autoGainControl == null) {
                    autoGainControl = AutomaticGainControl.create(sessionId)
                }
                autoGainControl?.enabled = autoGainControlEnabled
            }
        } catch (_: Throwable) {}
    }

    private fun releaseAudioEffects() {
        try {
            noiseSuppressor?.release()
        } catch (_: Throwable) {}
        noiseSuppressor = null

        try {
            echoCanceler?.release()
        } catch (_: Throwable) {}
        echoCanceler = null

        try {
            autoGainControl?.release()
        } catch (_: Throwable) {}
        autoGainControl = null
    }

    @SuppressLint("MissingPermission")
    fun start() {
        stop()

        val rates = intArrayOf(48_000, 44_100, 16_000)
        val sources = resolveAudioSources(sourceMode)

        var chosenRec: AudioRecord? = null
        var chosenRate = TARGET_SAMPLE_RATE

        outer@ for (src in sources) {
            for (rate in rates) {
                val minBuf = AudioRecord.getMinBufferSize(
                    rate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
                )
                if (minBuf <= 0) continue
                val rec = try {
                    AudioRecord(
                        src,
                        rate,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                        (minBuf * 2).coerceAtLeast(rate / 10 * 2)
                    )
                } catch (_: Throwable) {
                    null
                }
                if (rec != null && rec.state == AudioRecord.STATE_INITIALIZED) {
                    chosenRec = rec
                    chosenRate = rate
                    break@outer
                }
                rec?.release()
            }
        }

        val rec = chosenRec ?: return
        recorder = rec
        activeSampleRate = chosenRate
        applyAudioEffects()

        running.set(true)
        rec.startRecording()

        val inSamples = (chosenRate / 50).coerceAtLeast(160) // 20ms chunk
        thread = Thread({
            val shortBuf = ShortArray(inSamples)
            var lastMutedEmitNs = 0L
            while (running.get()) {
                val read = rec.read(shortBuf, 0, shortBuf.size)
                if (read <= 0) continue

                if (muted.get()) {
                    val nowNs = System.nanoTime()
                    if (nowNs - lastMutedEmitNs >= 150_000_000L) {
                        lastMutedEmitNs = nowNs
                        mainHandler.post {
                            if (running.get()) {
                                eventSink?.success(
                                    hashMapOf(
                                        "muted" to true,
                                        "level" to 0.0
                                    )
                                )
                            }
                        }
                    }
                    continue
                }

                val currentGain = gain
                var sumSq = 0.0
                if (currentGain != 1.0f) {
                    for (i in 0 until read) {
                        val scaled = (shortBuf[i] * currentGain).toInt()
                            .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
                        val s = scaled.toShort()
                        shortBuf[i] = s
                        val d = s.toDouble()
                        sumSq += d * d
                    }
                } else {
                    for (i in 0 until read) {
                        val d = shortBuf[i].toDouble()
                        sumSq += d * d
                    }
                }
                val rms = sqrt(sumSq / read.coerceAtLeast(1)) / 32768.0
                val level = min(1.0, rms * 4.0)

                val pcmBytes = if (chosenRate == TARGET_SAMPLE_RATE) {
                    shortsToLeBytes(shortBuf, read)
                } else {
                    resampleTo48kLeBytes(shortBuf, read, chosenRate)
                }
                val ptsUs = System.nanoTime() / 1000L
                mainHandler.post {
                    if (running.get()) {
                        eventSink?.success(
                            hashMapOf(
                                "data" to pcmBytes,
                                "ptsUs" to ptsUs,
                                "level" to level,
                                "muted" to false
                            )
                        )
                    }
                }
            }
        }, "CamLinkAudioCapture").apply { start() }
    }

    private fun shortsToLeBytes(samples: ShortArray, count: Int): ByteArray {
        val bb = ByteBuffer.allocate(count * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until count) {
            bb.putShort(samples[i])
        }
        return bb.array()
    }

    private fun resampleTo48kLeBytes(samples: ShortArray, count: Int, srcRate: Int): ByteArray {
        val outCount = ((count.toLong() * TARGET_SAMPLE_RATE) / srcRate).toInt().coerceAtLeast(1)
        val bb = ByteBuffer.allocate(outCount * 2).order(ByteOrder.LITTLE_ENDIAN)
        val ratio = (count - 1).toDouble() / (outCount - 1).coerceAtLeast(1)
        for (i in 0 until outCount) {
            val pos = i * ratio
            val idx = pos.toInt().coerceIn(0, count - 1)
            val next = (idx + 1).coerceAtMost(count - 1)
            val frac = pos - idx
            val v = (samples[idx] * (1.0 - frac) + samples[next] * frac).toInt()
                .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
            bb.putShort(v.toShort())
        }
        return bb.array()
    }

    fun stop() {
        running.set(false)
        try {
            recorder?.stop()
        } catch (_: Exception) {}
        try {
            thread?.join(300)
        } catch (_: Exception) {}
        thread = null
        releaseAudioEffects()
        try {
            recorder?.release()
        } catch (_: Exception) {}
        recorder = null
    }
}

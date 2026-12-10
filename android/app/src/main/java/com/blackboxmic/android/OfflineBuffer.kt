package com.blackboxmic.android

import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.EOFException
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream

/**
 * Disk-backed FIFO queue of Opus frames stored in bounded segment files.
 * Enforces a configurable maximum total size (bytes), evicting oldest segments first.
 */
class OfflineBuffer(
    private val dir: File,
    private val maxBytesProvider: () -> Long,
    private val segmentMaxBytes: Int = 64 * 1024
) {
    private val lock = Any()
    private var currentFile: File? = null
    private var currentOut: DataOutputStream? = null
    private var currentSize = 0
    private var nextSeq = 1L

    var evictedSegments: Int = 0
        private set

    init {
        dir.mkdirs()
        val existingMax = dir.listFiles()
            ?.mapNotNull { it.name.removePrefix("seg_").removeSuffix(".bin").toLongOrNull() }
            ?.maxOrNull() ?: 0L
        nextSeq = existingMax + 1L
    }

    fun enqueue(packet: ByteArray) {
        synchronized(lock) {
            ensureOpenSegment()
            val out = currentOut ?: return
            out.writeInt(packet.size)
            out.write(packet)
            currentSize += 4 + packet.size

            if (currentSize >= segmentMaxBytes) {
                closeCurrentSegment()
            }
            enforceLimit()
        }
    }

    fun hasPending(): Boolean {
        synchronized(lock) {
            return (dir.listFiles()?.isNotEmpty() == true) || currentSize > 0
        }
    }

    /**
     * Return the oldest segment file and its decoded Opus packets.
     * Caller must call [deleteSegment] after successfully sending all packets.
     */
    fun peekOldestSegment(): Pair<File, List<ByteArray>>? {
        synchronized(lock) {
            val closedFiles = sortedSegments().filter { it != currentFile }
            val target = closedFiles.firstOrNull() ?: run {
                if (currentSize > 0) {
                    closeCurrentSegment()
                    sortedSegments().firstOrNull()
                } else {
                    null
                }
            } ?: return null

            val packets = readSegment(target)
            return if (packets.isEmpty()) {
                target.delete()
                null
            } else {
                target to packets
            }
        }
    }

    fun deleteSegment(file: File) {
        synchronized(lock) {
            file.delete()
        }
    }

    fun close() {
        synchronized(lock) {
            closeCurrentSegment()
        }
    }

    private fun ensureOpenSegment() {
        if (currentOut != null) return
        val file = File(dir, "seg_%08d.bin".format(nextSeq++))
        currentFile = file
        currentOut = DataOutputStream(BufferedOutputStream(FileOutputStream(file, true)))
        currentSize = 0
    }

    private fun closeCurrentSegment() {
        runCatching { currentOut?.flush() }
        runCatching { currentOut?.close() }
        currentOut = null
        currentFile = null
        currentSize = 0
    }

    private fun sortedSegments(): List<File> =
        (dir.listFiles()?.filter { it.isFile && it.name.endsWith(".bin") } ?: emptyList())
            .sortedBy { it.name }

    private fun enforceLimit() {
        val maxBytes = maxBytesProvider()
        if (maxBytes <= 0L) return // -1 = infinite

        var files = sortedSegments()
        var total = files.sumOf { it.length() }
        for (file in files) {
            if (total <= maxBytes) break
            if (file == currentFile) continue
            val len = file.length()
            if (file.delete()) {
                total -= len
                evictedSegments++
            }
        }
    }

    private fun readSegment(file: File): List<ByteArray> {
        val packets = mutableListOf<ByteArray>()
        DataInputStream(BufferedInputStream(FileInputStream(file))).use { input ->
            while (true) {
                val len = try {
                    input.readInt()
                } catch (_: EOFException) {
                    break
                }
                if (len <= 0 || len > 65536) break
                val buf = ByteArray(len)
                try {
                    input.readFully(buf)
                } catch (_: EOFException) {
                    break
                }
                packets.add(buf)
            }
        }
        return packets
    }
}

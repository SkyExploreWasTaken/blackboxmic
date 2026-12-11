package com.blackboxmic.android

import androidx.annotation.Keep

class ShellUserService @Keep constructor() : IShellService.Stub() {
    override fun runCommand(cmd: String): String {
        return try {
            val proc = ProcessBuilder("sh", "-c", cmd)
                .redirectErrorStream(true)
                .start()
            val exit = proc.waitFor()
            val out = proc.inputStream.bufferedReader().readText().trim()
            "exit=$exit $out".trim()
        } catch (t: Throwable) {
            "error=${t.message}"
        }
    }
}

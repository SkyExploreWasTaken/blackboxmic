package com.blackboxmic.android

import android.app.Activity
import android.app.Application
import android.content.Context
import android.os.Bundle
import java.util.concurrent.Executors

class BlackboxApplication : Application() {

    override fun onCreate() {
        super.onCreate()
        registerActivityLifecycleCallbacks(object : ActivityLifecycleCallbacks {
            override fun onActivityStarted(activity: Activity) {
                synchronized(lock) {
                    startedActivities++
                }
                syncMicPrivacyIndicator(applicationContext)
            }

            override fun onActivityStopped(activity: Activity) {
                synchronized(lock) {
                    startedActivities = (startedActivities - 1).coerceAtLeast(0)
                }
                syncMicPrivacyIndicator(applicationContext)
            }

            override fun onActivityCreated(activity: Activity, savedInstanceState: Bundle?) {}
            override fun onActivityResumed(activity: Activity) {}
            override fun onActivityPaused(activity: Activity) {}
            override fun onActivitySaveInstanceState(activity: Activity, outState: Bundle) {}
            override fun onActivityDestroyed(activity: Activity) {}
        })
    }

    companion object {
        private val lock = Any()
        private val ioExecutor = Executors.newSingleThreadExecutor()
        private var startedActivities = 0
        private var serviceActive = false
        private var lastAppliedHide: Boolean? = null

        fun setServiceActive(context: Context, active: Boolean) {
            synchronized(lock) {
                serviceActive = active
            }
            syncMicPrivacyIndicator(context.applicationContext)
        }

        fun syncMicPrivacyIndicator(context: Context, force: Boolean = false) {
            val appCtx = context.applicationContext
            val shouldHide = synchronized(lock) {
                val active = startedActivities > 0 || serviceActive
                active &&
                    Prefs.getHardeningMode(appCtx) == "root" &&
                    Prefs.isHideMicIcon(appCtx)
            }
            synchronized(lock) {
                if (!force && lastAppliedHide == shouldHide) return
                lastAppliedHide = shouldHide
            }
            ioExecutor.execute {
                PersistenceHelper.setMicPrivacyIndicatorHidden(shouldHide)
            }
        }
    }
}

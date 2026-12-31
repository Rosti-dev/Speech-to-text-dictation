package com.srs.android.data

import android.app.job.JobInfo
import android.app.job.JobScheduler
import android.content.ComponentName
import android.content.Context
import com.srs.android.SrsApplication
import com.srs.android.audio.PendingRetryJobService

/**
 * Arms the one-off background retry job (JobScheduler replaces the job with
 * the same id, so repeated arms collapse into the latest delay).
 */
object PendingRetryScheduler {
    const val JOB_ID = 0x5A19

    fun schedule(context: Context, delayMs: Long = 5_000L) {
        runCatching {
            val scheduler = context.getSystemService(JobScheduler::class.java) ?: return@runCatching
            val component = ComponentName(context, PendingRetryJobService::class.java)
            val info = JobInfo.Builder(JOB_ID, component)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPersisted(true)
                .setMinimumLatency(delayMs.coerceAtLeast(0L))
                .build()
            scheduler.schedule(info)
            runCatching {
                SrsApplication.instance.debugLog.log(
                    DebugLog.Tag.APP, "pending retry scheduled", "delay_ms=$delayMs"
                )
            }
        }
    }

    /**
     * Arm the job only when no job instance is already scheduled or running,
     * so a park that happens while the job is working cannot replace the
     * in-flight job's own reschedule.
     */
    fun scheduleIfIdle(context: Context, delayMs: Long = 5_000L) {
        runCatching {
            if (PendingRetryJobService.running) return@runCatching
            val scheduler = context.getSystemService(JobScheduler::class.java) ?: return@runCatching
            if (scheduler.getPendingJob(JOB_ID) != null) return@runCatching
            schedule(context, delayMs)
        }
    }

    fun cancel(context: Context) {
        runCatching { context.getSystemService(JobScheduler::class.java)?.cancel(JOB_ID) }
    }
}

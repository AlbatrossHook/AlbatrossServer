/*
 * Copyright 2025 QingWan (qingwanmail@foxmail.com)
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
package qing.albatross.agent;

import android.content.Context;
import android.os.Process;
import android.system.Os;
import android.system.StructStat;

import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Date;
import java.util.Locale;
import java.util.TimeZone;
import java.util.concurrent.ConcurrentHashMap;

import qing.albatross.common.ThreadConfig;
import qing.albatross.core.Albatross;

/**
 * 带缓冲队列的 Android 按天滚动日志工具
 * - 按天分文件（app_2025-11-07.log）
 * - 单文件超限则 .1, .2...
 * - 使用后台线程批量写入，减少 I/O 频率
 */
public class BufferedDailyRollingLogger {

  private static final String DATE_PATTERN = "yyyy-MM-dd";
  private static final String TIMESTAMP_PATTERN = "HH:mm:ss.SSS";

  private static final long FLUSH_INTERVAL_MS = 500;
  private static final int MAX_BUFFER_SIZE = 50;
  /**
   * 写线程单批最多取出的记录数。队列有积压时一批多取一些：每批只做一次
   * flush/释放锁，批越大单位开销越低，追踪洪峰下能显著抬高写线程吞吐。
   */
  private static final int MAX_DRAIN_BATCH = 1024;
  private static final int MAX_QUEUE_ENTRIES = 4096;
  private static final long MAX_QUEUE_BYTES = 4L * 1024L * 1024L;
  private static final int OUTPUT_BUFFER_SIZE = 64 * 1024;
  private static final long DROP_WARNING_INTERVAL_NANOS = 60_000_000_000L;
  private static final long WRITE_ERROR_INTERVAL_NANOS = 60_000_000_000L;
  private static final long WRITE_RETRY_INITIAL_MS = 100L;
  private static final long WRITE_RETRY_MAX_MS = 5_000L;
  private static final long CLOSE_TIMEOUT_MS = 5_000L;
  // close() 主等待超时后，writer 进入下一轮循环即观察到过期 deadline 并丢弃剩余记录
  // 退出，至多写完手上一个批次；这里再等这一段让它收尾，close() 返回时通常已停。
  private static final long CLOSE_GRACE_MS = 1_000L;
  /**
   * 无损入队等待切片。只用 wait 的分片来周期性复查 running/停止条件，
   * 腾出空间由写线程 notifyAll 立即唤醒，不等满整片。
   */
  private static final long LOSSLESS_WAIT_SLICE_MS = 500L;
  /**
   * 无损入队时，写线程连续这么久没有成功写过任何一批（磁盘满/IO 挂死），
   * 就不再无限阻塞生产者，退化为 best-effort 丢弃并告警：trace 会话宁可丢行，
   * 也不能把被追踪线程永久卡在日志调用里。
   */
  private static final long WRITE_STALL_FALLBACK_MS = 10_000L;
  /** 写线程的时间戳格式化缓存槽数：并发生产者会把相邻毫秒交错，单槽会频繁失效 */
  private static final int TIMESTAMP_CACHE_SIZE = 8;
  private static final long MILLIS_PER_DAY = 24L * 60L * 60L * 1000L;


  private static final ConcurrentHashMap<String, Object> FILE_LOCKS = new ConcurrentHashMap<>();

  private final String baseName;
  private final long maxFileSize;
  private final File logDir;
  private final Object fileLock;

  private final ArrayDeque<LogRecord> logQueue = new ArrayDeque<>();
  private final Object queueLock = new Object();
  private volatile boolean running = true;
  private volatile boolean closed;
  private volatile long closeDeadlineMillis;
  private Thread writerThread;
  private FileOutputStream fos;
  private BufferedOutputStream output;
  private File currentFile;
  private String currentDateStr;
  private long currentFileBytes;
  private int nextRollIndex = 1;

  // bufferedBytes includes records in logQueue and the writer's in-flight batch.
  private long bufferedBytes;
  private int bufferedEntryCount;
  private long droppedCount;
  private long reportedDroppedCount;
  private long ioDroppedCount;
  private long lastDropWarningNanos;
  private long lastWriteErrorNanos;
  /** 当前阻塞在无损入队上的生产者数（queueLock 保护） */
  private int waitingProducers;
  /** 等在 flushAndWait 上的调用方数（queueLock 保护） */
  private int flushWaiters;
  /** 无损入队被迫等待的次数/总时长（queueLock 保护） */
  private long blockedCount;
  private long blockedWaitNanos;
  private long lastBlockWarningNanos;
  /** 上一批成功落盘的时刻：写线程长期无进展时无损入队要退化为丢弃 */
  private volatile long lastWriteSuccessMillis;

  // 以下缓存只由写线程访问（writeBatchToDisk/writeStartupMarker 都在 writerLoop 上）
  private final long[] timestampCacheMillis = new long[TIMESTAMP_CACHE_SIZE];
  private final String[] timestampCacheStrings = new String[TIMESTAMP_CACHE_SIZE];
  private final byte[][] timestampCachePrefixes = new byte[TIMESTAMP_CACHE_SIZE][];
  private int timestampCacheCursor;
  private long lastDateKey = Long.MIN_VALUE;
  private String lastDateString;
  private final TimeZone timeZone = TimeZone.getDefault();
  /** 写线程专用行编码缓冲：避免每行拼 String + 单独 getBytes 造成的两次临时分配 */
  private byte[] lineBuffer = new byte[8192];


  public BufferedDailyRollingLogger(Context context, String baseName, long maxFileSize) throws IOException {
    this(context.getFilesDir(), baseName, maxFileSize);
  }

  public BufferedDailyRollingLogger(File logDir, String baseName, long maxFileSize) throws IOException {
    if (logDir == null || !logDir.exists() || !logDir.isDirectory()) {
      throw new IllegalArgumentException("Invalid log directory: " + logDir);
    }
    this.baseName = baseName;
    this.maxFileSize = maxFileSize;
    this.logDir = logDir;
    this.fileLock = fileLockFor(logDir, baseName);
    this.lastWriteSuccessMillis = System.currentTimeMillis();
    Arrays.fill(timestampCacheMillis, Long.MIN_VALUE);

    writerThread = new Thread(this::writerLoop, "LogWriterThread-" + baseName);
    writerThread.setDaemon(true);
    writerThread.start();
  }

  /**
   * 快速入队日志（非阻塞）。队列达到任一上限时丢弃新日志。
   */
  public void log(String message) {
    enqueue(message, false);
  }

  /**
   * 无损入队（追踪事件行专用）：队列满时阻塞等待写线程腾出空间，不丢弃。
   * <p>
   * 只在写线程确实在推进时等待；写线程连续 {@link #WRITE_STALL_FALLBACK_MS}
   * 没有成功落盘（磁盘满/IO 挂死）则退化为 best-effort 丢弃并告警，避免把
   * 被追踪线程永久卡在日志调用里。写线程自己调用时也不能等待（没有别的
   * 线程替它排空队列），直接按上限入队。
   */
  public void logLossless(String message) {
    enqueue(message, true);
  }

  private void enqueue(String message, boolean lossless) {
    if (!running) {
      return;
    }

    long timestampMillis = System.currentTimeMillis();
    String rawMessage = message == null ? "null" : message;
    long estimatedBytes = estimateQueuedBytes(rawMessage);
    boolean producerCanWait = lossless && Thread.currentThread() != writerThread;

    boolean blocked = false;
    long blockedSnapshot = 0;
    boolean warn = false;
    boolean stalledFallback = false;
    long droppedSnapshot = 0;
    /* 等待和入队必须在同一个临界区里完成：等待中释放过 queueLock，若在重新
     * 进入临界区后再判断容量，中间可能被别的生产者抢走名额，从而误丢一条。 */
    synchronized (queueLock) {
      // close() may have raced with the fast path check.
      if (!running) {
        return;
      }
      if (producerCanWait) {
        long waitStartNanos = 0;
        while (running && !canEnqueueLosslessLocked(estimatedBytes) && !writeStalled()) {
          if (!blocked) {
            blocked = true;
            waitStartNanos = System.nanoTime();
            waitingProducers++;
          }
          try {
            queueLock.wait(LOSSLESS_WAIT_SLICE_MS);
          } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            break;
          }
        }
        if (blocked) {
          waitingProducers--;
          blockedCount++;
          blockedWaitNanos += System.nanoTime() - waitStartNanos;
          blockedSnapshot = blockedCount;
        }
        // close() 已开始：后续记录本来就不会再落盘，不必等也不必入队。
        if (!running) {
          return;
        }
      }

      boolean fits = producerCanWait
          ? canEnqueueLosslessLocked(estimatedBytes)
          : canEnqueueBestEffortLocked(estimatedBytes);
      if (!fits) {
        long pendingDrops = droppedCount - reportedDroppedCount;
        droppedCount++;
        droppedSnapshot = droppedCount;
        // 无损路径走到这里只可能是写线程停摆后的退化丢弃
        stalledFallback = producerCanWait && blocked;
        if (pendingDrops == 0) {
          queueLock.notify();
        }
        long now = System.nanoTime();
        if (lastDropWarningNanos == 0
            || now - lastDropWarningNanos >= DROP_WARNING_INTERVAL_NANOS) {
          lastDropWarningNanos = now;
          warn = true;
        }
      } else {
        logQueue.addLast(new LogRecord(timestampMillis, rawMessage, estimatedBytes));
        bufferedBytes += estimatedBytes;
        bufferedEntryCount++;
        if (logQueue.size() >= MAX_BUFFER_SIZE) {
          queueLock.notify();
        }
      }
    }
    if (blocked) {
      long now = System.nanoTime();
      if (lastBlockWarningNanos == 0
          || now - lastBlockWarningNanos >= DROP_WARNING_INTERVAL_NANOS) {
        lastBlockWarningNanos = now;
        reportBlockWarning(blockedSnapshot);
      }
    }
    if (warn) {
      reportDropWarning(droppedSnapshot, stalledFallback);
    }
  }

  private boolean canEnqueueBestEffortLocked(long estimatedBytes) {
    return bufferedEntryCount < MAX_QUEUE_ENTRIES
        && estimatedBytes <= MAX_QUEUE_BYTES
        && bufferedBytes <= MAX_QUEUE_BYTES - estimatedBytes;
  }

  private boolean canEnqueueLosslessLocked(long estimatedBytes) {
    if (bufferedEntryCount >= MAX_QUEUE_ENTRIES) {
      return false;
    }
    if (estimatedBytes > MAX_QUEUE_BYTES) {
      // 单条就超过字节上限：只能独占队列，否则永远等不到空间。
      return bufferedEntryCount == 0;
    }
    return bufferedBytes <= MAX_QUEUE_BYTES - estimatedBytes;
  }

  private boolean writeStalled() {
    return System.currentTimeMillis() - lastWriteSuccessMillis >= WRITE_STALL_FALLBACK_MS;
  }

  /** 本 logger 因队列上限丢弃的条数（best-effort 路径 + 写线程停摆后的退化丢弃） */
  public long getDroppedCount() {
    synchronized (queueLock) {
      return droppedCount;
    }
  }

  /** 无损入队被迫等待的次数（>0 说明追踪期间写线程曾经跟不上） */
  public long getBlockedCount() {
    synchronized (queueLock) {
      return blockedCount;
    }
  }

  /** 无损入队累计等待时长（毫秒） */
  public long getBlockedWaitMillis() {
    synchronized (queueLock) {
      return blockedWaitNanos / 1_000_000L;
    }
  }

  /** 当前排队中的记录数（不含写线程手上正在写的一批） */
  public int getPendingEntryCount() {
    synchronized (queueLock) {
      return bufferedEntryCount;
    }
  }

  /**
   * 一次取全队列统计快照，顺序：
   * {blockedCount, blockedWaitMillis, droppedCount, pendingEntries}
   */
  public long[] getQueueStats() {
    synchronized (queueLock) {
      return new long[]{
          blockedCount,
          blockedWaitNanos / 1_000_000L,
          droppedCount,
          bufferedEntryCount
      };
    }
  }


  /**
   * 唤醒写线程。保持异步语义，不等待写线程完成。
   */
  public void flush() {
    synchronized (queueLock) {
      queueLock.notify();
    }
  }

  /**
   * 等待当前队列（含写线程手上的一批）全部落盘，最多等 timeoutMs。
   * 给 RPC 的 flush_log 用：调用方随后 pull 文件时不会少尾巴。
   *
   * @return true = 队列已排空；false = 超时/logger 已关闭
   */
  public boolean flushAndWait(long timeoutMs) {
    if (Thread.currentThread() == writerThread) {
      // 写线程自己等自己会死锁；调用方本来也不该从写线程发起 flush。
      return false;
    }
    long deadline = System.currentTimeMillis() + Math.max(0L, timeoutMs);
    synchronized (queueLock) {
      queueLock.notifyAll();
      boolean counted = false;
      try {
        while (running && bufferedEntryCount > 0) {
          if (!counted) {
            counted = true;
            flushWaiters++;
          }
          long remain = deadline - System.currentTimeMillis();
          if (remain <= 0) {
            return false;
          }
          try {
            queueLock.wait(Math.min(remain, 100L));
          } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
          }
        }
        return bufferedEntryCount == 0;
      } finally {
        if (counted) {
          flushWaiters--;
        }
      }
    }
  }

  /**
   * 安全关闭：停止接收新日志，并等待缓冲写完。主等待 5 秒，writer 观察到过期
   * deadline 后丢弃剩余记录退出；这里再给 1 秒宽限让手上那个批次收尾（总上限
   * 约 6 秒），使 close() 返回时 writer 一般已经停止，调用方随后删除/重开同名
   * 文件不会与它抢文件名。仍存活只告警，语义保持 best-effort。
   */
  public void close() {
    synchronized (queueLock) {
      running = false;
      closeDeadlineMillis = System.currentTimeMillis() + CLOSE_TIMEOUT_MS;
      queueLock.notifyAll();
    }
    Thread thread = writerThread;
    if (thread != null && thread != Thread.currentThread() && thread.isAlive()) {
      try {
        thread.join(CLOSE_TIMEOUT_MS);
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
      }
      if (thread.isAlive()) {
        // writer 已经等满预算：它进入下一轮循环就会看到过期 deadline 并退出，
        // 再等等它把手上那个批次收尾，避免 close() 返回后它还在新建文件。
        try {
          thread.join(CLOSE_GRACE_MS);
        } catch (InterruptedException e) {
          Thread.currentThread().interrupt();
        }
      }
      if (thread.isAlive()) {
        reportLogcatWarning("Timed out waiting for logger writer thread to stop");
      }
    }
  }

  /**
   * 供重配置调用方判断 close() 是否已经真正完成。
   */
  public boolean isClosed() {
    return closed;
  }

  private void writerLoop() {
    SimpleDateFormat dateFormat = new SimpleDateFormat(DATE_PATTERN, Locale.getDefault());
    SimpleDateFormat timestampFormat = new SimpleDateFormat(TIMESTAMP_PATTERN, Locale.getDefault());
    ArrayList<LogRecord> pending = new ArrayList<>(MAX_DRAIN_BATCH);
    String pendingSummary = null;
    long pendingSummaryCount = 0;
    long retryDelay = 0;
    boolean traceMarked = false;
    try {
      ThreadConfig.notTraceMe();
      traceMarked = true;
      writeStartupMarker(dateFormat, timestampFormat);
      while (true) {
        if (closeDeadlineExceeded()) {
          // close() 已经等满预算：调用方（如 LogTest 的 cleanupLogFiles）可能已开始
          // 删除/轮转同名文件，继续写会与它抢文件名并留下残留（实测全量矩阵负载下
          // close 超时后 writer 仍新建文件，下次运行统计到残留 ⇒ 20 变 12/28 抖动）。
          discardRetained(pending);
          break;
        }
        if (pending.isEmpty() && pendingSummary == null) {
          synchronized (queueLock) {
            while (logQueue.isEmpty() && running) {
              try {
                queueLock.wait(FLUSH_INTERVAL_MS);
              } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                running = false;
                if (closeDeadlineMillis == 0) {
                  closeDeadlineMillis = System.currentTimeMillis() + CLOSE_TIMEOUT_MS;
                }
                break;
              }
            }

            long pendingDrops = droppedCount - reportedDroppedCount;
            if (pendingDrops > 0) {
              pendingSummaryCount = pendingDrops;
              pendingSummary = "BufferedDailyRollingLogger dropped " + pendingDrops
                  + " log message(s) because the queue limit was reached";
            }
            int drainCount = Math.min(logQueue.size(), MAX_DRAIN_BATCH);
            for (int i = 0; i < drainCount; i++) {
              pending.add(logQueue.removeFirst());
            }
          }
        }

        if (!pending.isEmpty() || pendingSummary != null) {
          WriteResult result = writeBatchToDisk(
              pendingSummary, pending, dateFormat, timestampFormat);
          if (result.summaryWritten) {
            synchronized (queueLock) {
              reportedDroppedCount += pendingSummaryCount;
              if (reportedDroppedCount > droppedCount) {
                reportedDroppedCount = droppedCount;
              }
            }
            pendingSummary = null;
            pendingSummaryCount = 0;
          }
          if (result.success && !pending.isEmpty()) {
            releaseWrittenRecords(pending, pending.size());
          }
          if (result.success) {
            retryDelay = 0;
            continue;
          }
          if (closeDeadlineExceeded()) {
            discardRetained(pending);
            break;
          }
          retryDelay = retryDelay == 0
              ? WRITE_RETRY_INITIAL_MS
              : Math.min(WRITE_RETRY_MAX_MS, retryDelay * 2);
          sleepBeforeRetry(retryDelay);
          continue;
        }

        synchronized (queueLock) {
          if (!running && logQueue.isEmpty()) {
            break;
          }
        }
      }
    } catch (Exception e) {
      reportLogcatError("Unexpected writer error", e);
      synchronized (queueLock) {
        running = false;
        if (closeDeadlineMillis == 0) {
          closeDeadlineMillis = System.currentTimeMillis() + CLOSE_TIMEOUT_MS;
        }
        queueLock.notifyAll();
      }
    } finally {
      synchronized (queueLock) {
        running = false;
        // 无损入队的生产者可能在等空闲名额；写线程退出要立刻放它们走。
        queueLock.notifyAll();
      }
      discardRetained(pending);
      synchronized (fileLock) {
        closeOutputLocked();
        currentFile = null;
        currentDateStr = null;
        currentFileBytes = 0;
      }
      closed = true;
      if (traceMarked) {
        try {
          ThreadConfig.notifyLeave();
        } catch (Exception e) {
          reportLogcatError("Failed to leave logger trace exclusion", e);
        }
      }
    }
  }

  private WriteResult writeBatchToDisk(String summary,
      ArrayList<LogRecord> batch, SimpleDateFormat dateFormat, SimpleDateFormat timestampFormat) {
    boolean summaryWritten = summary == null;
    Exception failure = null;
    synchronized (fileLock) {
      try {
        if (summary != null) {
          writeLine(System.currentTimeMillis(), summary, true, dateFormat, timestampFormat);
          summaryWritten = true;
        }
        String checkedDate = null;
        for (LogRecord record : batch) {
          String date = cachedDate(dateFormat, record.timestampMillis);
          if (!date.equals(checkedDate)) {
            ensureOutputForDate(date);
            checkedDate = date;
          }
          writeLineOnCurrentFile(record.timestampMillis, record.message, true,
              date, timestampFormat);
        }
        if (output == null) {
          throw new IOException("logger output is not open");
        }
        output.flush();
        lastWriteSuccessMillis = System.currentTimeMillis();
      } catch (Exception e) {
        failure = e;
        invalidateOutputLocked();
      }
    }
    if (failure != null) {
      reportWriteError(failure);
      // BufferedOutputStream may have accepted bytes without flushing them to
      // the file. Retain the whole batch and retry from the beginning. This
      // can duplicate a prefix if the underlying write failed after a partial
      // flush, but avoids falsely releasing records that were never durable.
      return new WriteResult(false, false);
    }
    return new WriteResult(true, summaryWritten);
  }

  private void writeStartupMarker(SimpleDateFormat dateFormat, SimpleDateFormat timestampFormat) {
    long now = System.currentTimeMillis();
    String date = cachedDate(dateFormat, now);
    String marker = "=== 日志启动时间: " + date + " "
        + cachedTimestamp(timestampFormat, now)
        + " 进程PID: " + Process.myPid() + " ===";
    Exception failure = null;
    synchronized (fileLock) {
      try {
        ensureOutputForDate(date);
        writeLineOnCurrentFile(now, marker, false, date, timestampFormat);
        output.flush();
        lastWriteSuccessMillis = System.currentTimeMillis();
      } catch (Exception e) {
        failure = e;
        invalidateOutputLocked();
      }
    }
    if (failure != null) {
      reportWriteError(failure);
    }
  }

  private void writeLine(long timestampMillis, String message, boolean addTimestamp,
      SimpleDateFormat dateFormat, SimpleDateFormat timestampFormat) throws IOException {
    String date = cachedDate(dateFormat, timestampMillis);
    ensureOutputForDate(date);
    writeLineOnCurrentFile(timestampMillis, message, addTimestamp, date, timestampFormat);
  }

  private void writeLineOnCurrentFile(long timestampMillis, String message, boolean addTimestamp,
      String date, SimpleDateFormat timestampFormat) throws IOException {
    if (currentFile == null || output == null || !date.equals(currentDateStr)) {
      throw new IOException("logger output is not open for date " + date);
    }
    byte[] prefix = addTimestamp
        ? cachedTimestampPrefix(timestampFormat, timestampMillis)
        : null;
    byte[] messageBytes = message.getBytes(StandardCharsets.UTF_8);
    int prefixLength = prefix == null ? 0 : prefix.length;
    int lineLength = prefixLength + messageBytes.length + 1;
    if (lineBuffer.length < lineLength) {
      lineBuffer = new byte[Math.max(lineLength, lineBuffer.length * 2)];
    }
    if (prefixLength > 0) {
      System.arraycopy(prefix, 0, lineBuffer, 0, prefixLength);
    }
    System.arraycopy(messageBytes, 0, lineBuffer, prefixLength, messageBytes.length);
    lineBuffer[prefixLength + messageBytes.length] = '\n';
    if (needsRollover(lineLength)) {
      rollOverSameDay();
    }
    output.write(lineBuffer, 0, lineLength);
    currentFileBytes += lineLength;
  }

  /**
   * 时间戳前缀（`[HH:mm:ss.SSS] `）的字节缓存。与 {@link #cachedTimestamp}
   * 共用环形槽：命中时连 getBytes 都省掉，只做一次 arraycopy。
   */
  private byte[] cachedTimestampPrefix(SimpleDateFormat timestampFormat, long timestampMillis) {
    for (int i = 0; i < TIMESTAMP_CACHE_SIZE; i++) {
      if (timestampCacheMillis[i] == timestampMillis) {
        byte[] prefix = timestampCachePrefixes[i];
        if (prefix != null) {
          return prefix;
        }
        prefix = ("[" + timestampCacheStrings[i] + "] ").getBytes(StandardCharsets.US_ASCII);
        timestampCachePrefixes[i] = prefix;
        return prefix;
      }
    }
    String formatted = timestampFormat.format(new Date(timestampMillis));
    byte[] prefix = ("[" + formatted + "] ").getBytes(StandardCharsets.US_ASCII);
    int index = timestampCacheCursor;
    timestampCacheMillis[index] = timestampMillis;
    timestampCacheStrings[index] = formatted;
    timestampCachePrefixes[index] = prefix;
    timestampCacheCursor = (index + 1) % TIMESTAMP_CACHE_SIZE;
    return prefix;
  }

  /**
   * 时间戳格式化缓存：追踪洪峰下同一毫秒/相邻几毫秒会有成百上千行，逐行
   * SimpleDateFormat.format 是写线程的主要 CPU 开销。环形槽覆盖并发生产者
   * 交错出的几个毫秒值，命中时零格式化。
   */
  private String cachedTimestamp(SimpleDateFormat timestampFormat, long timestampMillis) {
    for (int i = 0; i < TIMESTAMP_CACHE_SIZE; i++) {
      if (timestampCacheMillis[i] == timestampMillis) {
        return timestampCacheStrings[i];
      }
    }
    String formatted = timestampFormat.format(new Date(timestampMillis));
    int index = timestampCacheCursor;
    timestampCacheMillis[index] = timestampMillis;
    timestampCacheStrings[index] = formatted;
    // 同一个槽可能刚被 cachedTimestampPrefix 写入过别的毫秒值；这里必须作废，
    // 否则后续按新毫秒查前缀会拿到上一任的字节。
    timestampCachePrefixes[index] = null;
    timestampCacheCursor = (index + 1) % TIMESTAMP_CACHE_SIZE;
    return formatted;
  }

  /**
   * 日期串缓存：按"本地日"做 key，跨天/时区偏移变化才真正 format。
   * 队列里只有极少数记录会跨日，逐行 format 日期纯属浪费。
   */
  private String cachedDate(SimpleDateFormat dateFormat, long timestampMillis) {
    long dayKey = (timestampMillis + timeZone.getOffset(timestampMillis)) / MILLIS_PER_DAY;
    if (dayKey == lastDateKey && lastDateString != null) {
      return lastDateString;
    }
    String formatted = dateFormat.format(new Date(timestampMillis));
    lastDateKey = dayKey;
    lastDateString = formatted;
    return formatted;
  }

  private boolean needsRollover(int bytesLength) {
    return maxFileSize < 0
        || currentFileBytes > maxFileSize
        || bytesLength > maxFileSize - currentFileBytes;
  }

  private void ensureOutputForDate(String date) throws IOException {
    boolean dateChanged = currentFile == null || !date.equals(currentDateStr);
    boolean reopen = dateChanged || fos == null || output == null;
    if (!reopen) {
      if (!currentFile.exists()) {
        reopen = true;
      } else {
        long actualLength = currentFile.length();
        if (actualLength < currentFileBytes || activeFileIdentityChanged()) {
          reopen = true;
        } else {
          currentFileBytes = actualLength;
        }
      }
    }
    if (!reopen) {
      return;
    }

    File target = dateChanged
        ? new File(logDir, baseName + "_" + date + ".log")
        : currentFile;
    if (dateChanged) {
      nextRollIndex = 1;
    }
    openOutput(target, date, true);
  }

  private void openOutput(File target, String date, boolean append) throws IOException {
    ensureLogDirectory();
    FileOutputStream newFos = null;
    BufferedOutputStream newOutput = null;
    try {
      newFos = new FileOutputStream(target, append);
      newOutput = new BufferedOutputStream(newFos, OUTPUT_BUFFER_SIZE);
      long existingLength = target.length();
      closeOutputLocked();
      currentFile = target;
      currentDateStr = date;
      currentFileBytes = existingLength;
      fos = newFos;
      output = newOutput;
    } catch (Exception e) {
      if (newFos != null) {
        try {
          newFos.close();
        } catch (IOException ignored) {
        }
      }
      throw e instanceof IOException ? (IOException) e : new IOException(e);
    }
  }

  private void rollOverSameDay() throws IOException {
    if (currentDateStr == null) {
      throw new IOException("logger date is not initialized");
    }
    ensureLogDirectory();
    File candidate;
    int candidateIndex;
    while (true) {
      candidateIndex = nextRollIndex++;
      candidate = new File(logDir,
          baseName + "_" + currentDateStr + "_" + candidateIndex + ".log");
      if (candidate.createNewFile()) {
        break;
      }
    }

    FileOutputStream newFos = null;
    BufferedOutputStream newOutput = null;
    try {
      newFos = new FileOutputStream(candidate, false);
      newOutput = new BufferedOutputStream(newFos, OUTPUT_BUFFER_SIZE);
      closeOutputLocked();
      currentFile = candidate;
      currentFileBytes = 0;
      fos = newFos;
      output = newOutput;
    } catch (Exception e) {
      if (newFos != null) {
        try {
          newFos.close();
        } catch (IOException ignored) {
        }
      }
      candidate.delete();
      throw e instanceof IOException ? (IOException) e : new IOException(e);
    }
  }

  private void ensureLogDirectory() throws IOException {
    if (!logDir.exists() && !logDir.mkdirs() && !logDir.isDirectory()) {
      throw new IOException("Unable to create log directory: " + logDir);
    }
    if (!logDir.isDirectory()) {
      throw new IOException("Log path is not a directory: " + logDir);
    }
  }

  private void invalidateOutputLocked() {
    FileOutputStream oldFos = fos;
    output = null;
    fos = null;
    // Do not close the BufferedOutputStream here: close() would flush a failed
    // buffer and could duplicate records when the pending batch is retried.
    if (oldFos != null) {
      try {
        oldFos.close();
      } catch (IOException ignored) {
      }
    }
  }

  private void closeOutputLocked() {
    BufferedOutputStream oldOutput = output;
    FileOutputStream oldFos = fos;
    output = null;
    fos = null;
    if (oldOutput != null) {
      try {
        oldOutput.close();
      } catch (IOException ignored) {
        // The wrapper normally closes the fd; still try the raw stream below.
      }
    }
    if (oldFos != null) {
      try {
        oldFos.close();
      } catch (IOException ignored) {
      }
    }
  }

  private boolean activeFileIdentityChanged() {
    if (fos == null || currentFile == null) {
      return false;
    }
    try {
      StructStat fdStat = Os.fstat(fos.getFD());
      StructStat pathStat = Os.stat(currentFile.getPath());
      return fdStat.st_dev != pathStat.st_dev || fdStat.st_ino != pathStat.st_ino;
    } catch (Exception e) {
      return !currentFile.exists();
    }
  }

  private void releaseWrittenRecords(ArrayList<LogRecord> pending, int count) {
    if (count <= 0) {
      return;
    }
    synchronized (queueLock) {
      for (int i = 0; i < count; i++) {
        releaseRecordLocked(pending.get(i));
      }
      // 无损入队（trace 路径）的生产者/排空等待者在等这些名额，写完一批就唤醒它们。
      if (waitingProducers > 0 || flushWaiters > 0) {
        queueLock.notifyAll();
      }
    }
    pending.subList(0, count).clear();
  }

  private void discardRetained(ArrayList<LogRecord> pending) {
    int discarded = pending.size();
    synchronized (queueLock) {
      for (LogRecord record : pending) {
        releaseRecordLocked(record);
      }
      pending.clear();
      while (!logQueue.isEmpty()) {
        releaseRecordLocked(logQueue.removeFirst());
        discarded++;
      }
    }
    if (discarded > 0) {
      synchronized (queueLock) {
        ioDroppedCount += discarded;
      }
      reportWriteError(new IOException("Discarded " + discarded
          + " retained log record(s) after write failure"));
    }
  }

  private void releaseRecordLocked(LogRecord record) {
    bufferedBytes -= record.estimatedBytes;
    bufferedEntryCount--;
    if (bufferedBytes < 0) {
      bufferedBytes = 0;
    }
    if (bufferedEntryCount < 0) {
      bufferedEntryCount = 0;
    }
  }

  private boolean closeDeadlineExceeded() {
    long deadline = closeDeadlineMillis;
    return !running && deadline > 0 && System.currentTimeMillis() >= deadline;
  }

  private void sleepBeforeRetry(long delayMillis) {
    try {
      Thread.sleep(delayMillis);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
      synchronized (queueLock) {
        running = false;
        if (closeDeadlineMillis == 0) {
          closeDeadlineMillis = System.currentTimeMillis() + CLOSE_TIMEOUT_MS;
        }
        queueLock.notifyAll();
      }
    }
  }

  private void reportWriteError(Exception error) {
    long now = System.nanoTime();
    if (lastWriteErrorNanos == 0
        || now - lastWriteErrorNanos >= WRITE_ERROR_INTERVAL_NANOS) {
      lastWriteErrorNanos = now;
      reportLogcatError("Failed to write log batch; retrying or dropping after close timeout", error);
    }
  }

  private void reportDropWarning(long droppedSnapshot, boolean stalledFallback) {
    if (stalledFallback) {
      reportLogcatWarning("Log writer stalled (no successful write for "
          + (WRITE_STALL_FALLBACK_MS / 1000) + "s); dropping trace message instead of"
          + " blocking the traced thread (droppedCount=" + droppedSnapshot + ")");
    } else {
      reportLogcatWarning("Log queue full; dropping messages (droppedCount="
          + droppedSnapshot + ")");
    }
  }

  private void reportBlockWarning(long blockedSnapshot) {
    reportLogcatWarning("Log queue full; blocking trace log producer until the writer"
        + " catches up (blockedCount=" + blockedSnapshot + ")");
  }

  /**
   * LogH redirects Logcat into appLogger. Never feed this logger's own
   * diagnostics back into that queue, especially while it is full.
   */
  private static void reportLogcatWarning(String message) {
    Albatross.log(message);
  }

  private static void reportLogcatError(String message, Throwable error) {
    Albatross.log(message,error);
  }

  private static long estimateQueuedBytes(String message) {
    // Character count is an intentionally cheap O(1) estimate. The entry
    // limit is the hard bound; this value only provides a coarse guard.
    return message.length();
  }

  private static Object fileLockFor(File dir, String baseName) {
    String path;
    try {
      path = dir.getCanonicalPath();
    } catch (IOException e) {
      path = dir.getAbsolutePath();
    }
    String key = path + "\n" + String.valueOf(baseName);
    return FILE_LOCKS.computeIfAbsent(key, ignored -> new Object());
  }

  private static final class WriteResult {
    private final boolean success;
    private final boolean summaryWritten;

    private WriteResult(boolean success, boolean summaryWritten) {
      this.success = success;
      this.summaryWritten = summaryWritten;
    }
  }

  private static final class LogRecord {
    private final long timestampMillis;
    private final String message;
    private final long estimatedBytes;

    private LogRecord(long timestampMillis, String message, long estimatedBytes) {
      this.timestampMillis = timestampMillis;
      this.message = message;
      this.estimatedBytes = estimatedBytes;
    }
  }

  public static int cleanupLogFiles(File dir, String baseName) {
    if (dir == null) {
      return 0;
    }
    Object fileLock = fileLockFor(dir, baseName);
    synchronized (fileLock) {
      File[] files = dir.listFiles((d, name) -> name.startsWith(String.valueOf(baseName) + "_"));
      if (files == null) {
        return 0;
      }
      int deletedCount = 0;
      for (File file : files) {
        if (file.delete()) {
          deletedCount++;
        }
      }
      return deletedCount;
    }
  }
}

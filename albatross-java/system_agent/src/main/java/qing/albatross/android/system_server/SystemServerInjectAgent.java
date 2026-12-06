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
package qing.albatross.android.system_server;

import static android.os.Process.SYSTEM_UID;
import static qing.albatross.agent.Const.DEX_LOAD_FAIL;
import static qing.albatross.agent.Const.FLAG_LOG;

import android.annotation.SuppressLint;
import android.app.ActivityManager;
import android.app.AppOpsManager;
import android.app.Application;
import android.content.ComponentName;
import android.content.Context;
import android.content.ContextWrapper;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.os.Build;
import android.os.IInterface;
import android.os.UserHandle;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import qing.albatross.agent.AlbatrossPlugin;
import qing.albatross.agent.DynamicPluginManager;
import qing.albatross.agent.InjectAgentBase;
import qing.albatross.agent.PluginMessage;
import qing.albatross.android.system_server.hook.SettingsProviderH;
import qing.albatross.annotation.MethodBackup;
import qing.albatross.annotation.StaticMethodBackup;
import qing.albatross.annotation.TargetClass;
import qing.albatross.common.AppMetaInfo;
import qing.albatross.common.ThreadConfig;
import qing.albatross.core.Albatross;
import qing.albatross.exception.AlbatrossErr;
import qing.albatross.server.JsonFormatter;
import qing.albatross.server.UnixRpcServer;


public class SystemServerInjectAgent extends InjectAgentBase implements SystemServerApi {

  /**
   * system_server agent behavior generation: the CLI/Python client compares it with the
   * version of the agent that is already running inside system_server, and only restarts
   * system_server when the running one is older.
   *
   * <p>Bump it for anything observable from system_server (RPC add/remove/change, init flow,
   * hook/intercept semantics). Do not bump it for comments, log text or internal refactors --
   * every bump costs one system_server soft restart.
   *
   * <p>The version lives only in {@link #AGENT_VERSION_TAG} ("albatross-system-agent-vN");
   * {@link #AGENT_VERSION} is parsed from it, so the two can never drift. The tag is plain
   * ASCII and clients scan it straight out of the dex bytes (no dexdump, no sidecar file).
   *
   * <p>v7: {@link #setIntercept(int, String)} changed from void to a boolean receipt --
   * whether arming actually took effect; the root service uses it to tell success, older
   * agents cannot surface an agent-side refusal.
   *
   * <p>v8: {@code loadLibrary} returns early when core {@link Albatross#loadLibrary(String, int)}
   * fails instead of calling {@code createServer} (the old order set the native "initialized"
   * marker first; after an init failure the process would refuse re-init forever and could
   * only be recovered by restarting system_server).
   *
   * <p>v10: {@code DynamicPluginManager} supports multiple plugin entries per dex -- unload
   * collects every entry for the exact dex path, calls back in reverse order and catches
   * per entry; legacy mode reuses one DexClassLoader per dex. (v9 was never shipped: the
   * DPM change landed directly in v10.)
   * <p>v11: {@link ActivityManagerServiceH} adds the 2-arg
   * {@code attachApplicationLocked(IApplicationThread, int)} hook for Android 8.0/8.1
   * (API &lt;= 27), fixing launch injection and process-name filtering on Android 8.x.
   */
  public static final String AGENT_VERSION_TAG = "albatross-system-agent-v11";

  public static final int AGENT_VERSION = parseAgentVersion(AGENT_VERSION_TAG);

  private static int parseAgentVersion(String tag) {
    int start = tag.lastIndexOf("-v");
    if (start < 0)
      throw new IllegalStateException("bad agent version tag: " + tag);
    return Integer.parseInt(tag.substring(start + 2));
  }

  public static final String NO_FILTER = ":A";
  public static final String SPLIT = ":";

  static Map<Integer, String> interceptApps = new HashMap<>();

  static Map<Integer, String> watchApps = new HashMap<>();
  static boolean interceptAll = false;

  public static String shouldInterceptUid(int callingUid) {
    if (interceptAll)
      return NO_FILTER;
    return interceptApps.get(callingUid);
  }


  public static boolean shouldWatch(int callingUid) {
    return watchApps.containsKey(callingUid);
  }

  @Override
  public byte clearUid(int uid) {
    byte result = 0;
    if (watchApps.remove(uid) != null) {
      result += 1;
    }
    if (interceptApps.remove(uid) != null) {
      result += 1;
    }
    LaunchFilter.removeUid(uid);
    if (SettingsProviderH.android_id_maps.remove(uid) != null) {
      result += 1;
    }
    return result;
  }


  @TargetClass(className = "dalvik.system.VMRuntime")
  static class VMRuntimeH {

    @StaticMethodBackup
    static native Object getRuntime();

    @MethodBackup
    static native void requestConcurrentGC(Object thiz);

  }

  @Override
  public void stabilityTest(int count) {
    Thread t = new Thread("test:" + count) {
      @Override
      public void run() {
        for (int j = 0; j < count; j++) {
          ArrayList<String> s = new ArrayList<>();
          for (int i = 0; i < 1024; i++) {
            s = new ArrayList<>();
            s.add(i + "demo");
          }
          String h = "hash:" + s.hashCode() + ":" + s.size();
          try {
            Albatross.hookClass(VMRuntimeH.class);
            VMRuntimeH.requestConcurrentGC(VMRuntimeH.getRuntime());
          } catch (AlbatrossErr e) {
            Albatross.log("vm", e);
          }
          System.gc();
          collectData("test:" + j + " " + h);
          try {
            Thread.sleep(100);
          } catch (InterruptedException e) {
          }
          if ((j & 7) == 0) {
            Albatross.log("gc:" + j, new Exception(ThreadConfig.myId()));
          } else {
            PluginMessage.log("gc test:" + j);
          }
        }
        collectData("finished test:" + count);
      }
    };
    t.start();
  }

  public String launcherApp;
  public static final String STRING_SUCCESS = "success";
  Application context;
  Context contextImpl;
  ActivityManager activityManager;

  @Override
  protected Class<?> getApi() {
    return SystemServerApi.class;
  }

  static class SingletonHolder {
    @SuppressLint("StaticFieldLeak")
    static SystemServerInjectAgent instance = new SystemServerInjectAgent();
  }


  public static SystemServerInjectAgent v() {
    return SingletonHolder.instance;
  }

  private SystemServerInjectAgent() {
  }

  public static boolean loadLibrary(String libpath, int loadFlags, String p1, int p2) {
    try {
      if (!Albatross.loadLibrary(libpath, loadFlags & 0xffff)) {
        /* 核心 init 失败就别再 createServer：默认 unix server 一旦建出来，native 侧
         * server->userData 就被置上，之后每次 load_dex 都被 refuse-re-init 拒绝，
         * Java API 永远补不回来 —— 只能重启 system_server。 */
        Albatross.log("SystemServerInjectAgent.loadLibrary: Albatross core init failed; "
            + "skip createServer to avoid a half-initialized agent (restart system_server to retry)");
        return false;
      }
      Albatross.initRpcClass(UnixRpcServer.class);
      SystemServerInjectAgent server = SystemServerInjectAgent.v();
      UnixRpcServer unixRpcServer = server.createServer(p1, true);
      AppMetaInfo.versionCode = Build.VERSION.SDK_INT;
      AppMetaInfo.packageName = "system_server";
      if (unixRpcServer != null) {
        server.context = Albatross.currentApplication();
        if ((loadFlags & FLAG_LOG) != 0) {
          try {
            PluginMessage.setMessageSender(server);
          } catch (Exception e) {
            throw new RuntimeException(e);
          }
        } else {
          PluginMessage.registerPluginMethod();
        }
        if ((p2 & 1) != 0) {
          if (!server.init()) {
            /* 半初始化：RPC 端点已建（native userData 已置上），但系统钩子没装上。
             * 这个进程之后只能重启 system_server 才能重新加载 agent。 */
            Albatross.log("SystemServerInjectAgent.loadLibrary: server.init() returned false; "
                + "agent left half-initialized (unix endpoint up, system hooks missing)");
            return false;
          }
          if ((p2 & 2) != 0)
            server.initIntercept();
          return server.isInit;
        }
        return true;
      }
      return false;
    } catch (Exception e) {
      return false;
    }
  }


  @SuppressLint("MissingPermission")
  @Override
  public boolean setTopApp(String pkgName) {
    List<ActivityManager.RunningTaskInfo> runningTaskInfos = activityManager.getRunningTasks(100);

    for (ActivityManager.RunningTaskInfo taskInfo : runningTaskInfos) {
      //找到本应用的 task，并将它切换到前台
      ComponentName topActivity = taskInfo.topActivity;
      if (topActivity == null)
        continue;
      if (pkgName.equals(topActivity.getPackageName())) {
        activityManager.moveTaskToFront(taskInfo.id, 0);
        return true;
      }
    }
    return false;
  }

  @Override
  public boolean setInterceptAll(boolean intercept) {
    boolean old = interceptAll;
    interceptAll = intercept;
    return old;
  }

  boolean isInit = false;


  @Override
  public String getFrontActivity() {
    ComponentName componentName = getFrontActivityComponent();
    if (componentName == null)
      return null;
    Object[] result = new Object[]{componentName.getPackageName(), componentName.getClassName(), getAppProcessList()};
    return JsonFormatter.fmt(result);
  }

  @Override
  public String getFrontActivityQuick() {
    ComponentName componentName = getFrontActivityComponent();
    return JsonFormatter.fmt(new Object[]{componentName.getPackageName(), componentName.getClassName()});
  }

  @Override
  public void setAppAndroidId(int uid, String android_id) throws AlbatrossErr {
  }


  @Override
  public native byte launchProcess(int uid, int pid, String pkg, String processName, String data);


  public void notifyProcessLaunch(int uid, int pid, String pkg, String processName, String data) {
    byte ret = launchProcess(uid, pid, pkg, processName, data);
    if (ret == -1) {
      removeIntercept(uid, pkg);
    }
  }


  @Override
  public String getTargetProcess(String pkgName) {
    ComponentName topActivity = getFrontActivityComponent();
    if (topActivity == null)
      return null;
    StringBuilder builder = new StringBuilder();
    builder.append(topActivity.getPackageName()).append(",").append(topActivity.getClassName());
    builder.append("|");
    List<ActivityManager.RunningAppProcessInfo> appProcessInfos = activityManager.getRunningAppProcesses();
    for (ActivityManager.RunningAppProcessInfo info : appProcessInfos) {
      for (String pkg : info.pkgList) {
        if (pkg.equals(pkgName)) {
          builder.append(info.pid + ":" + info.importance + ":" + info.processName);
          ComponentName componentName = info.importanceReasonComponent;
          if (componentName != null) {
            builder.append(":" + componentName.getPackageName() + "/" + componentName.getClassName());
          }
          builder.append("&");
          break;
        }
      }
    }
    return builder.toString();
  }

  public ComponentName getFrontActivityComponent() {
    List<ActivityManager.RunningTaskInfo> runningTaskInfos = activityManager.getRunningTasks(1);
    if (runningTaskInfos.isEmpty())
      return null;
    ActivityManager.RunningTaskInfo taskInfo = runningTaskInfos.get(0);
    return taskInfo.topActivity;
  }


  @Override
  public String getTopActivity(boolean isDetail) {
    ComponentName topActivity = getFrontActivityComponent();
    if (topActivity == null)
      return null;
    StringBuilder builder = new StringBuilder();
    builder.append(topActivity.getPackageName()).append(",").append(topActivity.getClassName());
    try {
      if (isDetail) {
        builder.append("|");
        List<ActivityManager.RunningAppProcessInfo> appProcessInfos = activityManager.getRunningAppProcesses();
        for (ActivityManager.RunningAppProcessInfo info : appProcessInfos) {
          for (String pkg : info.pkgList) {
            if (pkg.equals(topActivity.getPackageName())) {
              builder.append(info.pid + ":" + info.importance + ":" + info.processName);
              builder.append("&");
              break;
            }
          }
        }
      }
    } catch (Exception e) {
      Albatross.log("getTopActivity", e);
    }
    return builder.toString();
  }

  @Override
  public String getLaunchPackage() {
    if (launcherApp != null)
      return launcherApp;
    try {
      Intent intent = new Intent(Intent.ACTION_MAIN);
      intent.addCategory(Intent.CATEGORY_HOME);
      /* resolveActivity 走「首选 home」；只查 category（没有 ACTION_MAIN）在部分 ROM 上返回空 */
      ResolveInfo info = context.getPackageManager()
          .resolveActivity(intent, PackageManager.MATCH_DEFAULT_ONLY);
      if (info != null && info.activityInfo != null)
        launcherApp = info.activityInfo.packageName;
      if (launcherApp != null)
        return launcherApp;
      List<ResolveInfo> resolveInfos = context.getPackageManager().queryIntentActivities(intent, 0);
      if (resolveInfos.isEmpty())
        return "";
      launcherApp = resolveInfos.get(0).activityInfo.packageName;
      return launcherApp;
    } catch (Throwable e) {
      Albatross.log("getLaunchPackage", e);
      return "";
    }
  }


  @Override
  public String getAllProcesses() {
    Object[][] result = getAppProcessList();
    return JsonFormatter.fmt(result);
  }

  private Object[][] getAppProcessList() {
    List<ActivityManager.RunningAppProcessInfo> processes = activityManager.getRunningAppProcesses();
    Object[][] result = new Object[processes.size()][];
    for (int i = 0; i < processes.size(); i++) {
      ActivityManager.RunningAppProcessInfo process = processes.get(i);
      result[i] = new Object[]{process.pid, process.uid, process.importance, process.processName, process.pkgList};
    }
    return result;
  }

  @Override
  public String startActivity(String pkgName, String activity, int uid) {
    UserHandle user;
    Context ctx;
    PackageManager pm;
    if (uid != 0) {
      user = UserHandleH.of(uid);
      ctx = ContextImplH.createPackageContextAsUser(contextImpl, pkgName, 0, user);
      pm = ctx.getPackageManager();
    } else {
      user = null;
      pm = context.getPackageManager();
      ctx = context;
    }
    Intent intent = pm.getLaunchIntentForPackage(pkgName);
    if (intent == null) {
      intent = pm.getLeanbackLaunchIntentForPackage(pkgName);
    }
    if (intent == null) {
      if (activity == null)
        return "Unable to find a front-door activity for " + pkgName;
      intent = new Intent();
      intent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
    }
    if (activity != null) {
      intent.setClassName(pkgName, activity);
    }
    if (user != null) {
      ContextWrapper contextWrapper = new ContextWrapper(ctx);
      ContextWrapperH.startActivityAsUser(contextWrapper, intent, user);
    } else {
      ctx.startActivity(intent);
    }
    return STRING_SUCCESS;
  }

  @Override
  public String sendBroadcast(String pkgName, String receiver, String action, int uid) {
    Intent intent = new Intent();
    intent.setComponent(new ComponentName(pkgName, receiver));
    intent.setAction(action);
    context.sendBroadcast(intent);
    return STRING_SUCCESS;
  }


  @Override
  public int initIntercept() {
    if (isInit)
      return -1;
    int count = 0;
    try {
      int level = Albatross.transactionBegin();
      assert level == 1;
      count += Albatross.hookClass(ActivityManagerServiceH.PidMapH.class);
      count += Albatross.hookClass(ActivityManagerServiceH.class);
      if (count > 0)
        isInit = true;
      SettingsProviderH.android_id_maps = new HashMap<>();
      Albatross.hookClass(SettingsProviderH.class);
    } catch (AlbatrossErr e) {
      Albatross.log("initIntercept", e);
      return 0;
    } finally {
      Albatross.transactionEnd(isInit, false);
    }
    return count;
  }


  @Override
  public boolean init() {
    if (activityManager != null)
      return true;
    try {
      Albatross.transactionBegin();
      Albatross.hookClass(ProcessRecordH.class);
      if (ProcessRecordH.hostingNameStr == null) {
        if (Build.VERSION.SDK_INT >= 29) {
          Albatross.hookClass(HostingRecordH.class);
          if (ProcessRecordH.hostingRecord == null) {
            ProcessRecordH.hostingRecord = ProcessRecordH.mHostingRecord;
          }
        }
      } else {
        Albatross.log("android old version which not have HostingRecord");
      }
      if (Albatross.hookClass(ContextImplH.class) <= 0)
        return false;
      if (Albatross.hookClass(UserHandleH.class) <= 0)
        return false;
      if (Albatross.hookClass(ContextWrapperH.class) <= 0)
        return false;
      if (Albatross.hookClass(ActivityManagerH.class) <= 0)
        return false;
      context = Albatross.currentApplication();
      activityManager = (ActivityManager) context.getSystemService(Context.ACTIVITY_SERVICE);
      return true;
    } catch (AlbatrossErr e) {
      Albatross.log("init server", e);
      return false;
    } finally {
      Albatross.transactionEnd(context != null, false);
    }
  }


  @Override
  public int setInterceptApp(String pkg, boolean clear) {
    try {
      if (clear) {
        interceptApps.clear();
        /* clear_history_launch 的语义是「重新武装」：过滤项属于上次武装的一部分，一起清掉 */
        LaunchFilter.clearAll();
      }
      if (pkg == null)
        return 0;
      if ("all".equals(pkg)) {
        interceptAll = true;
        return 0;
      }
      PackageManager packageManager = context.getPackageManager();
      ApplicationInfo appInfo;
      appInfo = packageManager.getApplicationInfo(pkg, PackageManager.GET_META_DATA);
      int uid = appInfo.uid;
      if (uid <= SYSTEM_UID) {
        /* 包 token 必须精确去重：com.foo 不能因为它是 :com.foobar 的前缀而被跳过 */
        String pkgs = interceptApps.get(uid);
        String next = PackageTokens.add(pkgs, pkg);
        if (next != pkgs)
          interceptApps.put(uid, next);
      } else
        interceptApps.put(uid, pkg);
      return uid;
    } catch (PackageManager.NameNotFoundException e) {
      Albatross.log("setInterceptApp fail", e);
      return 0;
    }
  }

  @Override
  public int addWatchApp(String packageName, boolean clear) {
    if (clear)
      watchApps.clear();
    PackageManager packageManager = context.getPackageManager();
    ApplicationInfo appInfo;
    try {
      appInfo = packageManager.getApplicationInfo(packageName, 0);
    } catch (PackageManager.NameNotFoundException e) {
      return -1;
    }
    int uid = appInfo.uid;
    watchApps.put(uid, packageName);
    return watchApps.size();
  }

  @Override
  public boolean setIntercept(int uid, String process) {
    if (!isInit) {
      Albatross.log("setIntercept: launch hooks not installed (initIntercept missing/failed), uid=" + uid
          + " process=" + process);
      return false;
    }
    if (process == null) {
      interceptApps.put(uid, NO_FILTER);
      return true;
    }
    if (process.isEmpty())
      return false;
    /* 与 setInterceptApp 同一套精确 token 去重（根服务补发包 token 也走这里） */
    String pkgs = interceptApps.get(uid);
    String next = PackageTokens.add(pkgs, process);
    if (next == null)
      return false;
    if (next != pkgs)
      interceptApps.put(uid, next);
    return PackageTokens.has(next, process);
  }

  @Override
  public void removeIntercept(int uid, String pkg) {
    if (uid > SYSTEM_UID) {
      interceptApps.remove(uid);
      LaunchFilter.removeUid(uid);
    } else {
      String pkgs = interceptApps.get(uid);
      if (pkgs != null) {
        /* 精确删除该包 token：com.foo 不能把 :com.foobar 截断成 :bar */
        String next = PackageTokens.remove(pkgs, pkg);
        if (next.isEmpty()) {
          interceptApps.remove(uid);
          LaunchFilter.removeUid(uid);
        } else {
          if (next != pkgs)
            interceptApps.put(uid, next);
          /* pkg 为 null 时无法定位是哪个包的过滤项，保守不动（只在整 uid 清空时清） */
          if (pkg != null)
            LaunchFilter.remove(uid, pkg);
        }
      }
    }
  }

  @Override
  public void clearIntercept() {
    interceptApps.clear();
    LaunchFilter.clearAll();
  }

  @Override
  public boolean setInterceptFilter(int uid, String pkg, String processes, String types) {
    boolean ok = LaunchFilter.update(uid, pkg, processes, types);
    if (!ok)
      Albatross.log("setInterceptFilter reject: uid=" + uid + " pkg=" + pkg
          + " processes=" + processes + " types=" + types);
    return ok;
  }

  @Override
  public String interceptFilterState() {
    try {
      JSONObject root = new JSONObject();
      root.put("all", interceptAll);
      JSONObject apps = new JSONObject();
      for (Map.Entry<Integer, List<LaunchFilter.Item>> entry : LaunchFilter.snapshot().entrySet()) {
        JSONArray items = new JSONArray();
        for (LaunchFilter.Item item : entry.getValue()) {
          JSONObject obj = new JSONObject();
          obj.put("pkg", item.pkg == null ? JSONObject.NULL : item.pkg);
          obj.put("processes", item.processes);
          obj.put("types", item.types);
          items.put(obj);
        }
        apps.put(String.valueOf(entry.getKey()), items);
      }
      root.put("apps", apps);
      JSONObject intercept = new JSONObject();
      for (Map.Entry<Integer, String> entry : interceptApps.entrySet())
        intercept.put(String.valueOf(entry.getKey()), entry.getValue());
      root.put("intercept", intercept);
      return root.toString();
    } catch (Exception e) {
      Albatross.log("interceptFilterState", e);
      return "{}";
    }
  }


  @Override
  public boolean forceStopApp(String pkgName) {
    ActivityManagerH.forceStopPackageAsUser(activityManager, pkgName, 0);
    return true;
  }

  @Override
  public String getAppProcesses() {
    return JsonFormatter.fmt(getAppProcessList(), false);
  }


  public static int appendPlugin(String pluginDex, String pluginLib, String pluginClass, String pluginParams, int pluginFlags) {
    int[] reason = new int[1];
    AlbatrossPlugin plugin = DynamicPluginManager.getInstance().appendPlugin(pluginDex, pluginLib, pluginClass, pluginParams, pluginFlags, reason);
    if (plugin != null) {
      if (plugin.load(SystemServerInjectAgent.v())) {
        plugin.onAttachSystem(Albatross.currentApplication());
      } else
        return DEX_LOAD_FAIL;
      return 0;
    }
    return reason[0];
  }

  public static boolean disablePlugin(String pluginDexPath, String pluginClassName) {
    return DynamicPluginManager.getInstance().disablePlugin(pluginDexPath, pluginClassName);
  }

  /**
   * native 的 android_unload_plugin 按方法名 {@code unloadPluginDex(String)Z} 在
   * AgentEntryClass 上查找；没有这个方法时 unload_plugin_dex 恒报 METHOD_NO_FIND。
   * system_server 走 legacy 路径（每个插件一个独立 DexClassLoader），
   * DPM.unloadPluginDex 会按 legacyLoaderCache 找到 loader 卸钩；补齐后两条路径
   * （legacy / 零 loader）都走同一个入口。
   */
  public static boolean unloadPluginDex(String pluginDexPath) {
    return DynamicPluginManager.getInstance().unloadPluginDex(pluginDexPath);
  }

  static final int flagMask = 75;//FLAG_PERMISSION_REVIEW_REQUIRED + FLAG_PERMISSION_REVOKE_ON_UPGRADE + FLAG_PERMISSION_USER_FIXED + FLAG_PERMISSION_USER_SET
  static final int flagValues = 1;//FLAG_PERMISSION_USER_SET

  @Override
  public String allowAppPermission(String pkgName, String permissionName, int uid) {
    PackageManager packageManager = context.getPackageManager();
    AppOpsManager appOpsManager = (AppOpsManager) context.getSystemService(Context.APP_OPS_SERVICE);
    if (uid <= 0) {
      try {
        PackageInfo packageInfo = packageManager.getPackageInfo(pkgName, 0);
        uid = packageInfo.applicationInfo.uid;
      } catch (PackageManager.NameNotFoundException e) {
        return "app not find";
      }
    }
    if (ApplicationPackageManagerH.getPermissionManager != null) {
      if ("android.permission.SYSTEM_ALERT_WINDOW".equals(permissionName)) {
        AppOpsManagerH.setMode(appOpsManager, AppOpsManagerH.OP_SYSTEM_ALERT_WINDOW, uid, pkgName, AppOpsManager.MODE_ALLOWED);
        AppOpsManagerH.setMode(appOpsManager, AppOpsManagerH.OP_RUN_ANY_IN_BACKGROUND, uid, pkgName, AppOpsManager.MODE_ALLOWED);
        AppOpsManagerH.setMode(appOpsManager, AppOpsManagerH.OP_RUN_IN_BACKGROUND, uid, pkgName, AppOpsManager.MODE_ALLOWED);
        return STRING_SUCCESS;
      }
      Object manager = ApplicationPackageManagerH.getPermissionManager.invoke(packageManager);
      Object pm = ApplicationPackageManagerH.PermissionManager.mPermissionManager.get(manager);
      ApplicationPackageManagerH.IPermissionManager.grantRuntimePermission.invoke(pm, pkgName, permissionName, 0);
      ApplicationPackageManagerH.IPermissionManager.updatePermissionFlags.invoke(pm, pkgName, permissionName, flagMask, flagValues, true, 0);
    } else {
      IInterface pm = ApplicationPackageManagerH.mPM.get(packageManager);
      ApplicationPackageManagerH.IPackageManager.grantRuntimePermission.invoke(pm, pkgName, permissionName, 0);
      ApplicationPackageManagerH.IPackageManager.updatePermissionFlags.invoke(pm, permissionName, pkgName, flagMask, flagValues, true, 0);
    }
    String appOp = AppOpsManager.permissionToOp(permissionName);
    AppOpsManagerH.setUidMode(appOpsManager, appOp, uid, 0);
    return STRING_SUCCESS;
  }


  public native void collectData(String data);

  @Override
  public int getVersion() {
    return AGENT_VERSION;
  }


}

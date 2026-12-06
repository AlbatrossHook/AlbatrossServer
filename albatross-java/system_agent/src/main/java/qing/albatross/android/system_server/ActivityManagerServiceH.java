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
import static qing.albatross.android.system_server.SystemServerInjectAgent.NO_FILTER;
import static qing.albatross.android.system_server.SystemServerInjectAgent.shouldInterceptUid;

import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ApplicationInfo;
import android.os.Build;
import android.util.SparseArray;

import org.json.JSONObject;

import qing.albatross.annotation.CallWay;
import qing.albatross.annotation.ExecutionOption;
import qing.albatross.annotation.FuzzyMatch;
import qing.albatross.annotation.MethodBackup;
import qing.albatross.annotation.MethodHook;
import qing.albatross.annotation.MethodHookBackup;
import qing.albatross.annotation.TargetClass;
import qing.albatross.core.Albatross;
import qing.albatross.reflection.FieldDef;

@TargetClass(className = "com.android.server.am.ActivityManagerService", hookerExec = ExecutionOption.DO_NOTHING)
public class ActivityManagerServiceH {


  public static Object mActivityManagerService;

//  public ActivityTaskManagerService mActivityTaskManager;


  @TargetClass(className = "com.android.server.am.ActivityManagerService$PidMap", required = false, targetExec = ExecutionOption.DO_NOTHING)
  public static class PidMapH {
    @MethodBackup(callWay = CallWay.MIRROR)
    public static native Object get(Object pidMap, int pid);
  }

  // PidMap mPidsSelfLocked androidQ  ProcessRecord
  //android9 final SparseArray<ProcessRecord> mPidsSelfLocked = new SparseArray<ProcessRecord>();
  static FieldDef<Object> mPidsSelfLocked;


  @MethodBackup
  @MethodHook(value = {"android.app.IApplicationThread", "int"}, maxSdk = 27)
  static boolean attachApplicationLocked$Hook_O(Object ams, Object iApplicationThread, int pid) {
    int callingUid = resolveUidByPid(ams, pid);
    if (callingUid >= 0) {
      interceptCheck(ams, pid, callingUid);
    }
    return attachApplicationLocked$Hook_O(ams, iApplicationThread, pid);
  }


  @MethodBackup
  @MethodHook(value = {"android.app.IApplicationThread", "int", "int", "long"}, minSdk = 28, maxSdk = 33)
  static boolean attachApplicationLocked(Object ams, Object iApplicationThread,
                                         int pid, int callingUid, long startSeq) {
    interceptCheck(ams, pid, callingUid);
    return attachApplicationLocked(ams, iApplicationThread, pid, callingUid, startSeq);
  }


  @MethodBackup
  @MethodHook(value = {"android.app.IApplicationThread", "int", "int", "long"}, minSdk = 33)
  static void attachApplicationLocked$Hook_U(Object ams, Object iApplicationThread,
                                             int pid, int callingUid, long startSeq) {
    interceptCheck(ams, pid, callingUid);
    attachApplicationLocked$Hook_U(ams, iApplicationThread, pid, callingUid, startSeq);
  }

  @MethodHookBackup(minSdk = 33)
  static void attachApplicationLocked$Hook_Xiaomi(Object ams, @FuzzyMatch Object iApplicationThread,
                                                  int pid, int callingUid, long startSeq, @FuzzyMatch Object iApplicationThreadExt) {
    interceptCheck(ams, pid, callingUid);
    attachApplicationLocked$Hook_Xiaomi(ams, iApplicationThread, pid, callingUid, startSeq, iApplicationThreadExt);
  }


  private static int resolveUidByPid(Object ams, int pid) {
    try {
      if (ams == null || mPidsSelfLocked == null)
        return -1;
      Object pids = mPidsSelfLocked.get(ams);
      if (pids == null)
        return -1;
      Object processRecord;
      if (pids instanceof SparseArray) {
        processRecord = ((SparseArray<?>) pids).get(pid);
      } else {
        processRecord = PidMapH.get(pids, pid);
      }
      if (processRecord == null)
        return -1;
      if (ProcessRecordH.uid != null) {
        return ProcessRecordH.uid.get(processRecord);
      }
      if (ProcessRecordH.info != null) {
        ApplicationInfo applicationInfo = ProcessRecordH.info.get(processRecord);
        if (applicationInfo != null) {
          return applicationInfo.uid;
        }
      }
    } catch (Throwable e) {
      Albatross.log("resolveUidByPid", e);
    }
    return -1;
  }


  private static void interceptCheck(Object ams, int pid, int callingUid) {
    if (mActivityManagerService == null)
      mActivityManagerService = ams;
    String interceptCondition = shouldInterceptUid(callingUid);
    if (interceptCondition != null && SystemServerInjectAgent.v().getSubscriberSize() > 0) {
      try {
        Object pids = mPidsSelfLocked.get(ams);
        Object processRecord;
        if (pids instanceof SparseArray) {
          SparseArray sparseArray = (SparseArray) (pids);
          processRecord = sparseArray.get(pid);
        } else
          processRecord = PidMapH.get(pids, pid);
        String processName = ProcessRecordH.processName.get(processRecord);
        ApplicationInfo applicationInfo = ProcessRecordH.info.get(processRecord);
        String pkg = null;
        if (applicationInfo != null) {
          pkg = applicationInfo.packageName;
          if (callingUid <= SYSTEM_UID && !interceptCondition.contains(NO_FILTER)) {
            /* 包 token 精确匹配：规则里有 :com.foobar 时，com.foo 的进程不能误命中
             * （旧 contains(":com.foo") 会命中 :com.foobar 的前缀）。 */
            if (!PackageTokens.has(interceptCondition, pkg))
              return;
          }
        }
        String name = null;
        String componentType = null;
        if (ProcessRecordH.hostingNameStr != null) {
          name = ProcessRecordH.hostingNameStr.get(processRecord);
          componentType = ProcessRecordH.hostingType.get(processRecord);
        } else {
          if (Build.VERSION.SDK_INT >= 29) {
            Object hostingRecord = ProcessRecordH.hostingRecord.get(processRecord);
            if (hostingRecord == null) {
              return;
            }
            name = HostingRecordH.getName(hostingRecord);
            componentType = HostingRecordH.getType(hostingRecord);
          }
        }
        /* 二级过滤：uid 命中后再按 (包名, 进程名, 组件类型) 收窄。不命中就完全不广播——
         * 根服务/Python 订阅者都不会注入，也没有 ack 与 removeIntercept 的副作用。
         * 组件类型是「进程创建原因」（HostingRecord），不是每次组件启动。 */
        if (!LaunchFilter.matches(callingUid, pkg, processName, componentType))
          return;
        JSONObject jsonObject = new JSONObject();
        if (componentType != null) {
          jsonObject.put("type", componentType);
          jsonObject.put("name", name);
        }
        SystemServerInjectAgent.v().notifyProcessLaunch(callingUid, pid, pkg, processName, jsonObject.toString());
      } catch (Exception e) {
        Albatross.log("interceptCheck", e);
      }
    }
  }


  @MethodHookBackup(maxSdk = Build.VERSION_CODES.Q)
  public static Intent registerReceiver(Object ams, @FuzzyMatch Object caller, String callerPackage,
                                        @FuzzyMatch Object receiver, IntentFilter filter, String permission, int userId, int flags) {
    Intent intent = registerReceiver(ams, caller, callerPackage, receiver, filter, permission, userId, flags);
    return checkIntent(callerPackage, filter, intent);
  }

  @MethodHookBackup(minSdk = Build.VERSION_CODES.R)
  public static Intent registerReceiverWithFeature(Object ams, @FuzzyMatch Object caller, String callerPackage,
                                                   String callerFeatureId, @FuzzyMatch Object receiver, IntentFilter filter,
                                                   String permission, int userId, int flags) {
    Intent intent = registerReceiverWithFeature(ams, caller, callerPackage, callerFeatureId, receiver, filter, permission, userId, flags);
    return checkIntent(callerPackage, filter, intent);
  }

  @MethodHookBackup(minSdk = Build.VERSION_CODES.S)
  public static Intent registerReceiverWithFeature(Object ams,
                                                   @FuzzyMatch Object caller, String callerPackage,
                                                   String callerFeatureId, String receiverId, @FuzzyMatch Object receiver,
                                                   IntentFilter filter, String permission, int userId, int flags) {
    Intent intent = registerReceiverWithFeature(ams, caller, callerPackage, callerFeatureId, receiverId, receiver, filter, permission, userId, flags);
    return checkIntent(callerPackage, filter, intent);
  }

  private static Intent checkIntent(String callerPackage, IntentFilter filter, Intent intent) {
    return intent;
  }


}

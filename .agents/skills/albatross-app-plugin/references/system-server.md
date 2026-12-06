# system_server 插件（参考 `albatross-java/system_agent/`）

hook system_server 能做出"对全部 app 生效"的效果：隐藏应用（包列表/Intent 解析过滤）、伪装安装时间、全局定位下发等。开源仓自带的 `albatross-java/system_agent/` 是可运行的参考：`SystemServerInjectAgent` 是 system_server 侧 agent，同目录一组 `*H` 类（ActivityManagerServiceH、AppOpsManagerH、ContextImplH 等）就是按本篇模式写的 system hook。

## 与普通 app 插件的三点差异

1. **manifest** 加 `<meta-data android:name="plugin_support" android:value="system_server"/>`——**只有走 AlbatrossManager 安装 APK 时才需要**（Manager 用它筛 system 插件）；`device.load_system_plugin(dex, class)` 不读 manifest，裸 dex 可以不写。
2. **装 hook 的位置是 `onAttachSystem(Application)`**，不是 `beforeApplicationCreate`——system_server 里没有 app 生命周期，agent 加载插件后只回调这个。
3. **加载方式**：`device.load_system_plugin(dex, class, params, flags)`，不是 attach/launch。

插件主类（下面以"隐藏应用"插件为例展示完整模式）：

```java
public class HideAppSystemPlugin extends AlbatrossPlugin implements HideAppApi {
  public HideAppSystemPlugin(String libName, String argString, int flags) {
    super(libName, argString, flags);
  }

  @Override
  public boolean load(UnixRpcInstance agent) {
    agent.registerApi(this, HideAppApi.class);   // 注册到 system_agent 的 RPC 实例
    return super.load(agent);
  }

  @Override
  public void onAttachSystem(Application application) {
    if (!PackageManagerServiceH.initHook()) {     // 装 system hook 只在这里
      Albatross.log("init hook err");
    }
  }
}
```

`plugin.load(SystemServerInjectAgent.v())` → `onAttachSystem(currentApplication())`（`system_agent/.../SystemServerInjectAgent.appendPlugin`）。之后插件常驻 system_server，直到它重启。

## hook system_server 内部类

目标类如 `com.android.server.pm.PackageManagerService` 不在任何公共 classloader 里，只能 `className` 字符串解析；类名/方法名随 Android 版本剧烈变化，**必须容错**。兼容底线：Android 8.0（API 26）+，**必须**兼容 Android 29（10）的厂商定制（异常）系统——探测失败就少挂一个 hook 降级，不能让 system_server 崩（SKILL.md 的「兼容性底线」；ART 符号随版本改名/搬家，多候选名 + `AlbDlsym` 探测回退）。

```java
@TargetClass(className = "com.android.server.pm.PackageManagerService", required = false)
public class PackageManagerServiceH {

  static Boolean isInit;

  static boolean initHook() {                     // 版本适配 hook 的标准写法：
    if (isInit != null) return isInit;            //   幂等 + 事务 + 计数判定
    Albatross.transactionBegin();
    try {
      int count = Albatross.hookClass(PackageManagerServiceH.class);
      count += Albatross.hookClass(ResolveInfoH.class);       // 辅助类也要各自 hookClass
      count += Albatross.hookClass(ComputerEngineH.class);
      if (count > 1) {
        Albatross.transactionEnd(true);
        return isInit = true;
      }
    } catch (AlbatrossErr e) { Albatross.log("hook err", e); }
    Albatross.transactionEnd(false);
    return isInit = false;
  }

  @MethodHookBackup
  static List<ResolveInfo> applyPostResolutionFilter(Object thiz, List<ResolveInfo> resolveInfos, ...) {
    // 先调原方法拿真实结果，再按调用者 uid 过滤/改写
    List<ResolveInfo> result = applyPostResolutionFilter(thiz, resolveInfos, ...);
    List<String> hideApps = HideAppSystemPlugin.hideRules.get(filterCallingUid);
    ...
  }

  @TargetClass                    // 嵌套镜像类：hook 目标类的内部类型
  static class PackageSetting {
    @FieldRef(option = DefOption.VIRTUAL)
    public String name;
  }

  @TargetClass(ResolveInfo.class)
  static class ResolveInfoH {
    @MethodBackup
    public static native ComponentInfo getComponentInfo(ResolveInfo resolveInfo);  // 目标是实例方法：首参 thiz；静态目标要用 @StaticMethodBackup
  }
}
```

写法规律：

- **按调用者 uid 生效**：system hook 的方法参数里一般能拿到 `callingUid`/`filterCallingUid`，插件用 `Map<uid, 规则>`（`hideRules`）实现"只对特定 app 生效"，全局生效就用"任何 uid 都命中"的默认规则。
- **先调原方法再改结果**：列表类 hook 先拿原始结果，再按规则删改条目；判定类 hook（如 `filterAppAccessLPr`）先取原返回值再叠加规则。
- **注解按目标方法的 `static` 选前缀**：上面 `getComponentInfo` 的目标是**实例方法**（`@MethodBackup` + 首参 thiz）；目标方法是 `static` 时换 `@StaticMethodHook*`/`@StaticMethodBackup` 且**不收 thiz**。写成 `@MethodHook*` 不报错但静默不装（详见 hook-classes.md「静态 vs 实例」）。
- **一个功能拆多个 hook 类**时（PMS + ComputerEngine + AppsFilter），在 `initHook` 里一个事务里全装、计数判定。
- **方法找不到**：不同版本方法搬家（如逻辑从 PMS 挪进 `ComputerEngine`）——两个类都挂同名 hook，谁命中算谁的；`required=false` 保证缺一个不整体失败。

## 加载与 RPC

```python
device = albatross.get_device(DEVICE_ID)
ok = device.load_system_plugin(PLUGIN_DEX, PLUGIN_CLASS, plugin_params=None)
```

插件的 RPC 挂在 **system_agent 的通道**上（就是 `device.system_server_client` 连的那条），不是某个 app 的地址。python 侧在 SystemServerClient 子类里声明即可调：

```python
class SystemExtendClient(SystemServerClient):
  @rpc_api
  def add_rule(self, uid: int, pkg: str) -> void: ...      # Java addRule(int, String)
  @rpc_api
  def get_uid_salt(self) -> str: ...

device.system_client_class_impl = SystemExtendClient   # 访问 system_server_client 之前设
sys_client = device.system_server_client
sys_client.add_rule(device.get_package_uid(target_pkg), pkg_to_hide)
```

## 坑与注意

- **改名核心（`namespace.json` 的 `manager_namespace` 非 canonical）= 插件必须同命名空间**：
  `device.load_system_plugin` 会自动探测运行中 system_server 的框架命名空间
  （agent 的 `get_agent_namespace` RPC），按它改写插件 dex/入口类再加载；查不到时
  回退核心包 manifest 并告警。canonical 插件 + 改名核心的形态是 `DEX_INIT_FAIL(6)`
  （logcat：`ClassNotFoundException` + suppressed
  `NoClassDefFoundError: Lqing/albatross/agent/AlbatrossPlugin;`）。探测不到、或设备核心
  来自别的客户端时用 `device.load_system_plugin(..., namespace='<ns>')` 显式指定。
  同一台设备上**不要混用两种部署**（Manager 装改名核心 + Python 客户端用 canonical resource）：`init_plugin_env` 会以运行中 system_server 的命名空间为准、不一致时拒绝覆盖并告警；要彻底切换就重装对应核心 + `stop`/`start` 一次。
- **system_server 重启 = 插件丢失**：更新 system_agent dex 时框架可能重启 system_server（小米/红米直接 reboot 整机）；插件是动态加载的，system_server 一重启规则全没，脚本要能重放（`load_system_plugin` + 重设规则）。
- **验证生效要换视角**：system hook 的效果在**别的 app** 里看（目标 app 查包列表看不到被隐藏的应用）；插件侧只提供 `getPkgInstaller` 之类的自检 API。
- **改不动 app 进程内缓存**：有些信息 app 已从 binder 拿到并缓存，system 侧 hook 装晚了就没用——这类要 app 插件（launch 模式）+ system 插件配合，各挡一层。
- **其它系统进程不是 system_server 插件**：蜂窝（telephony）实现在 `com.android.phone` 进程——那用普通 app 插件 + 按 pid attach 到那个进程（kill 让它自愈重启后注入，进程已加载过旧插件时要重启它才拿得到新通道）。
- 权限与 SELinux：`load_system_plugin` 走 root server 通道，前提 `init_plugin_env` 成功（自动 push/patch）；`is_selinux_on` 时框架会尝试 `patch_selinux`。

# host-mode：宿主 App 进程里跑 guest App（免 root 多开容器）

## 什么时候用

- **免 root 多开/双开容器**：`:pN` 进程是"宿主 App 进程里跑 guest App"，hook 目标、加载插件、
  `AppApi`/日志都要看到 guest 身份；
- **宿主 App 自己内置 Albatross**（不注入、不 root，自己带 `libalbatross_base.so`）；
- 测试夹具需要**显式控制**插件回调的时机/参数（guest ClassLoader/Context/Application）。

与 injector 的区别：`AppInjectAgent` 是注入语义（`createServer`、覆盖默认崩溃处理器、按宿主
Application 自动驱动四个回调）；host-mode 用 `AppHostAgent`，这三件事都不做，身份与回调由
容器显式驱动。

## API（`agent_lib_common`，包 `qing.albatross.agent`）

```java
// 1) 自举：Albatross.loadLibrary + PluginMessage.registerPluginMethod + guest 身份
//    不创建 RPC server、不安装崩溃处理器；可重复调用（第二次只更新身份）
AppHostAgent.init(hostContext, albatrossFlags, guestPkg, guestVersionCode, guestSignature);
// 库名不是 albatross_base 时用重载：
AppHostAgent.init(hostContext, "albatross_base", flags, guestPkg, guestVersionCode, guestSignature);

// 2) 加载插件：appendPlugin + plugin.load(agent)；不自动调四个 xxxCall
AlbatrossPlugin plugin = AppHostAgent.loadPlugin(dexPath, nativeLibPath, className, params, flags);
// 失败/空 dex 返回 null；重复加载同一 dex+class 返回缓存实例

// 3) 在 guest 生命周期里显式驱动（每个 xxxCall 自己保证只生效一次）
AppHostAgent.driveCallbacks(plugin, guestLoader, guestAppClassName, guestContext, guestApplication);

// 4) 身份 override（本进程生效）
Albatross.setCurrentPackageNameOverride(guestPkg);   // init 里已按 guestPkg 设置
Albatross.setCurrentApplicationOverride(guestApp);   // guest Application 创建后设置
Albatross.clearIdentityOverride();                   // 同时清掉 app + package
AppHostAgent.setGuestMeta(pkg, longVersionCode, signature); // 只改 AppMetaInfo
AppHostAgent.clearGuestMeta();

// 5) 禁 RWX 的 seccomp 目标：第一次装 hook 之前打开
Albatross.setWxorxMode(true);
```

要点：

- **日志目录**：`AppMetaInfo.packageName` 是 guest，不要拿它拼 `/data/data/<pkg>`；用
  `PluginMessage.setLogger(hostLogDir, baseName, clean)` 显式传宿主可写目录。host-mode 没有
  `setMessageSender` 时，显式目录的本地文件日志也生效（2026-10-22 起）。
- `AppMetaInfo.versionCode` 仍是 `int`（hooker 注解 `minAppVersion/maxAppVersion` 用它）；完整
  版本号看 `AppMetaInfo.versionCodeLong`（API 28+ 才是 long）。
- `Albatross.currentApplication()` / `currentPackageName()` 的 override 是**Java 包装层**：
  `findClassFromApplication`、`syncAppClassLoader`、`PluginMessage` 的默认目录都会跟着 guest 走
  （日志默认目录除外——见上一条）。
- `loadPlugin` 传给 `plugin.load(...)` 的 `agent` 是一个**无 server 的 `UnixRpcInstance`**：插件重写
  `load` 时调 `agent.registerApi(...)` 是空操作（与 injector 没有 default server 时一致），不会
  NPE。host-mode 默认**不提供 RPC server**；需要外部 RPC 的容器先不要复用
  `AppInjectAgent`。
- `init` 之后 `plugin.loadLibrary(libName)` 经 `DexClassLoader` 的 `librarySearchPath`
  （`appendPlugin` 的 `nativeLibPath` 推导）解析插件 so，不需要额外设置 `java.library.path`。
- hook 顺序：`init` → `loadPlugin` → guest App `newApplication` / `attachBaseContext` /
  `onCreate` 各时点 `driveCallbacks`。`driveCallbacks` 只调一次四个回调；要分时点单独驱动，直接
  调插件的 `beforeNewApplicationCall`/`afterNewApplicationCall`/`beforeApplicationCreateCall`/
  `afterApplicationCreateCall`（每个都是 public final，一次性）。

## 与 injector 的边界

- 不创建/不接管 `UnixRpcServer`，不覆盖 `Thread.setDefaultUncaughtExceptionHandler`；
- 不 hook `Instrumentation`（回调由容器驱动）；
- 不改 `AppInjectAgent` 的 patch/launch/attach 语义；同一进程里两者都可用，但 guest 身份以最后
  设置者为准（不要让注入路径的 `AppMetaInfo.fetchFromContext` 覆盖 guest）。

## R8 / 混淆

消费方开启 R8 时，**AAR 接入**会带上 `annotation/core/server/agent_lib_common` 自带的
`consumer-rules.pro`（保留框架类名、注解、被注解的 hooker 成员）；用 `albatross.jar`
（compileOnly 单 jar）接入时拿不到 consumer rules，需要把这几条拷到应用自己的规则里：

```text
-keepattributes *Annotation*,Signature,InnerClasses,EnclosingMethod
-keep @interface qing.albatross.annotation.**
-keep @qing.albatross.annotation.** class * { *; }
-keepclassmembers class * {
    @qing.albatross.annotation.** <fields>;
    @qing.albatross.annotation.** <methods>;
}
-keep class qing.albatross.core.** { *; }
-keep class qing.albatross.common.** { *; }
-keep class qing.albatross.nativehook.** { *; }
-keep class qing.albatross.reflection.** { *; }
-keep class qing.albatross.search.** { *; }
-keep class qing.albatross.classloader.** { *; }
-keep class qing.albatross.binder.** { *; }
-keep class qing.albatross.exception.** { *; }
-keep class qing.albatross.server.** { *; }
-keep class qing.albatross.agent.** { *; }
-keep class qing.albatross.tracker.** { *; }   # 用 Java trace 时
```

漏 keep 的典型症状：`init` 抛 `UnsatisfiedLinkError`（`Albatross` 被改名，JNI_OnLoad 的
`FindClass` 落空）、hooker 注解不生效（成员被改名/删除）、动态加载的插件 `NoClassDefFoundError`。

## 验证要点

自己写容器/夹具时，按下面清单自检（对应框架回归覆盖的行为）：

- `init` 幂等（重复调用只更新身份，不重建底层）；
- `setCurrentApplicationOverride` / `clearIdentityOverride` 的 set/clear 成对生效；
- `AppMetaInfo.setGuest` 只改身份元信息、不碰宿主；
- `loadPlugin(null)` 防御（返回 null 不抛）；
- 四个回调按 beforeNewApplication → afterNewApplication → beforeApplicationCreate →
  afterApplicationCreate 顺序、各只触发一次；
- 插件回调里抛 `AssertionError`/异常不穿透到宿主主线程；
- `setWxorxMode` 的 JNI 注册可用（禁 RWX 的 seccomp 目标上第一次装 hook 前打开）。

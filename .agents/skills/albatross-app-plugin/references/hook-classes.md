# Hook 类写法（镜像类 + 注解）

完整注解参数表见 AlbatrossAndroid 仓（github.com/AlbatrossHook/AlbatrossAndroid）`docs/` 的 annotation_reference（中英双语）；本文讲实际写法，例子全部来自开源插件与 demo 测试类。

## 镜像类（Hooker）模型

hook 类是目标类的"镜像"：用 `@TargetClass` 声明它对应谁，类里与目标方法**同名同签名**的方法就是 hook 实现。框架 `Albatross.hookClass()` 时把目标方法的入口替换掉。

```java
@TargetClass(Activity.class)          // 目标是 boot classpath 里的类：直接用 Class 引用
public class ActivityH {
  @MethodHookBackup                   // 实例目标：替换方法 + 保留原方法可调
  static void onResume(Activity thiz) {   // 推荐 static + 首参数 thiz（非 static 签名也可，见下）
    onResume(thiz);                   // 同名递归调用 = 调用原方法（框架重定向）
    DemoPlugin.plugin.send(thiz.getClass().getName());
  }
}
```

要点：

- **原方法调用**：`@MethodHookBackup` 方法体内调用**同名同参方法**即调原实现（框架重定向）。不想调原方法就不写。
- **实例方法的两种写法**（现有代码两种都有）：推荐 **static + 首参数收 thiz**（`static void onResume(Activity thiz)`，`plugin_demo/ActivityH` 的写法，官方文档示例即此）；也可以写成与目标方法**签名完全一致的非静态方法**（`private void setFlags(int flags, int mask)`，见下文「替换系统方法」示例）。**目标是静态方法时 hook 必须 static、无 thiz，且注解要换成 `@StaticMethod*` 前缀——见下节「静态 vs 实例」（写成 `@MethodHook*` 会静默不装）**。
- **签名必须精确匹配**：参数类型、返回类型都要对得上，否则 hook 失败（`hookClass` 返回错误码）。参数是内部类型（如 `ActivityClientRecordH`）时，可以声明一个带 `@FieldRef` 的镜像类当作参数类型用（见下文 ActivityThreadH）。
- **访问权限**：hook 方法可以是 private；泛型/数组按目标方法实际擦除后签名写。

## embedded（把框架打进 APK）与 injected（agent dex）的写法差异

两种形态的能力不同，**不是风格问题**：injected 时框架的 dex 是运行期加载的（解释器/JIT，永远不进
dex2oat）；embedded 时框架和你的 hook 类都在 app 的 APK 里，**会被 AOT 编译**（安装期的云 profile、
厂商"优化"、`pm compile` / `cmd package compile -m speed` 都会）。

| 用法 | injected（插件/注入） | embedded（打进 APK） |
|---|---|---|
| `@FieldRef` 直读字段 | 可以 | **不要用** → 换 `qing.albatross.reflection` 的 `FieldDef<T>` |
| `@MethodHook`（不调原方法） | 可以 | 可以 |
| `@StaticMethodBackup` / `@MethodBackup`（独立 backup 方法） | 可以 | 可以（实测） |
| `@StaticMethodHookBackup` / `@MethodHookBackup`（hook==backup，方法体内同名自调用调原方法） | 可以 | **与版本相关**（A34 AOT 变体可用；**A29 AOT 变体自调用递归失效**），嵌入发行优先用独立 backup |

**为什么 `@FieldRef` 不行**：镜像字段的偏移是 `hookClass()` 时**运行期改写**成目标字段偏移的；AOT
编译过的读取方在 dex2oat 时就把偏移烤进机器码，运行期改写对它无效 ⇒ **静默读到别的字段**。实测在
embedded + `pm compile` 的包上：`BaseDexClassLoader.pathList` 读出来是 `java.util.HashMap`、
`getProfileFilePath()` 返回 `null`、内联防护的调用方发现直接 `found=0`（没有崩溃，是最难查的一类）。
`FieldDef` 走 `java.lang.reflect.Field.get/set`，偏移在运行期按目标类算，与 AOT 无关：

```java
@TargetClass(className = "android.app.ContentProviderHolder")
public class ContentProviderHolderH {
  public static FieldDef<ProviderInfo> info;   // 不是 @FieldRef
  static { Albatross.hookClass(); }            // hookClass 时绑定到目标类的同名字段
}

ProviderInfo p = ContentProviderHolderH.info.get(holder);   // 反射读，AOT 安全
ContentProviderHolderH.info.set(holder, p);
```

**`@MethodHookBackup`（hook==backup 自调用）在 AOT 下是版本相关行为**：它靠把 hook 方法自己的 entry
换成 backup 跳板来让同名自调用回到原方法；hook 类被 AOT 编译后，自调用可能被编成对自己代码的直接
调用、绕过跳板 → 递归进 hook 体。**实测：API 34 模拟器的 AOT 变体可用；API 29 模拟器的 AOT
变体失效**（hits 递增、depth guard 命中）。所以"嵌入发行 + 目标可能被 AOT"时，需要调原方法优先用
**独立 backup**（`@StaticMethodBackup` / `@MethodBackup`）或动态 hook 的 `CallFrame.invokeOriginal()`；
`hook==backup` 写法先在目标系统上用**可被 AOT 编译（非 java-debuggable）的构建**跑一遍诊断用例
（参考 AlbatrossAndroid demo 的 `AotBackupTest` 用例思路）再定。

另外：**框架自己的类在 embedded + AOT 下也不安全**——它内部还有一批 `@FieldRef`（`Albatross.isFrameworkAot()`
就是判这个的）。这些镜像字段迁完之前，embedded 只保证 JIT/解释器形态；需要更稳就走注入形态。

## 常用注解速查

| 注解 | 用途 | 例子位置 |
|---|---|---|
| `@TargetClass(value = X.class)` | 目标在 boot classpath（android.* 等），类引用直连 | `plugin_demo/ActivityH` |
| `@TargetClass(className = "com.android.server.pm.PackageManagerService")` | 目标是字符串解析的类（system_server 内部类、app 自己的类），配合 `required=false` 容错。**只用于"进程里只有一份"的类**：同一进程里可能存在同名类的多份拷贝（典型是 app APK 自带一份 `qing.albatross.*`），`className` 解析可能挑中另一份 ⇒ 日志照样 `Hooked`，但目标方法实际不会被替换。自己的/框架的类能写出 Class 引用时一律用 `value = X.class` | `albatross-java/system_agent/` 的 system hook 类 |
| `@TargetClass(..., pendingHook=true)` | 类还没加载，等它加载时再挂（className 数组多版本适配时有用）。类初始化完成时自动装钩（`ClassLinker::InitializeClass` 回调；≤14 还可从 Fixup 路径进）。**2026-10-27 之前的框架在 Android 15+ 上该回调不触发**（LTO 内联），老库升级即可；判据见 troubleshooting「目标类还没加载」 | AlbatrossAndroid demo 的 `PendingHookTest` |
| `@MethodHookBackup` | **实例目标**：替换 + 备份（最常用） | `plugin_demo/ActivityH` |
| `@MethodHook` | **实例目标**：只替换（不调原方法；要调原方法用 HookBackup） | |
| `@MethodBackup` | **实例目标**：只备份不替换，声明为 `private native` 实例方法（或 `static native` + 首参 thiz，签名同目标），在别处调用以执行原方法 | 下文「备份 + 字段引用」 |
| `@StaticMethodHook` / `@StaticMethodBackup` / `@StaticMethodHookBackup` | **静态目标**版本：hooker 同样 `static`，但**不收 thiz**；只备份的写 `native static` | 下文「备份 + 字段引用」 |
| `@ConstructorHookBackup` | 构造器 hook（签名 = 构造参数） | |
| `@FieldRef` | 引用目标类字段，读值/写值 | 下文「备份 + 字段引用」 |
| `@TargetClass(targetExec = ExecutionOption.INTERPRETER)` / `@MethodHookBackup(targetExec = ExecutionOption.INTERPRETER)` | 让目标方法走解释器（`INTERPRETER = DECOMPILE = 8`，防 JIT/AOT 内联）。注意 `DO_NOTHING = 0` 是"不做额外编译"（显式默认值），**不是**强制解释执行 | 见文末「坑」 |

## 静态 vs 实例：注解必须配套（最容易静默踩的坑）

**选注解看目标方法有没有 `static` 修饰符，不看 hooker 方法自己写没写 `static`。** hooker 方法几乎总是 `static`——实例目标也一样（首参收 `thiz`，仍用非 Static 注解）。把"hooker 是 static"当成"目标静态"，或反过来给静态目标选 `@MethodHook*`，都会漏装。

| 目标方法 | hooker 方法写法 | 替换 + 备份 | 只替换 | 只备份（native） |
|---|---|---|---|---|
| 实例方法 | `static T foo(Thiz thiz, ...)` 或与目标同签名的非 static 方法 | `@MethodHookBackup` | `@MethodHook` | `@MethodBackup` |
| **静态方法** | 必须 `static`，**不收 thiz**，签名 = 目标参数 | `@StaticMethodHookBackup` | `@StaticMethodHook` | `@StaticMethodBackup` |

静态目标的最小写法：

```java
@TargetClass(className = "com.target.app.CoreLogic")
public class CoreLogicH {
  @StaticMethodHookBackup                  // 静态目标 → Static 前缀
  static boolean isVip(String name) {      // 不带 thiz
    return isVip(name);                    // 同名调用 = 调原方法
  }
}
```

**误用后果（静默）**：非 Static 注解的 `isStatic` 默认 `false`，框架按"目标是实例方法"处理——把 hooker 的**第一个参数当 `thiz` 剥掉**，再用"方法名 + 剩余参数"去目标类找方法：

- 找不到就 `continue`，只有 `Albatross.log` 一行 `Cannot find target method for <hooker方法>`（logcat TAG `Albatross`；少数路径是 `Cannot find target method argument for ...`）；`hookClass` 返回值比预期少，方法静默不生效。
- 目标类里有"同名、少一个参数"的重载时，钩子会装到**那个重载**上——看起来装了，行为不对，更难查。
- 0 参静态 hooker 会直接抛异常：`HookerStructErr("An instance method must have at least one parameter to save this")`，目标类已由类级注解指定时则是数组越界。
- 只有 `required = true` 才抛 `RequiredMethodErr`；默认静默。

反向（实例目标用了 `@StaticMethod*`）同理：框架按"目标没有 thiz"找方法，也会找不到。

配对与写法约束：

- 配对只认同前缀：`@MethodHook` + `@MethodBackup`、`@StaticMethodHook` + `@StaticMethodBackup`。写成 `@StaticMethodHook` + `@MethodBackup` 时 backup **不生效**（后者不被 StaticMethodHook 分支读取）。
- 非 Static 注解也有 `isStatic = true` 字段（`@MethodHook(isStatic = true)`），能起到同样作用；但**统一用 Static 前缀注解**——配对规则和字段默认值都按前缀区分，混两种写法只会多踩一个坑。
- 同一个 hooker 类里静态/实例方法可以混排，每个方法按自己的目标选注解。

写 hook 类前的 30 秒自检：

1. 目标方法有 `static` 修饰符吗？（`javap`/反编译/smali 的 `method static`）
2. static → 注解带 `Static` 前缀，hooker 方法 `static`、无 thiz；非 static → 非 Static 注解，hooker 首参（或非 static 同签名）收 `thiz`。
3. 方法名 = 目标名 + `Hook`/`Backup` 后缀（或 `@ByName`/`name = {...}` 别名）。
4. 参数类型、返回类型逐一对齐。

## 典型例子

### 替换系统方法（最小）

把 `FLAG_SECURE` 从设置值里抠掉：

```java
@TargetClass(value = Window.class)
public class WindowH {
  @MethodHookBackup
  private void setFlags(int flags, int mask) {      // 实例方法：非 static 也行
    setFlags(flags & (~WindowManager.LayoutParams.FLAG_SECURE), mask);  // 调原方法
  }
}
```

> 注解里显式写 `targetExec = ExecutionOption.DO_NOTHING` 等价于"不做额外编译"（默认值），**不是**强制解释执行。要防 JIT/AOT 内联用 `ExecutionOption.INTERPRETER`（`= DECOMPILE = 8`）或注入 flags 的 `FLAG_NO_COMPILE`，见文末「坑」。

### 备份 + 字段引用（访问框架私有结构）

拿到 `ActivityThread.mActivities` 表：

```java
@TargetClass(className = "android.app.ActivityThread")
public class ActivityThreadH {
  @StaticMethodBackup
  public native static ActivityThreadH currentActivityThread();  // 备份静态方法，返回值映射为镜像类型

  @FieldRef
  ArrayMap<IBinder, ActivityClientRecordH> mActivities;   // 字段类型也可用镜像类

  @MethodBackup(option = DefOption.NOTHING)
  private native Activity performLaunchActivity(ActivityClientRecordH r, Intent customIntent);
}
```

用法：`ActivityThreadH thread = ActivityThreadH.currentActivityThread();` 然后直接读 `thread.mActivities`。`@FieldRef` 字段在 hookClass 后自动绑定到目标字段；实例字段经备份方法返回的镜像对象或 `Albatross.convert(obj, Hooker.class)` 访问。

**写目标 `final` 字段也可以**（支持 Android 8.0+ / API 26+；已验证 API 26/28/29/31/33/34/35/36/37）：框架绑定时会把**镜像字段**的 `ACC_FINAL` 清掉（只动镜像类自己的 ArtField，目标类不受影响），所以在**任何类**里 `record.launchedFromUid = x` 都不会再被判成"写别人的 final 字段"。三点注意：

- **别用源码直读目标 final 字段做自检**：javac 把「`final` + 常量表达式」的字段当 constant variable 在引用点内联成字面量（**实例 final 一样**）。`final int x = 41;` 之后 `target.x` 编译成 `bipush 41`，根本不读字段 ⇒ 断言读到的是编译期常量，镜像写成功也会"看起来没写进去"。要回读就用镜像字段、`java.lang.reflect.Field.get` 或 `FieldDef`（目标字段初始值写成 `Integer.parseInt("41")` 这类非常量表达式才会发射 `getfield`）。
- **自己写回归用例时，写点要放在装钩之后才第一次初始化的独立类里**：写点所在类若在 hookClass 前已验证过，ART 可能已置 `kAccSkipAccessChecks`，final 写检查被整段跳过 ⇒ 用例恒绿、没有区分力（这正是同一份代码 A13 抛错、A14 静默生效的机制）。
- **embedded + AOT 形态仍然不能用 `@FieldRef` 直读/直写**（偏移是运行期改写的，AOT 编译过的代码看不到）：改用 `qing.albatross.reflection` 的 `FieldDef`（见上文「embedded 与 injected 的写法差异」）。


### 直接改框架静态字段（StaticFieldDef）

改 `Build.FINGERPRINT` 这类静态字段用 `StaticFieldDef` 包装声明，hookClass 后 `.get()/.set()` 读写：

```java
@TargetClass(Build.class)
public class BuildH {
  public static StaticFieldDef<String> FINGERPRINT;   // 还有 StaticLongFieldDef/StaticBoolFieldDef
  public static StaticFieldDef<String> MODEL;
}
// 用：BuildH.FINGERPRINT.set(fingerprint);
```

注意：静态字段是"当场改"，attach 模式下早已被 app 读走缓存的值（如 Build 指纹）改不到，要 launch 模式在 app 读取前改。

### hook app 自己的类（字符串类名）

目标类在 app 的 classloader 里时用 `className` 字符串：

```java
@TargetClass(className = "com.target.app.CoreLogic", required = false)
public class CoreLogicH {
  @MethodHookBackup
  static boolean isVip(Object thiz) {   // 实例目标：首参收 thiz（静态目标换成 @StaticMethodHookBackup 且不收 thiz）
    return true;                        // 不调原方法 = 完全替换
  }
}
```

加载时指定 app 的 loader：`Albatross.hookClass(CoreLogicH.class)` 默认会用 app classloader（`Albatross.findClassFromApplication(name)` 也能手动找类）。多版本类名用 `className = {"a.b.Old", "a.b.New"}` 数组。

### hook 接口/代理对象（hookObject）

hook 不是类方法而是"某个实例实现了接口"（如 `Instrumentation`）时，用 `Albatross.hookObject(hookerClass, instance)`：hooker 类实现该接口，非 native 方法即拦截实现。

```java
Albatross.hookObject(InstrumentationDelegate.class, Albatross.currentInstrumentation());
```

## 第三层：指令级（ins-hook）与动态 hook

镜像类 hook 是"声明式替换"；下面两种是**运行时编程式** hook，适合：镜像类写不出来时（签名难镜像、类是动态生成的）、只想在某条指令处读写参数、或运行时才知道目标（类名从配置来）。demo：AlbatrossAndroid 的 `InsHookTest.java`、`DynamicHookTest.java`。

### ins-hook：`Albatross.hookInstruction`

```java
Method m = ...;                                  // 运行时拿到的目标方法
InstructionListener listener = new InstructionListener(true) {   // true = 也要 onReturn
  @Override
  public void onEnter(Member method, Object self, int dexPc, InvocationContext ctx) {
    Object[] args = ctx.getArguments();           // 全部参数
    Object thisObj = ctx.getThis();               // 实例方法的 this
    int v = ctx.getParamInt(1);                   // 按索引读参数（位宽分类型）
    ctx.setParamInt(1, v + 1);                    // 改参数（真实生效，被调方法看到新值）
    ctx.setParamObject(2, "fake");                // 改对象参数
    System.out.println(ctx.smaliString());        // 当前方法 smali（调试用）
  }
  @Override
  public void onReturn(Member method, Object ret, int dexPc, InvocationContext ctx) { ... }
};
boolean ok = Albatross.hookInstruction(m, 0, listener);
...
listener.unHook();                                 // 从 listener 撤销；回调内可用 ctx.unHook()（打一发即撤）
```

- `hookInstruction` 返回 `boolean`（成功与否）；撤销靠 listener 自己的 `unHook()`（demo 验证过：二次调用返回 false）。
- `InvocationContext` 能力：`getArguments/getStringArguments/getToStringArguments`、`getThis`、`getParamXxx(i)`/`setParamXxx(i, v)`（Bool/Byte/Char/Short/Int/Float/Long/Double/Object 全套）、`getVRegXxx(i)`/`setVRegXxx(i,v)`（直接读写 dalvik 虚拟寄存器，`numberOfVRegs()` 查数量）。
- 重载形式：`hookInstruction(member, minDexPc, maxDexPc, listener)` 只 hook 某段指令窗口（框架按窗口大小自动选编译方式）；`hookInstruction(..., listener, compile)` 手动指定。
- 应用场景：贴一条指令观察参数、在方法中途改寄存器、对无法用镜像类描述的类动手。

### 动态 hook（免签名）：`Albatross.hookMethod`

不用写镜像类、不用知道方法签名，回调里通过 `CallFrame` 读写参数：

```java
MethodCallHook hook = Albatross.hookMethod(member, new MethodHookCallback() {
  @Override
  public boolean beforeCall(CallFrame frame) {     // 返回 false 可跳过原方法
    Object[] args = frame.getArguments();          // 也支持 getParamInt/getParamObject 等按类型读
    frame.setParamInt(0, 42);                      // 改参数
    return true;
  }
  @Override
  public void afterCall(CallFrame frame) {         // 取返回值/改返回值
    Object ret = frame.getResult();
    frame.setResult(...);
  }
});
hook.unHook();                                     // 或 MethodCallHook 句柄撤销
```

- `CallFrame`：`getMember/getMethod`、`getThis/setThis`、`getParamCount`、`getArguments`、`getParamXxx(i)`/`setParamXxx(i,v)`、`getResult/setResult`；原方法可由框架自动执行，或在回调里 `frame.invokeOriginal()` 主动调用（javadoc 语义）。注意 invokeOriginal 走**真实方法的反射调用**：静态/私有/不可覆盖方法与旧行为一致；虚方法且接收方类覆盖了它时，按 Java 反射语义会执行接收方的覆盖版（并可能触发一次嵌套回调）。

**回调想写在 C/C++ 侧？**（CModule 脚本或 native 插件，不写 Java 类、不装箱）用
`AlbJavaHookMethod(class, method, signature, cb)` + `AlbJavaCallFrame*` 读写参数/结果：
语义与 `hookMethod` 一致（0 = 跳过原方法、`InvokeOriginal` 走非虚直调免重入），但回调是 C 函数，
每调用比重入反射的 Java 回调省一个量级（真机实测 ~11×）。CModule 里还能 `#include <jni.h>`
直接操作 Java 对象，或用 `AlbJavaCall` / `AlbJavaFindClass` 主动调 Java。用法/边界见
`native-and-stalker.md` 的「C 侧 hook Java 方法」。
- 与镜像类的取舍：镜像类性能好、支持备份调用原方法、能处理构造器；动态 hook 灵活、运行时决定目标，适合插件参数驱动（用户指定类名方法名）+ 探路。**免签名动态 hook 走 trampoline + native 桥**，实测覆盖栈参数（>7 个 int/浮点混参）与全部基本类型。
- 记 hook 句柄并 `unHook()`；重复 unhook 是 no-op。

### 命中记录通道（hook_events_*：免写观测插件的结构化取数）

`hook_method`/`dyn_hook_method`/`hook_class`/`dyn_hook_class` 的内置命中回调
除打 logcat 外写进程内环形缓冲，python 侧 `hook_events_enable/status/pull/clear`
按游标拉 JSON 行记录（seq/ts/tid/thread/kind/phase/method/this/args/ret），
细节与用法见 `references/runtime-rpc.md` 的「hook 命中记录」节。写自定义
`MethodHookCallback`/`InstructionListener` 的插件不受影响（内置回调与用户
回调相互独立）；给"只需要看参数/返回值"的观测点用内置通道即可，不必写插件。

## 应用 hook 与事务

```java
// 单个 hook 类
Albatross.hookClass(ActivityH.class);

// 多个 hook 类批量装：事务保证原子性（失败全部回滚），大插件推荐
Albatross.transactionBegin();
try {
  int count = Albatross.hookClass(ActivityThreadH.class);
  count += Albatross.hookClass(ContextImplHook.class);
  if (count > 0) {
    Albatross.transactionEnd(true);    // 提交
  } else {
    Albatross.transactionEnd(false);   // 回滚
  }
} catch (AlbatrossErr e) {
  Albatross.transactionEnd(false);
}
```

- `hookClass` 返回成功 hook 的方法数（`CLASS_ALREADY_HOOK`/`REDUNDANT_ELEMENT` 是负的大数常量，重复 hook 会返回）。
- `Albatross.isHooked(XxxH.class)` 判断是否已生效。
- 版本适配的系统类 hook 一律 `required=false` + 检查返回值，缺失时降级而不是崩（system-server.md 的 `initHook()` 是标准写法）。

## 常用 Albatross 静态 API

| API | 用途 |
|---|---|
| `Albatross.currentApplication()` | 当前进程 Application |
| `Albatross.getMainHandler()` | 主线程 Handler（RPC 线程摸 UI 前先 post） |
| `Albatross.currentInstrumentation()` | 当前 Instrumentation |
| `Albatross.findClassFromApplication(name)` | 从 app classloader 找类 |
| `Albatross.searchObject(clz, callback)` / `searchObjects(clz)` | 堆里搜指定类实例 |
| `Albatross.log(msg)` / `log(msg, throwable)` | 写日志（宿主机可见） |
| `Albatross.getRuntimeISA()` | kArm/kArm64/kX86/kX86_64 |
| `Albatross.transactionBegin()/End()` | hook 事务 |
| `Albatross.hookInstruction(member, dexPc, listener)` | 指令级 hook（进阶） |
| `Albatross.entryPointAddress(member)` | 方法入口地址（配合 native/调试） |
| `Albatross.isFieldEnable()` | 字段 hook 是否可用（Android ≤7 默认关） |

## 坑

- **静态目标用了 `@MethodHook`/`@MethodBackup`/`@MethodHookBackup` = 静默漏装**（第一个参数被当 `thiz` 剥掉，目标方法查不到就跳过）：症状是 `hookClass` 返回数少、日志一行 `Cannot find target method for ...`（或 `... argument for ...`）。详见上文「静态 vs 实例」。
- **JIT/内联**：被 hook 的方法可能被 AOT/JIT 内联导致 hook 不生效，注解里的 `targetExec`/`targetClassExec` 就是控制这个的；"hook 了没反应"先怀疑内联，加 `ExecutionOption.INTERPRETER`（`= DECOMPILE = 8`，强制解释执行）或注入带 `FLAG_NO_COMPILE`。**`DO_NOTHING = 0` 是"不做额外编译"的显式默认值，不是强制解释执行**（旧文档/code 里写成 `DO_NOTHING` 的地方是误导）。
  - **已经内联进调用方的副本撤不掉**：装钩时框架会找"可能已经把靶方法内联进去"的调用方，把它们 decompile 回解释器（`Albatross.preventMethodInlining`）——这是唯一手段，ART 的 `Deoptimize(callee)` 只改目标方法自己的入口，救不了调用方里已有的内联副本。自己核对有没有漏的姿势：`Albatross.getMethodEntryKind(member)` 看调用方现在是解释器还是 `ENTRY_AOT`/`ENTRY_JIT`。
  - **boot 类方法（`SystemClock`、`Activity` 之类）的 app 侧调用方现在也会被扫**。大 app 嫌装钩慢：`Albatross.setInlinePreventScope(Albatross.INLINE_PREVENT_SCOPE_LOADED_ONLY)` 退回"只扫已加载类"（会漏还没加载的调用方）；`Albatross.getInlineMaxCodeUnits()` 读当前阈值（默认 32 = ART 的内联上限）。
  - **debuggable 进程不走内联**：ART 对 java-debuggable 进程整体关闭内联、也不用 app 的 AOT 代码。debug 包上"hook 全都能命中"不代表 release 包一样。
- **静态字段缓存**：有些系统值在类加载时读进静态字段（如 `Build.FINGERPRINT`），attach 模式下晚了改不到，要 launch 模式 + 直接写字段（`BuildH.FINGERPRINT.set(...)` 的做法，见上文 StaticFieldDef 示例）。
- **构造器 hook**：`@ConstructorHookBackup` 的签名是构造参数，方法名固定。
- **类未加载**：目标类还没加载时 `hookClass` 找不到 → 用 `pendingHook=true` 或在类加载回调后再装。

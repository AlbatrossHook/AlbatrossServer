# 插件模块结构与生命周期

以 `albatross-java/plugin_demo/`（开源仓自带的最小完整示例）为模板。

## 目录结构

**只用全局 CLI 时**不需要 gradle/manifest，源码目录随意（下面是推荐布局）：

```
myplugin/
└── src/qing/example/
    ├── MyPlugin.java        # extends AlbatrossPlugin（入口，FQCN 注入时给 --plugin-class）
    ├── MyApi.java           # RPC 接口（可选）
    └── TargetH.java         # hook 类（@TargetClass + @MethodHookBackup）
```

```bash
albatross build-plugin myplugin/src -o /tmp/myplugin.dex
albatross inject <pkg> --plugin /tmp/myplugin.dex --mode launch -s <serial>   # 类名从 sidecar 自动读
```

要 APK（配置界面/资源）时再按下面的 gradle 结构建模块。

### gradle 模块结构

```
plugin_demo/
├── build.gradle.kts
├── proguard-rules.pro
└── src/main/
    ├── AndroidManifest.xml        # 插件 meta-data + 配置 Activity
    └── java/qing/albatross/plugin/app/
        ├── DemoPlugin.java        # 插件主类（extends AlbatrossPlugin）
        ├── DemoApi.java           # RPC 接口
        ├── ActivityH.java         # hook 类
        └── PluginActivity.java    # 可选：手机上查看/配置插件用的界面
```

## build.gradle.kts

```kotlin
plugins {
    id("com.android.application")   // 打成 APK，实际当 dex 插件用
}

android {
    namespace = "qing.albatross.plugin.xxx"
    compileSdk = libs.versions.compileSdk.get().toInt()
    defaultConfig {
        applicationId = "qing.albatross.plugin.xxx"
        minSdk = libs.versions.minSdk.get().toInt()
        targetSdk = libs.versions.targetSdk.get().toInt()
    }
    buildTypes {
        release { isMinifyEnabled = false }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.valueOf(libs.versions.javaVersion.get())
        targetCompatibility = JavaVersion.valueOf(libs.versions.javaVersion.get())
    }
}

dependencies {
    // 全部 compileOnly：运行期类由宿主进程（agent 已加载）提供，
    // 打进 APK 反而会类冲突
    compileOnly(project(":annotation"))
    compileOnly(project(":core"))
    compileOnly(project(":server"))
    compileOnly(project(":app_agent_lib"))
    compileOnly(project(":agent_lib_common"))
}
```

新模块要在 `albatross-java/settings.gradle.kts` 里 `include(":你的模块")`。`:annotation`/`:core`/`:server` 三个框架模块默认按 `resource/jar/` 里的 AAR 解析；要用源码依赖，在 `local.properties` 里设 `project.albatross.dir` 指向 AlbatrossAndroid 仓的 checkout（settings.gradle.kts 会按它自动 include 这三个模块）。

插件含 native so 时：`plugin_lib` 参数传入 so 路径，插件类覆写 `loadLibrary(String libName)` 实现 `System.loadLibrary(libName)`，并在 Api 接口里声明 `native` 方法（框架通过 JNI 桥接 RPC）。纯 Java 插件不用管。

**so 里要用 Albatross native API（hook / stalker / PLT / rwbp …）时**：不要按名字
`dlopen("libalbatross_base.so")`、也不要链接 `-lalbatross_base`——注入链路里部署库名是
随机的（`lib<random>.so`），且插件 so 加载在 app 的 classloader namespace，按名字链接/查找
不可靠。正确做法是导出固定入口，框架在 `System.loadLibrary` 成功后把 `AlbatrossApi` 表
**直接递进来**（和宿主 `load_lib` 的 entry 完全同签名）：

```c
#include "albatross.h"

static const AlbatrossApi *g_api;

__attribute__((visibility("default")))
int albatross_plugin_entry(const AlbatrossApi *api, void *server) {
  int rc = AlbatrossApiCheck(api, ALBATROSS_API_TABLE_VERSION);
  if (rc) return rc;                       // 老库 → 明确拒绝，plugin.load 失败
  g_api = api;                             // 之后 g_api->hook_func(...) / g_api->stalker_new(...)
  if (server) g_api->register_api(server, ...);   // 可选：注册 RPC
  return 0;
}
```

- 编译：只 include `albatross.h`（表里的函数指针就是全部 API；payload 的 `resource/cmodule_headers/` 里有这份头），**不要链接
  libalbatross_base**；带 `-Wl,-z,defs` 可以在链接期拦住误引用框架符号。
- 调用时机：`AlbatrossPlugin.load()` 在 `loadLibrary` 返回后调用
  `Albatross.dispatchPluginEntry(路径, 符号)`；没有导出入口 = 纯 Java 插件/只用 JNI 的
  so，合法。入口返回非 0 会让 `plugin.load` 失败（避免 Java 部分装上、native 部分没装上）。
- 入口符号默认 `albatross_plugin_entry`；自定义时在插件构造器里改
  `nativeEntrySymbol`。`AlbatrossPlugin.libPath` 由 `DynamicPluginManager` 自动填
  （完整 so 路径），自定义加载链路可手工设置；为空时按 `lib<libName>.so` 在 maps 里找。
- 幂等：`--reload`（同内容）会再走一次 `plugin.load`（入口会被再调一次）；so 卸不掉，
  入口里注册 RPC 要幂等（`overwrite=true` 或先判已注册）。
- **零 ClassLoader 装载（Route A）下的 so 加载**：插件类 define 进一个既有 loader（不是新建的插件 loader），
  没有"插件 loader"那条 `librarySearchPath` —— 基类 `load()` 默认按**绝对路径**
  `System.load(libPath)`（`libPath` 由 `DynamicPluginManager` 填），不再依赖
  `System.loadLibrary(短名)`。只有你自己覆写了 `loadLibrary(String)` 时才走你的实现。
- **插件拿不到自己的 Resources/Assets**：没有"插件 dex 作为 zip"的 loader 了（`DexClassLoader`
  那条路才有 `getResource*`）。插件 UI 请放在独立安装的插件 APK 里（Manager 形态）。
- 16KB 页设备：so 加 `-Wl,-z,max-page-size=16384`。
- 验证：注入后**真调一次**经 JNI 桥的 RPC 方法（链路 Java 声明 → JNI → 已加载 so 副本的
  符号解析），通了才算整条链生效。

## 构建（两条路，按需要选）

| | 全局 `albatross build-plugin` | gradle |
|---|---|---|
| 需要 gradle 模块 | 否（源码放任意目录） | 是 |
| 增量 | `build-plugin` / `inject --plugin <源码>`：默认内容指纹（`--no-cache`/`--rebuild` 关闭） | gradle |
| gradle 依赖自动累积 | 是（读 `build.gradle(.kts)` 的 `project(...)`；`implementation`/`api` 编进 dex，`compileOnly` 只进 classpath；`--no-gradle-deps` 关） | 是 |
| `res/` | 不支持（无 R.java） | 完整 |
| Kotlin/AIDL/编译期多 dex | 不支持 | 支持（运行期加载 APK 多 dex 本来都支持） |
| 插件类识别 | class 扫描 + manifest；写 `<output>.json` | manifest（Manager 用） |
| 产物 | 任意路径 `.dex`（+ sidecar） | APK / release dex |

### 路径 A（默认）：全局 CLI —— 零配置、可在任意目录

前提：`albatross doctor` 正常（`albatross-server` 已 pip 全局安装；自带 `_resources/jar/albatross.jar`，
含 annotation/core/server/app_agent_lib/agent_lib_common/ocean 的 compileOnly 类）。

```bash
albatross build-plugin <源码目录|单个.java> [-o OUT.dex]
albatross build-plugin <源码目录> --json       # output/classes/plugin_classes/plugin_class/sidecar/tools
albatross build-plugin <源码目录> --dry-run    # 只打印 javac + d8 命令
albatross build-plugin <源码目录> --require-plugin-class   # 识别不到入口类就失败

# 更短：注入时直接给源码目录/单文件，自动编译+识别类+缓存后注入
albatross inject <包名> --plugin <源码目录> --mode attach|launch
```

- `source`：目录（递归收集 `.java`，跳过 `build/.git/.gradle/.cxx` 等）、单个 `.java`、
  `.jar/.apk/.zip`（取其中的单个 dex，或对 class 跑 d8）或 `.dex`（原样复制）。
- 默认输出：目录 `foo/` → 同级 `foo.dex`；单文件 `A.java` → `A.dex`；`-o` 指向目录时在其下生成。
- 工具链全自动探测（`javac`/`JAVA_HOME`/SDK `platforms/android-*.jar`/build-tools 里最高的 `d8`）；
  也可显式 `--android-sdk/--android-platform/--build-tools/--android-jar/--javac/--d8/--java-home`。
- 额外依赖：`--classpath`（可重复或 `:` 分隔，支持 `.jar/.aar/目录`）；`--framework-source`
  （任意 Java 源码目录，一起编进 dex）；`--resource DIR` 指向含 `jar/*.aar` 的 payload。
- **发布命名空间**：发布构建可以把框架的包段和类简单名整体随机化（如 `kq7m.zz9pr2`）。插件作者**仍然按 `import qing.albatross.*` 写**：
  `build-plugin` / `inject --plugin <源码>` 在 javac 前自动把框架子包段/类名改写成目标命名空间
  （`Configuration.namespace`，或显式 `--namespace PKG`），**插件作者自己的类名也会按同一规则
  映射**（包在 `qing.albatross.*` 下时包段一起变；外部包只变类名）；`@TargetClass(className =
  "qing.albatross.demo.X")` 这类**目标 app 的类名/进程名保持原样**。预编译 dex/APK 的类名在编译时
  就固定了，命名空间不匹配会被直接拒绝（报错提示从源码重编），不会等到设备上 `NoClassDefFoundError`。
  **堆栈里的随机类名怎么判断/反查见 `troubleshooting.md` §5.1。**
- **按次注入命名空间（B 档）**：`albatross inject --namespace <ns>` / `--random-namespace` 会在
  **推送前**用主机侧 dex 重建器把 app agent dex + 插件 dex 一起重写（不重编译、不重打 APK）。
  所以预编译插件 dex/APK 也能跟着换名（源码不用动）；带 `.so` 的插件（`--plugin-lib`）自动走
  **保守模式**——只改对框架类的引用、保留插件自身类名，`Java_<pkg>_<cls>_<method>` 静态导出不会
  失配。边界（同进程只能一个命名空间、换名要 `--restart`）见 `references/inject-and-rpc.md`
  「按次注入命名空间」。
- **Gradle 工程依赖自动识别**（默认开）：向上找最近的 `settings.gradle(.kts)`，解析 `include(":x")`
  与 `project(":x").projectDir`，再读插件模块自己的 `build.gradle(.kts)` 里的 `project(...)` 依赖
  （Kotlin/Groovy DSL 都认）：
  - `implementation` / `api` / `runtimeOnly`（含 `debug*`/`release*` 变体）→ 递归把模块的
    `src/main/java` **编进这个 dex**（模块间互相依赖也按同样规则递归，`--no-gradle-deps` 才关）；
  - `compileOnly` / `compileOnlyApi` / `provided` → 只在 javac classpath 上（运行时由框架/host 提供），
    且仅当这些类**不在**现有 classpath（`albatross.jar` 等）里时才从源码编一份临时 classes 目录，
    不会进 dex；
  - `test*`/`androidTest*`/`kapt`/`ksp`/`annotationProcessor` 忽略；字符串依赖（`"g:a:v"`）忽略。
  `build-plugin` 会打印 `gradle deps (bundled|compileOnly): ...`，`--json` 里是 `gradle`
  （`bundled`/`classpath`/`missing`/`compiled`/`flat_dirs`）。settings 不在插件模块上方（或依赖声明在别的
  构建根）时用 `--gradle-settings <settings.gradle(.kts)>`；解析不到的模块名会打印
  `gradle deps (not in settings): ...`，若它是 `implementation` 依赖则 javac 报缺包时一并提示。
- **`flatDir` 仓库自动进 javac classpath**：从 `settings.gradle(.kts)` / 根 `build.gradle(.kts)` 解析
  `flatDir { dirs(...) }` 与 `flatDir.dirs(...)`（认 `dirs("libs")`、`dirs(file("x"))`、
  `File(rootDir.parentFile, "resource/jar")`、`val x = ...; dirs(x)` 变量引用、groovy `dirs 'libs'`），
  其中的 `*.jar` 与 AAR 内 `classes.jar` 排在 CLI 自带 `albatross.jar` **之前**。工程把框架模块指到
  另一棵源码树时（如 `albatross-java` 的 `../resource/jar`），这就是与源码配套的框架类；否则资源 jar
  覆盖不全触发源码编依赖时会报跨版本 `cannot find symbol`（`FieldDef<AppBindData>.appInfo` 这类）。
  这些工件内容进缓存指纹，换 AAR 会重编。
- `--min-api` 默认 26、`--java-version` 默认 8（**下限**：每个经 `project(...)` 参与编译的模块按
  自己 `build.gradle(.kts)` 的 `sourceCompatibility` 编——`libs.versions.javaVersion.get()` 会查
  `gradle/libs.versions.toml`；框架模块是 Java 17，若声明在根级 `subprojects {}` 里看不到，
  javac 的 `use -source N or higher` 会触发一次自动升级重试）；`--debug` 保留调试信息。
- 显式覆盖入口类：`--plugin-class a.b.X`（跳过自动识别/覆盖 manifest，`plugin_class_source=explicit`）。
- 迭代缓存：`build-plugin`（默认）与 `inject --plugin <源码>` 都复用内容寻址 dex（源码/classpath/工具链/`--no-metadata`/Gradle `project(...)` 依赖 指纹，未变直接命中；依赖只算参与编译的 Java 源——README/单测/res 改动不重编，Java 源改动会；给依赖 main 源集加 Kotlin/AIDL 也会换指纹；`--rebuild` 强制、`--no-cache` 关闭复用；目录 `~/.cache/albatross/plugin-dex`，`ALBATROSS_PLUGIN_CACHE` 覆盖）。`--plugin-class` 只是入口类选择、不影响 dex 内容，改类名不会触发重编（命中后校验该类在 dex 里）。缓存自动修剪：同一源码保留最近 5 份（`ALBATROSS_PLUGIN_CACHE_KEEP`），超过且 1 小时未用（`ALBATROSS_PLUGIN_CACHE_MIN_AGE`）的旧指纹删除，`KEEP=0` 关闭。`-o out.dex` 走缓存后复制到输出（省略 `-o` 时复制到源旁的默认路径）；`--no-metadata`/`--require-plugin-class` 与 `--android-sdk/--javac/--d8` 等工具链参数在 cache/source 路径都生效。
- Python 侧同样直接传源码：`device.attach(pkg, "<源码目录>")`、`device.register_plugin("<源码目录>")`、`device.launch_fast(pkg, "<源码目录>")`；需要 classpath/min-api 时传 `PluginSource(path, classpath=(...), min_api=26)`。显式构建/拿 dex 用 `albatross.prepare_plugin(source)`。
- **不生成 R.java/BuildConfig**：源码里引用 `R.` 会编不过（回路径 B）。
- **不读外部 Maven 依赖**：`implementation("g:a:v")` 这类坐标无法离线解析，用 `--classpath`
  传对应 jar（工程内 `project(":x")` 依赖会自动处理，见上）。
- **插件类自动识别**：编译后扫描 `.class` 的 superclass 链（直到 `qing/albatross/agent/AlbatrossPlugin`，也会沿 `--classpath`/`--framework-source` 提供的基类继续解析），并从附近的 `AndroidManifest.xml` 读 `plugin_class`；成功时打印 `plugin class: ...`，同时写 `<output>.json`。`albatross inject --plugin <dex>` 不传 `--plugin-class` 时会读这个 sidecar（仅当恰好一个入口类；sidecar 带 dex sha256，dex 被替换后会报 stale 并拒绝，防止注错类）；`--require-plugin-class` 让识别失败直接报错，`--no-metadata` 关掉 sidecar。`inject --dry-run` 会做 `class_check`（人类输出 `class: found`，JSON 是 `"class_check": "found"`）。**需要含该功能的版本**（4.2.0+；更稳的判据是 `albatross build-plugin --help` 里能看到 `--require-plugin-class`/`--no-metadata`）。

> 版本漂移：CLI 自带的 `albatross.jar` 是**安装 wheel 时**的快照。框架加了新注解/API 后
> CLI 编译会报缺符号，从本仓重建并重装：
>
> ```bash
> cd <AlbatrossServer 仓 checkout>
> python3 script/build_wheel.py            # payload 默认取本仓 resource/（或 --resource 指定）
> pip install --force-reinstall dist/albatross_server-*.whl
> albatross --version    # 应与 albatross-python/albatross/__init__.py 的 __version__ 一致
> ```

### 路径 B：gradle（要 APK / 资源 / 多 dex 时）

前置——**先确认这三样，否则 gradlew 会报看不懂的错**：

- **JDK**：gradle 构建依赖 `JAVA_HOME`（JDK 17+；Android Studio 自带的 `jbr` 也可以）。
- **SDK 路径**：`albatross-java/local.properties` 的 `sdk.dir`（Android Studio 打开工程时会自动生成）。
- **版本号**：统一走版本目录 `gradle/libs.versions.toml`（`compileSdk=34 / minSdk=26 / targetSdk=34 / javaVersion=VERSION_17`），新模块照 `plugin_demo` 从 `libs.versions.*` 取；首次构建需要联网拉依赖。

```bash
cd albatross-java
./gradlew :你的模块:assembleDebug
./gradlew :你的模块:assembleRelease
# → 你的模块/build/outputs/apk/{debug,release}/...
#   注意:release 不一定有裸 .dex——那是部分模块的产物,别当通用约定
```

产物**自检**（只 `ls` 看文件在不在是不够的——推个空包/旧包上去，注入失败还没有明确报错）：

```bash
APK=你的模块/build/outputs/apk/debug/xxx-debug.apk
# ① 插件 meta-data:APK 里的 AndroidManifest 是二进制 AXML,字符串池是 UTF-16 → 必须 strings -el
unzip -p "$APK" AndroidManifest.xml | strings -el | grep -E '^albatross_plugin$|^plugin_class$'
# ② 插件类真的在包里:**debug APK 是多 dex(classes.dex + classes2.dex…),要遍历,只看 classes.dex 会误判**
for d in $(unzip -Z1 "$APK" | grep -E '^classes[0-9]*\.dex$'); do
  unzip -p "$APK" "$d" | strings | grep -q 'plugin/app/DemoPlugin' && echo "$d 含插件类"
done
```

### 裸 dex 产物自检

dex 头 + 插件类描述符在 dex 字符串表里（够拦"推个空包/旧包"）：

```bash
head -c4 /tmp/myplugin.dex                        # 应为 dex\n
strings /tmp/myplugin.dex | grep 'qing/example/MyPlugin'
cat /tmp/myplugin.dex.json                        # build-plugin 写的 sidecar：plugin_class/plugin_classes
albatross inject <pkg> --plugin /tmp/myplugin.dex --dry-run --json
# JSON 里 "class_check": "found" 才算类真的在 dex 里（不碰设备；人类输出是 class: found）
```

最终判定仍然是**注入后真调一次插件的便宜 API**（见 inject-and-rpc.md 的"照抄可跑的最小流程"）——上面两条只保证"推上去的不是空包/旧包"。

**反检测下从内存加载**：开了 `FLAG_ANTI_DETECTION` 时，`/data/` 下的插件（裸 dex 或 APK/JAR）都会读进匿名内存、由 `InMemoryDexClassLoader` 定义类，不在 ART 的文件加载/缓存链路上留痕迹；APK 里可能有多个 `classes*.dex`（AGP 默认 deflate 压缩），native 侧会全部解出并按序号顺序一起交给同一个 ClassLoader。失败（zip64、加密 zip、构建不带 zlib 等）自动回退普通 `DexClassLoader`，Albatross 日志里留一行 `fallback to DexClassLoader`。AlbatrossAndroid demo 的 `MemoryDexTest` 用自身多 dex APK 验证末尾 dex 的类也能加载。

**引擎两种都吃**：注入时直接把 `.apk` 路径传给 `register_plugin`/`attach`；也可以用 release 变体产出的**裸 dex**（gradle 的 release dex 是真正的 Dalvik dex，体积比 APK 小、不含资源，验证性质的注入用它更省事）。release 变体 `isMinifyEnabled = false`，不混淆（混淆会破坏 manifest meta-data 与反射加载）。

## 插件仓库（发布 / 安装 / 按名注入）

仓库是静态目录：`index.json` + `plugins/<name>/<version>/<name>-<version>.zip`；任何静态
托管都能当中心，CLI 也接受本地目录/`file://`。协议细节（schema、安全校验、Manager
广播）见 `albatross-cli` skill 的插件仓库部分。

```bash
# 发布（源码自动 javac+d8；也可 --dex/--apk 直接收 CI 产物）
albatross plugin publish myplugin/src --name my-plugin --version 1.0.0 --repo ./repo
albatross plugin publish --dex out/x.dex --lib arm64-v8a:libs/arm64-v8a/libx.so \
  --name x --version 1.0.0 --repo ./repo

# 仓库只放 index.json：bundle 托管在 Releases/CDN（--bundle-url 绝对 URL，zip 写到 --bundle-out）
albatross plugin publish myplugin/src --name my-plugin --version 1.0.0 --repo ./repo \
  --bundle-url https://github.com/u/r/releases/download/v1.0.0/my-plugin-1.0.0.zip \
  --bundle-out dist/my-plugin-1.0.0.zip

# 配置仓库 + 安装到本地（~/.albatross/plugins）
albatross repo add official https://example.com/albatross-plugins/index.json
albatross plugin list --available
albatross plugin install my-plugin            # 或 my-plugin@1.0.0
albatross plugin info my-plugin

# 不经仓库装单个插件：bundle 直链 / 本地目录 / GitHub 归档 / git 仓库
albatross plugin install https://host/x.zip
albatross plugin install ./myplugin-dir        # 目录里要有 plugin.json + 已构建产物
albatross plugin install 'https://github.com/u/p#v1.0.0' --path plugins/foo

# 直接装源码目录 / 裸 dex（缺省无需 plugin.json：自动编译并合成 manifest）
albatross plugin install ./myplugin/src --name my-plugin --version 1.0.0
albatross plugin install ./deepseek            # 名字取目录名、版本 1.0.0
albatross plugin install out/my-plugin.dex     # 入口类读 out/my-plugin.dex.json
albatross plugin install ./deepseek --force    # 同版本内容变了要 --force

# 按名字注入（默认已装最高版本；存在的路径仍按路径处理）
albatross inject com.example.app --plugin my-plugin
albatross inject com.example.app --plugin my-plugin@1.0.0
albatross inject com.example.app --plugin plugin:my-plugin   # 强制按名字解析
```

- 本地库：`ALBATROSS_PLUGIN_HOME`（默认 `~/.albatross/plugins`）下 `<name>/<version>/`
  保存 `plugin.json`、`plugin.dex`(+sidecar)、可选 `plugin.apk` / `lib/<abi>/*.so`；
  安装原子、sha256 校验、并发 `flock`；同版本不同内容要 `--force`。
- **源码目录/裸 dex 直接装**：目录没有 `plugin.json` 时，`plugin install` 会按
  `build-plugin` 的同一套（含 gradle `project(...)` 依赖、默认内容指纹缓存）编译，再合成 manifest：
  `--name` 缺省取目录名、**`--version` 缺省读模块 `build.gradle(.kts)` 的 `versionName`**
  （没有就取顶层 `version`，都没有/不是合法版本号才回落 `1.0.0`；`--version` 显式指定优先）、
  入口类取 sidecar/自动识别（都没有则报错，用 `--plugin-class`）；裸 `.dex/.apk` 同理，
  类名读 `<artifact>.json`，版本只有 `--version` 能给。目录里**有** `plugin.json` 时以
  manifest 为准，`--name/--version` 会被拒绝。
- **AndroidManifest 的 `plugin_*` meta-data 会成为 plugin.json 的元信息**（与 AlbatrossManager
  读 APK 的口径一致）：`plugin_description`→`description`、`plugin_author`→`author`、
  `plugin_support`→`support`（`plugin_class`→入口类、`plugin_name`→显示名，仅记录在
  `<dex>.json` 的 `manifest` 里，**不改仓库名/安装名**）；`build-plugin` 会把它们写进
  `<dex>.json`，所以 `plugin install <裸 dex>` 也能拿到。显式 `--description/--author/--support`
  优先，`plugin info` 会打印。
- index 缓存 `~/.cache/albatross/plugin-repos`（TTL 300s）；多仓库按 priority 合并，
  同名同版本摘要冲突必须 `--repo NAME`。网络失败回退缓存，`--offline` 只用缓存。
- Manager 也吃同一份仓库：插件页右上角仓库按钮，或广播
  `SET_PLUGIN_REPO` / `PLUGIN_REPO_LIST` / `INSTALL_PLUGIN_FROM_REPO`。
  有 `plugin.apk` 走 APK 安装（完整插件能力）；只有 dex 时以 `repo:<name>` 注册，
  纯 hook、没有配置界面。
- 仓库协议 v1 只做 HTTPS + sha256 完整性（没有签名）；bundle 是 zip，解包只接受
  `plugin.json`/`plugin.dex`/`plugin.apk`/`lib/<abi>/*.so` 白名单条目。
- `bundle.url` 可以是**绝对 http(s)/file URL**：index.json 放 git、zip 放 Releases/CDN，
  仓库里就不用提交构建产物；sha256/size 照样校验（Manager 接受 http/https，不接受 file）。
  仓库内相对路径仍然是默认写法。
- git URL 不调用 git 二进制：GitHub/GitLab 走 HTTPS 源码归档，解压后找根目录/深度 ≤2
  的 `plugin.json` 或唯一 bundle zip；多个候选用 `--path`，tag/branch 用 `#ref` 或
  `--ref`。目录/归档里必须是已构建好的产物（不会自动编译）。

## native 方法与 RPC 桥（register_api）

插件里声明的 native 方法可以由**进程内的 so 实现**，并通过 RPC 暴露给宿主机：

```java
public interface DemoApi {
  String stringTest(String a, String b, int c, String d, String temp);
}
```

```python
# 把 DemoApi.string_test 绑定到 libx.so 的 getStringTest 符号，之后可直接当 RPC 调
r = app_client.register_api(DemoApi, 'string_test', 'libx.so', 'getStringTest')
if r is not False:
    app_client.flush_api()                       # 提交注册表
    out = app_client.string_test('a', 'b', 123, 'd', '/temp')
```

参数/返回值签名由 python 侧 `@rpc_api` 声明的类型自动推导（`register_api` 读 `cls.register_apis`），传递规则与普通 RPC 一致（String/基本类型/JSON 字符串）。

## 插件配置界面与动态配置

manifest 里带 `LAUNCHER` + `qing.albatross.PluginConfig` action 的 Activity（插件自己实现，见 `plugin_demo/PluginActivity.java`）提供两个用途：

1. 手机上直接打开配置插件（改地址/开关等），不需要连电脑；
2. AlbatrossManager 等宿主 App 用 `qing.albatross.PluginConfig` action 拉起它做配置界面。

配置改动的下发回调是 `onConfigChange(String config, int flags)`（基类已实现为更新 params/flags 后调 `parseParams`）——插件只需实现 `parseParams` 解析新配置，运行时改参数即生效。纯脚本驱动的插件可以不写 Activity，用 `onConfigChange`/`disable()`/`enable()` 由 RPC 控制即可。

## AndroidManifest.xml 的 meta-data

| 名称 | 作用 |
|---|---|
| `albatross_plugin` | 必须为 `"true"`，框架据此识别插件 APK |
| `plugin_name` | 插件显示名 |
| `plugin_class` | 插件主类全限定名，注入时加载它 |
| `plugin_description` / `plugin_author` | 元信息 |
| `plugin_support` | `"system_server"` 表示这是 system_server 插件——**只有 AlbatrossManager 安装 APK 时读取**；`load_system_plugin` 不读 manifest，裸 dex 可不写 |
| `plugin_isolate` | 个别插件声明过它，但框架与 python 库中未找到消费方——新插件不要盲目照抄 |

带 LAUNCHER + `qing.albatross.PluginConfig` action 的 Activity 可选——手机上装这个 APK 后可在界面里配置插件参数；纯脚本驱动可以不写。

## Plugin 主类

```java
public class DemoPlugin extends AlbatrossPlugin implements DemoApi {
  static DemoPlugin plugin;   // hook 类里拿引用用

  public DemoPlugin(String libName, String argString, int flags) {
    super(libName, argString, flags);   // 构造器签名必须一致，框架反射调用
    plugin = this;
  }

  @Override
  public boolean load(UnixRpcInstance agent) {
    agent.registerApi(this, DemoApi.class);  // 注册 RPC API
    return super.load(agent);                // 里头会调 parseParams
  }

  @Override
  public boolean parseParams(String params, int flags) {
    // 注入时传进来的字符串参数（CLI 的 --plugin-params），启动即生效的配置写这里
    return true;
  }

  @Override
  public void beforeApplicationCreate(Application application) {
    Albatross.hookClass(ActivityH.class);    // 装 hook 的常规位置
  }
}
```

## 生命周期回调与时机

`AlbatrossPlugin` 的回调（都有防重入的 `xxxCalled` 标记，只补调一次）：

| 回调 | 含义 | 装 hook 位置？ |
|---|---|---|
| `load(UnixRpcInstance agent)` | 加载即调用，注册 API | 注册 API 用；此时 Application 可能还没建 |
| `parseParams(params, flags)` | `super.load()` 里调用 | 解析注入参数 |
| `beforeNewApplication(cl, className, context)` | Application 对象创建之前 | ✅ 需要赶在 app 类加载前生效时 |
| `afterNewApplication(application)` | Application 对象创建之后、onCreate 之前 | |
| `beforeApplicationCreate(application)` / `afterApplicationCreate(application)` | `Application.onCreate` 前/后 | ✅ 最常用的装 hook 位置 |
| `onAttachSystem(application)` | system_server 插件专用（见 system-server.md） | ✅ system 插件装 hook 的位置 |
| `onConfigChange(config, flags)` / `unload()` / `disable()` / `enable()` | 动态启停 | |

**attach 与 launch 下回调时序不同**（`app_agent_lib` 的 `AppInjectAgent.java`）：

- **launch（早）**：agent 在 app 冷启动时就位，`beforeNewApplication` 在 `Instrumentation.newApplication` 之前被调——app 的 `attachBaseContext`、`onCreate`、静态初始化都还没跑，hook 全程有效。
- **attach（晚）**：app 已在运行，`appendPlugin` 发现 `currentApplication() != null`，**立刻按顺序补调全部回调**（beforeNewApplication → afterNewApplication → beforeApplicationCreate → afterApplicationCreate）。此时 app 早期逻辑早已执行完，只能影响后续调用。

插件里永远用 `Albatross.currentApplication()` 拿 Application（构造/回调里传进来的参数优先），不要自己缓存 Context。

## Api 接口（RPC 约定）

```java
public interface DemoApi {
  // 普通 RPC：python 侧调用。方法名 camelCase ↔ python snake_case 自动转换
  boolean init();
  String dumpui(boolean onlyVisible, boolean mainthread);
  void setRule(String pkg, String rule) throws RpcException;  // 抛 RpcException 可带结构化错误

  // 服务端主动推送（插件 → python），方法体是 native，由框架实现
  @Broadcast
  void activityShow(String activityName, int aid);
}
```

规则与惯例：

- **命名**：Java 侧 `locationAudit`，Python 侧声明 `@rpc_api def location_audit(...)`（camelCase ↔ snake_case 自动转换）。
- **类型**：基本类型、String、一维数组直接映射；复杂结构返回 JSON 字符串（序列化成 map/JSON 后返回）。
- **错误**：业务失败建议抛 `RpcException`（可 `put(k, v)` 带上下文），比返回 null 好排查。
- **native 方法**：`public native void send(String msg)`、`log(String)` 来自基类，直接可用；`@Broadcast` 方法声明为 native，框架把调用转发到宿主机。
  - 这些被代理的方法（服务端 `@Broadcast` 触发点、客户端发请求的 RPC 方法）**必须**声明 `native`：框架把它们的 quick entry 改写成 stub，方法体永远不执行；写成普通 Java 方法时，方法体一旦被 AOT/JIT 内联进调用方（或调用方在注册前就编好了内联副本），stub 就被绕过、广播/请求**静默不触发**，误调用还只会返回假值。`native` 没有可内联的代码，装钩失败时调用会以 `UnsatisfiedLinkError` 响亮失败。`UnixRpcServer.registerApi` / `UnixRpcClient.registerApi` 会在注册时直接抛 `... must be native` 拒绝反例。
  - **订阅方**（`UnixRpcClientInstance`）侧的 `@Broadcast` 回调相反，必须是普通 Java 方法（方法体真要执行；`UnixRpcClient.registerApi` 对 native 抛 `rpc broadcast method ... should not be native`）。
  - 服务端**非** broadcast 的 RPC 实现也是普通 Java 方法（它是真的被调用的实现，不是 stub）。
- **线程**：RPC 方法在插件的 RPC 线程执行。碰 UI 必须切主线程：`Albatross.getMainHandler().post(...)`，别在 RPC 线程直接摸 View。
- **python 侧**：声明 `AppClient` 子类，用 `@rpc_api` 装饰同名 snake_case 方法即可调用（见 references/inject-and-rpc.md）。

## 参数注入链

`device.attach(..., plugin_params="...", plugin_flags=...)` → 插件构造器 → `parseParams`。
约定俗成的格式：简单值直接传字符串；多配置传 JSON（在 `parseParams` 里解析，复杂插件可按 key 分节）；flag 位（`FLAG_VPN_HIDE=1` 等）用 plugin_flags。要持久化的配置（下次注入自动生效）落盘到 `context.getDataDir()` 下的 txt，启动时 `parseParams` 里读回。

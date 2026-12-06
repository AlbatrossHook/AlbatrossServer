# injector 侧 agent：类名/入口由 injector 按名字加载，插件回调也按成员名使用。
-keep class qing.albatross.app.agent.** { *; }
-keep class qing.albatross.plugin.** { *; }
# app_agent_lib 对 ocean 是 compileOnly：只用 host-mode（不注入、不 trace）的消费方
# 可能不打包 ocean，R8 会因 AppInjectAgent/JavaMethodTrace 引用 tracker 报 missing class。
-dontwarn qing.albatross.tracker.**

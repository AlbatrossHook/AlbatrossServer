# AlbatrossPlugin/DynamicPluginManager/PluginMessage/AppHostAgent：插件 dex 由消费方
# 在运行时动态加载（不在 R8 的图里），类名、成员名都按名字使用；host-mode 还会从
# 宿主进程直接调用 AppHostAgent。
-keep class qing.albatross.agent.** { *; }

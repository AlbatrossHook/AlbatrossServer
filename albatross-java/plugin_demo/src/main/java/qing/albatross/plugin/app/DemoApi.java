package qing.albatross.plugin.app;

public interface DemoApi {

  void toastMsg(String msg);

  /** 进程内框架包前缀（`<ns>.`）: 改名构建冒烟用它断言运行时命名空间推导。 */
  String frameworkPrefix();
}

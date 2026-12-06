package qing.albatross.android.system_server.hook;

import android.content.pm.PackageInfo;

import java.util.HashMap;
import java.util.Map;

import qing.albatross.annotation.MethodHookBackup;
import qing.albatross.annotation.TargetClass;
import qing.albatross.core.Albatross;
import qing.albatross.exception.AlbatrossErr;
import qing.albatross.reflection.FieldDef;


/**
 * {@code Settings.Secure.ANDROID_ID} 出口：按调用方 uid 返回 setAppAndroidId 设置的投影值。
 *
 * <p>实现方式是 hook {@code SettingsProvider.getSsaidSettingLocked}：命中 android_id 的
 * 请求时把返回 Setting 对象的 default/value 字段都改写成投影值。字段偏移用
 * {@link FieldDef}（运行期反射）读，不依赖 AOT 编译形态。
 */
@TargetClass(className = "com.android.providers.settings.SettingsProvider")
public class SettingsProviderH {

  public static Map<Integer, String> android_id_maps = new HashMap<>();

  @TargetClass
  static class SettingH {
    public static FieldDef<String> defaultValue;
    public static FieldDef<String> value;
  }

  @MethodHookBackup
  private static SettingH getSsaidSettingLocked(Object self, PackageInfo callingPkg, int owningUserId) {
    SettingH settings = getSsaidSettingLocked(self, callingPkg, owningUserId);
    if (settings == null)
      return null;
    int uid = callingPkg == null ? -1 : callingPkg.applicationInfo.uid;
    String android_id = uid < 0 ? null : android_id_maps.get(uid);
    if (android_id == null)
      return settings;
    if (SettingH.defaultValue == null) {
      try {
        Albatross.hookClass(SettingH.class, settings.getClass());
      } catch (AlbatrossErr e) {
        Albatross.log("setting err", e);
      }
    }
    if (SettingH.defaultValue != null) {
      SettingH.defaultValue.set(settings, android_id);
      SettingH.value.set(settings, android_id);
    }
    return settings;
  }
}

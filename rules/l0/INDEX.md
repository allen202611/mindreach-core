# L0 规则索引

共 161 条。由上表生成，勿手改（改规则后重跑 `tools\l0_build.py`）。

| id | 标题 | 优先级 | 风险 | 步骤 | 验收 | 前置 | 出处 | 文件 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `app.app.exit` | 退出当前 Office 应用（ALT+F4） | 50 | medium | 2 | window_gone | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 92_apps.json |
| `app.browser.address` | 浏览器地址栏输入网址（ALT+D） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.back` | 浏览器后退（ALT+←） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.find` | 页面内查找（CTRL+F） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.forward` | 浏览器前进（ALT+→） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.home` | 回到浏览器主页（ALT+HOME） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.reload` | 刷新当前页面（F5） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 92_apps.json |
| `app.browser.tab.close` | 关闭当前标签页（CTRL+W） | 50 | low | 2 | window_gone | 0 | https://support.google.cn/chrome/answer/157179 | 92_apps.json |
| `app.doc.close_doc` | 关闭当前文档（CTRL+W） | 50 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/word/keybo | 92_apps.json |
| `app.doc.print` | 打印当前文档（CTRL+P） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/word/keybo | 92_apps.json |
| `app.doc.save` | 保存当前文档（CTRL+S） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/word/keybo | 92_apps.json |
| `app.doc.undo` | 撤销上一步操作（CTRL+Z） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/excel/keyb | 92_apps.json |
| `app.excel.open` | 启动 Microsoft Excel | 50 | low | 2 | process | 1 | https://support.microsoft.com/zh-cn/accessibility/excel/keyb | 92_apps.json |
| `app.notepad.save` | 保存记事本内容（CTRL+S） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/windows/apps/help-in-not | 92_apps.json |
| `app.notepad.save_as` | 记事本另存为（F12） | 50 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/windows/apps/help-in-not | 92_apps.json |
| `app.ppt.open` | 启动 Microsoft PowerPoint | 50 | low | 2 | process | 1 | https://support.microsoft.com/zh-cn/accessibility/powerpoint | 92_apps.json |
| `app.weixin.close` | 关闭微信窗口（ALT+F4） | 50 | medium | 2 | window_gone | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 92_apps.json |
| `app.weixin.send` | 给微信会话发送消息（高风险，二次确认闸） | 50 | high | 3 | window | 0 | https://pc.weixin.qq.com/ | 92_apps.json |
| `app.word.open` | 启动 Microsoft Word | 50 | low | 2 | process | 1 | https://support.microsoft.com/zh-cn/accessibility/word/keybo | 92_apps.json |
| `apps.cherrystudio.launch` | 启动 Cherry Studio | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：实际安装在 C:\Program Files\Cherry Studio\Cherr | 70_apps.json |
| `apps.crystaldiskinfo.launch` | 启动 CrystalDiskInfo | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\CrystalDiskI | 70_apps.json |
| `apps.doubao.launch` | 启动豆包 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Users\13069\AppData\Local\ | 70_apps.json |
| `apps.douyin.launch` | 启动抖音 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files (x86)\ByteDa | 70_apps.json |
| `apps.huorong.launch` | 启动火绒安全软件 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\Huorong\Sysd | 70_apps.json |
| `apps.potplayer.launch` | 启动 PotPlayer | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\DAUM\PotPlay | 70_apps.json |
| `apps.qq.launch` | 启动 QQ | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\Tencent\QQNT | 70_apps.json |
| `apps.sevenzip.launch` | 启动 7-Zip 文件管理器 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\7-Zip\7zFM.e | 70_apps.json |
| `apps.vlc.launch` | 启动 VLC 媒体播放器 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\VideoLAN\VLC | 70_apps.json |
| `apps.vscode.launch` | 启动 Visual Studio Code | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Users\13069\AppData\Local\ | 70_apps.json |
| `apps.weixin.launch` | 启动微信 | 50 | low | 2 | process | 1 | 本机只读核实 2026-12-19：开始菜单快捷方式目标指向 C:\Program Files\Tencent\Weix | 70_apps.json |
| `browser.tab.new` | 新建浏览器标签页（CTRL+T） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 60_browser.json |
| `browser.window.incognito` | 无痕/InPrivate 新窗口（CTRL+SHIFT+N，Chrome/Edge） | 50 | low | 2 | window | 0 | https://support.google.cn/chrome/answer/157179 | 60_browser.json |
| `browser.window.new` | 新建浏览器窗口（CTRL+N） | 50 | low | 2 | window | 0 | https://support.google.cn/chrome/answer/157179 | 60_browser.json |
| `core.explorer.open` | 打开文件资源管理器（WIN+E） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 00_core.json |
| `core.runbox.open` | 打开运行框（WIN+R） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 00_core.json |
| `core.screenshot.full` | 全屏截图并保存（WIN+PRTSCN） | 50 | low | 2 | file | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 00_core.json |
| `core.screenshot.region` | 区域截图（WIN+SHIFT+S 打开截图工具） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 00_core.json |
| `core.settings.open` | 打开设置（WIN+I） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 00_core.json |
| `desktop.show` | 回到桌面（WIN+D，仅干跑，不实跑） | 50 | low | 2 | process | 0 | 为语音层新增，日期 2026-12-20；快捷键 WIN+D 见 Microsoft 键盘快捷键文档（https://s | 80_media.json |
| `dlg.ad.close` | 关闭广告/推广弹窗（ESC） | 50 | low | 1 | window_gone | 0 | https://support.microsoft.com/zh-cn/edge/keyboard-shortcuts- | 93_dialogs.json |
| `dlg.confirm.danger` | 危险操作确认框识别（交确认闸，不代点） | 50 | high | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.filedialog.filename` | 文件对话框输入文件名 | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.filedialog.overwrite` | 覆盖/替换确认弹窗识别（停手，不代点） | 50 | high | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.filedialog.path` | 文件对话框输入路径（F4 选地址栏） | 50 | low | 3 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.login` | 登录框识别（不代填密码，停下交人） | 50 | high | 2 | window | 0 | https://support.microsoft.com/zh-cn/accounts-billing/manage/ | 93_dialogs.json |
| `dlg.notepad.exit_confirm` | 记事本退出未保存确认识别（停手不代点） | 50 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/windows/apps/help-in-not | 93_dialogs.json |
| `dlg.permission.privacy` | 权限/隐私请求识别（停手，不代同意） | 50 | high | 2 | window | 0 | https://support.microsoft.com/zh-cn/windows/apps/app-permiss | 93_dialogs.json |
| `dlg.system.prompt` | 系统错误/提示弹窗识别（停手留证） | 50 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.update.remind` | 关闭更新提示（ESC） | 50 | low | 1 | window_gone | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `dlg.warning` | 警告框识别（停手留证） | 50 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 93_dialogs.json |
| `edit.notepad.input_text` | 在记事本里输入指定文字（槽位回读） | 70 | low | 6 | clipboard | 0 | https://support.microsoft.com/zh-cn/windows/apps/help-in-not | 50_edit.json |
| `edit.save_as` | 另存为（当前窗口） | 50 | medium | 1 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 50_edit.json |
| `files.item.copy_path` | 复制选中项路径（CTRL+SHIFT+C） | 50 | low | 2 | clipboard | 0 | 本机实测 2026-12-19（Windows 11 26300 资源管理器选中项后 CTRL+SHIFT+C 复制路径 | 40_files.json |
| `files.item.properties` | 查看选中项属性（ALT+ENTER） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 40_files.json |
| `files.items.select_all` | 全选当前文件夹里的所有项目（CTRL+A，用复制路径回读） | 55 | low | 3 | clipboard | 0 | 本机实测：CTRL+A + CTRL+SHIFT+C 后剪贴板为选中项的完整路径 | 40_files.json |
| `media.next` | 下一个 / 下一首（MEDIANEXT） | 50 | low | 2 | process | 0 | 为语音层新增，日期 2026-12-20；媒体键码 VK_MEDIA_NEXT_TRACK=0xB0 见 Microso | 80_media.json |
| `media.playpause` | 播放 / 暂停（媒体键 PlayPause） | 50 | low | 2 | process | 0 | 为语音层新增，日期 2026-12-20；媒体键码 VK_MEDIA_PLAY_PAUSE=0xB3 见 Microso | 80_media.json |
| `media.volume.down` | 音量减（VOLUMEDOWN，一次按 2 下） | 50 | low | 3 | process | 0 | 为语音层新增，日期 2026-12-20；媒体键码 VK_VOLUME_DOWN=0xAE 见 Microsoft Le | 80_media.json |
| `media.volume.mute` | 静音 / 取消静音切换（VOLUMEMUTE） | 50 | low | 2 | process | 0 | 为语音层新增，日期 2026-12-20；媒体键码 VK_VOLUME_MUTE=0xAD 见 Microsoft Le | 80_media.json |
| `media.volume.up` | 音量加（VOLUMEUP，一次按 2 下） | 50 | low | 3 | process | 0 | 为语音层新增，日期 2026-12-20；媒体键码 VK_VOLUME_UP=0xAF 见 Microsoft Lear | 80_media.json |
| `rec.focus.lost_refocus` | 焦点丢失后重新聚焦目标窗口并重试一次 | 40 | low | 2 | window | 0 | https://learn.microsoft.com/zh-cn/dotnet/framework/ui-automa | 91_recovery.json |
| `rec.input.retype_all` | 输入失败后全选清空重输 | 40 | low | 3 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 91_recovery.json |
| `rec.launch.alt_path` | 启动失败后换 exe/URI/shell 路径再试 | 40 | medium | 2 | process | 0 | https://learn.microsoft.com/zh-cn/dotnet/framework/ui-automa | 91_recovery.json |
| `rec.list.search_fallback` | 列表找不到项时改用搜索框过滤 | 40 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 91_recovery.json |
| `rec.menu.keyboard_fallback` | 鼠标路径失败后退键盘上下文菜单（SHIFT+F10） | 40 | medium | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 91_recovery.json |
| `rec.retry.once` | 通用一次性重试（短等后重发同一动作） | 30 | low | 1 | window | 0 | https://learn.microsoft.com/zh-cn/dotnet/framework/ui-automa | 91_recovery.json |
| `rec.stuck.escape_break` | 卡死或误弹时 ESC 退出当前层级 | 40 | medium | 1 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 91_recovery.json |
| `rec.timeout.shorten_wait` | 等待超时后缩短等待并改走键盘路径 | 40 | medium | 2 | window | 0 | https://learn.microsoft.com/zh-cn/dotnet/framework/ui-automa | 91_recovery.json |
| `rec.uac.detect_only` | UAC/权限提示框：只识别留证，绝不代点「是」 | 80 | high | 2 | window | 0 | https://learn.microsoft.com/en-us/windows/security/identity- | 91_recovery.json |
| `rec.window.occluded_raise` | 目标被遮挡时置前（不抢主屏前台） | 40 | medium | 1 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 91_recovery.json |
| `settings.about.open` | 打开关于页面 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.accounts.open` | 打开账户设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.appsfeatures.open` | 打开应用和功能 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.bluetooth.open` | 打开蓝牙设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.dateandtime.open` | 打开日期和时间设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.defaultapps.open` | 打开默认应用设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.developers.open` | 打开开发人员选项 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.display.open` | 打开显示设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.easeofaccess.open` | 打开辅助功能设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.gaming.open` | 打开游戏模式设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.keyboard.open` | 打开键盘设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.mobiledevices.open` | 打开手机连接 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.mousetouchpad.open` | 打开鼠标设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.networkstatus.open` | 打开网络和 Internet 设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.networkwifi.open` | 打开 WLAN 设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.notifications.open` | 打开通知设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.optionalfeatures.open` | 打开可选功能 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.pen.open` | 打开笔和 Windows 墨迹设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.powersleep.open` | 打开电源和睡眠设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.printers.open` | 打开打印机和扫描仪设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.privacy.open` | 打开隐私和安全性设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.quiethours.open` | 打开专注助手设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.recovery.open` | 打开恢复设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.regionformatting.open` | 打开区域设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.regionlanguage.open` | 打开语言设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.sound.open` | 打开声音设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.storage.open` | 打开存储设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `settings.windowsupdate.open` | 打开 Windows 更新设置 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/windows/apps/develop/launch/laun | 20_settings.json |
| `system.appwiz.open` | 打开程序和功能 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe appwiz.cpl；窗口标题实测“程序和功能”（Windows  | 10_system.json |
| `system.cleanmgr.open` | 打开磁盘清理 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe cleanmgr.exe；窗口标题实测“磁盘清理”（Windows | 10_system.json |
| `system.cmd.open` | 打开命令提示符 | 60 | low | 2 | process | 0 | 本机实测 2026-12-19: where.exe cmd.exe；窗口标题实测“命令提示符”（Windows 11  | 10_system.json |
| `system.compmgmt.open` | 打开计算机管理 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe compmgmt.msc；窗口标题实测“计算机管理”（Window | 10_system.json |
| `system.control.open` | 打开控制面板 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe control.exe；窗口标题实测“控制面板”（Windows  | 10_system.json |
| `system.desk.cpl.open` | 打开显示属性 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe desk.cpl；窗口标题实测“显示”（Windows 11 26 | 10_system.json |
| `system.devmgmt.open` | 打开设备管理器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe devmgmt.msc；窗口标题实测“设备管理器”（Windows | 10_system.json |
| `system.diskmgmt.open` | 打开磁盘管理 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe diskmgmt.msc；窗口标题实测“磁盘管理”（Windows | 10_system.json |
| `system.dxdiag.open` | 打开 DirectX 诊断工具 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe dxdiag.exe；窗口标题实测“DirectX 诊断工具”（W | 10_system.json |
| `system.eventvwr.open` | 打开事件查看器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe eventvwr.msc；窗口标题实测“事件查看器”（Window | 10_system.json |
| `system.mmsys.open` | 打开声音面板 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe mmsys.cpl；窗口标题实测“声音”（Windows 11 2 | 10_system.json |
| `system.msconfig.open` | 打开系统配置 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe msconfig.exe；窗口标题实测“系统配置”（Windows | 10_system.json |
| `system.mstsc.open` | 打开远程桌面连接 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe mstsc.exe；窗口标题实测“远程桌面连接”（Windows  | 10_system.json |
| `system.ncpa.open` | 打开网络连接 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe ncpa.cpl；窗口标题实测“网络连接”（Windows 11  | 10_system.json |
| `system.optionalfeatures.open` | 打开 Windows 功能 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe optionalfeatures.exe；窗口标题实测“Windo | 10_system.json |
| `system.perfmon.open` | 打开性能监视器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe perfmon.msc；窗口标题实测“性能监视器”（Windows | 10_system.json |
| `system.powershell.open` | 打开 PowerShell | 60 | low | 2 | process | 0 | 本机实测 2026-12-19: where.exe powershell.exe；窗口标题实测“Windows Pow | 10_system.json |
| `system.regedit.open` | 打开注册表编辑器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe regedit.exe；窗口标题实测“注册表编辑器”（Window | 10_system.json |
| `system.services.open` | 打开服务 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe services.msc；窗口标题实测“服务”（Windows 1 | 10_system.json |
| `system.sysdm.open` | 打开系统属性 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe sysdm.cpl；窗口标题实测“系统属性”（Windows 11 | 10_system.json |
| `system.taskmgr.open` | 打开任务管理器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe taskmgr.exe；窗口标题实测“任务管理器”（Windows | 10_system.json |
| `system.timedate.open` | 打开日期和时间面板 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe timedate.cpl；窗口标题实测“日期和时间”（Window | 10_system.json |
| `system.winver.open` | 打开关于 Windows | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe winver.exe；窗口标题实测“关于“Windows””（Wi | 10_system.json |
| `tools.calc.open` | 打开计算器 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe calc.exe；窗口标题实测“计算器”（Windows 11 2 | 30_tools.json |
| `tools.charmap.open` | 打开字符映射表 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe charmap.exe；窗口标题实测“字符映射表”（Windows | 30_tools.json |
| `tools.folder.desktop.open` | 打开桌面文件夹 | 60 | low | 2 | window | 1 | 本机实测 2026-12-19: Start-Process explorer.exe -ArgumentList "C | 30_tools.json |
| `tools.folder.documents.open` | 打开文档文件夹 | 60 | low | 2 | window | 1 | 本机实测 2026-12-19: Start-Process explorer.exe -ArgumentList "C | 30_tools.json |
| `tools.folder.downloads.open` | 打开下载文件夹 | 60 | low | 2 | window | 1 | 本机实测 2026-12-19: Start-Process explorer.exe -ArgumentList "C | 30_tools.json |
| `tools.folder.pictures.open` | 打开图片文件夹 | 60 | low | 2 | window | 1 | 本机实测 2026-12-19: Start-Process explorer.exe -ArgumentList "C | 30_tools.json |
| `tools.magnify.open` | 打开放大镜 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe magnify.exe；窗口标题实测“放大镜”（Windows 1 | 30_tools.json |
| `tools.mspaint.open` | 打开画图 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe mspaint.exe；窗口标题实测“画图”（Windows 11 | 30_tools.json |
| `tools.notepad.open` | 打开记事本 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe notepad.exe；窗口标题实测“记事本”（Windows 1 | 30_tools.json |
| `tools.osk.open` | 打开屏幕键盘 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe osk.exe；窗口标题实测“屏幕键盘”（Windows 11 2 | 30_tools.json |
| `tools.snippingtool.open` | 打开截图工具 | 60 | low | 2 | window | 0 | 本机实测 2026-12-19: where.exe snippingtool.exe；窗口标题实测“截图工具”（Win | 30_tools.json |
| `uia.button.disabled_detect` | 识别禁用按钮（IsEnabled=false，只读不动作） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.button.invoke_cancel` | 调用对话框取消按钮（Invoke 模式，Esc） | 50 | low | 2 | window_gone | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.button.invoke_default` | 调用对话框默认按钮（Invoke 模式，Enter） | 50 | medium | 2 | window_gone | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.button.invoke_focused` | 触发当前焦点按钮（Invoke 模式，空格） | 50 | medium | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.combo.open_list` | 展开组合框下拉列表（F4） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/zh-cn/windows/win32/controls/com | 90_uia.json |
| `uia.combo.select_option` | 组合框选择指定选项（方向键 + Enter 回读） | 60 | medium | 4 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.combo.type_filter` | 可编辑组合框键入过滤词 | 60 | low | 2 | window | 0 | https://learn.microsoft.com/zh-cn/windows/win32/controls/com | 90_uia.json |
| `uia.edit.append_text` | 编辑框末尾追加文本（不覆盖已有内容） | 60 | low | 3 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.edit.readback` | 读取编辑框当前文本（Value 回读） | 60 | low | 3 | clipboard | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.edit.write_value` | 编辑框写入 Value 并回读（Value/Text 模式） | 70 | low | 4 | clipboard | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.grid.move_cell` | 表格移动到下一个单元格（GridPattern 行列定位） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.grid.read_cell` | 读取当前表格单元格内容（复制回读） | 50 | low | 2 | clipboard | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.grid.sort_header` | 按列头排序（表头回车切换） | 50 | medium | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.menu.navigate_path` | 多级菜单路径导航（方向键 + Enter） | 50 | medium | 3 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.menu.open_top` | 展开顶层菜单（Alt + 方向键） | 50 | low | 3 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.menu.select_item` | 选中菜单项（Enter） | 50 | medium | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.scroll.line_down` | 向下滚动一行（ScrollPattern，下方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.scroll.line_up` | 向上滚动一行（ScrollPattern，上方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.scroll.page_down` | 向下翻一页（ScrollPattern，PageDown） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.scroll.page_up` | 向上翻一页（ScrollPattern，PageUp） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.slider.adjust_down` | 滑块调小（RangeValue，左方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.slider.adjust_up` | 滑块调大（RangeValue，右方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.slider.read_value` | 读取滑块当前值（RangeValue 回读） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.tab.next` | 切换到下一个标签页（CTRL+TAB） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 90_uia.json |
| `uia.tab.prev` | 切换到上一个标签页（CTRL+SHIFT+TAB） | 50 | low | 2 | window | 0 | https://support.microsoft.com/zh-cn/accessibility/windows/ke | 90_uia.json |
| `uia.tree.collapse_node` | 折叠树节点（左方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.tree.expand_node` | 展开树节点（右方向键） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `uia.tree.select_node` | 选中树节点（空格确认） | 50 | low | 2 | window | 0 | https://learn.microsoft.com/dotnet/api/system.windows.automa | 90_uia.json |
| `window.close_foreground` | 关闭当前前台窗口（ALT+F4，中风险，语音层复述确认后再调） | 50 | medium | 2 | process | 0 | 为语音层新增，日期 2026-12-20；快捷键 ALT+F4 见 Microsoft 键盘快捷键文档（https:// | 80_media.json |

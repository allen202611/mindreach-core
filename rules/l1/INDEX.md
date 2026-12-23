# L1 剧本索引

共 24 条（含 enabled=false 的 L1-B，等 UIA 桥）。由上表生成，勿手改。

| id | 标题 | 优先级 | 风险 | 允许动作 | 里程碑 | 验收 | UIA | 启用 | 出处 | 文件 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `l1.apps.potplayer.open_media` | 用 PotPlayer 打开指定媒体文件 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：PotPlayerMini64.exe 存在于 C:\Pro | 30_apps.json |
| `l1.apps.qq.search_contact` | 在 QQ 里搜索指定联系人（待 UIA 桥恢复） | 55 | medium | key/type/wait/waitfor/focus/clipboard/shot/done/clickref/actref | 3 | process+window | 是 | 否 | 本机只读核实 2026-12-19：QQ.exe 存在于 C:\Program Files\Te | 30_apps.json |
| `l1.apps.sumatra.open_pdf` | 用 SumatraPDF 打开指定 PDF | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：SumatraPDF.exe 存在于 C:\Users\13 | 30_apps.json |
| `l1.apps.vlc.open_media` | 用 VLC 打开指定媒体文件 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：vlc.exe 存在于 C:\Program Files\V | 30_apps.json |
| `l1.apps.vscode.open_file` | 在 VSCode 打开指定文件 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：Code.exe 存在于 C:\Users\13069\Ap | 30_apps.json |
| `l1.apps.vscode.open_folder` | 在 VSCode 打开指定文件夹 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：Code.exe 路径存在；VSCode 打开文件夹快捷键  | 30_apps.json |
| `l1.apps.weixin.search_contact` | 在微信里搜索指定联系人（待 UIA 桥恢复） | 55 | medium | key/type/wait/waitfor/focus/clipboard/shot/done/clickref/actref | 3 | process+window | 是 | 否 | 本机只读核实 2026-12-19：Weixin.exe 存在于 C:\Program File | 30_apps.json |
| `l1.edit.notepad.save_as_path` | 把记事本当前内容另存为指定路径 | 58 | medium | key/type/wait/focus/shot/done | 3 | file | 否 | 是 | 另存为对话框键盘路径本机实测 2026-12-19；记事本快捷键见 https://suppor | 20_tools.json |
| `l1.files.file.open` | 用默认程序打开指定文件 | 58 | low | key/type/wait/waitfor/focus/shot/done | 2 | window | 否 | 是 | os.startfile 调用系统默认关联程序为 Windows 标准行为，见 https:// | 40_files.json |
| `l1.files.folder.new` | 在指定目录下新建指定名称的文件夹 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | file | 否 | 是 | 资源管理器 CTRL+SHIFT+N 新建文件夹为 Windows 标准快捷键，见 https: | 40_files.json |
| `l1.files.item.rename` | 把指定文件重命名为新的完整路径 | 58 | medium | key/type/wait/waitfor/focus/shot/done | 3 | file | 否 | 是 | 资源管理器 F2 重命名为 Windows 标准快捷键，见 https://support.mi | 40_files.json |
| `l1.misc.calc.evaluate` | 用计算器计算指定算式并回读结果 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | clipboard+window | 否 | 是 | 本机只读核实 2026-12-19：calc.exe 存在于 C:\Windows\System | 60_misc.json |
| `l1.misc.charmap.copy_symbol` | 在字符映射表挑选一个符号并复制（待 UIA 桥恢复） | 55 | low | key/type/wait/waitfor/focus/clipboard/shot/done/clickref/actref | 3 | clipboard+window | 是 | 否 | 本机只读核实 2026-12-19：charmap.exe 存在于 C:\Windows\Sys | 60_misc.json |
| `l1.misc.magnifier.zoom_restore` | 放大屏幕后再还原放大镜 | 55 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | window_gone | 否 | 是 | 本机只读核实 2026-12-19：magnify.exe 存在于 C:\Windows\Sys | 60_misc.json |
| `l1.settings.devmgr.find_node` | 在设备管理器中定位指定设备节点 | 58 | low | key/type/wait/waitfor/focus/clipboard/shot/clickref/actref/done | 2 | window | 是 | 否 | 设备管理器节点树为 UIA 树视图，本机 L0 已有 system.devmgmt.open 负 | 10_system.json |
| `l1.settings.notifications.banner` | 打开或关闭通知横幅 | 58 | low | key/type/wait/waitfor/focus/clipboard/shot/clickref/actref/done | 2 | window | 是 | 否 | 通知横幅开关位于 设置→系统→通知，见 https://support.microsoft.co | 10_system.json |
| `l1.settings.power.plan.set` | 把电源计划切换到指定方案 | 58 | medium | key/type/wait/waitfor/focus/clipboard/shot/clickref/actref/done | 2 | window | 是 | 否 | 电源计划位于 设置→系统→电源 和电池，见 https://support.microsoft. | 10_system.json |
| `l1.settings.scale.set` | 把显示缩放改成指定比例 | 58 | medium | key/type/wait/waitfor/focus/clipboard/shot/clickref/actref/done | 2 | window | 是 | 否 | 显示缩放位于 设置→系统→显示，见 https://support.microsoft.com/ | 10_system.json |
| `l1.settings.sound.output.set` | 把声音输出切换到指定设备 | 58 | medium | key/type/wait/waitfor/focus/clipboard/shot/clickref/actref/done | 2 | window | 是 | 否 | 输出设备选择位于 设置→系统→声音，见 https://support.microsoft.co | 10_system.json |
| `l1.tools.notepad.open_path` | 用记事本打开指定 txt | 60 | low | key/type/wait/waitfor/focus/shot/done | 3 | window | 否 | 是 | CTRL+O 打开对话框为本机实测；记事本快捷键见 https://support.micros | 20_tools.json |
| `l1.tools.notepad.write_file` | 在记事本写内容并保存成指定 txt | 60 | medium | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | file | 否 | 是 | 记事本键盘路径本机实测 2026-12-19（0.11.0 真机抽跑 edit.notepad. | 20_tools.json |
| `l1.web.copy_current_url` | 把当前网页网址复制到剪贴板 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | clipboard | 否 | 是 | 本机只读核实 2026-12-19：Edge 已装；CTRL+L → CTRL+C 读回地址栏  | 50_web.json |
| `l1.web.open_url` | 在浏览器打开指定网址 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | clipboard+window | 否 | 是 | 本机只读核实 2026-12-19：msedge.exe 存在于 C:\Program File | 50_web.json |
| `l1.web.search_in_new_tab` | 在新标签页搜索指定关键词 | 60 | low | key/type/wait/waitfor/focus/clipboard/shot/done | 3 | process+window | 否 | 是 | 本机只读核实 2026-12-19：msedge.exe 路径存在；CTRL+T 新标签、CTR | 50_web.json |

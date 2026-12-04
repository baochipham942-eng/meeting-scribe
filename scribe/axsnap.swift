// 读会议 App 窗口里显示的文字（只读）：参会人磁贴、谁在说话等。
// 用法：axsnap <pid>；输出一行 JSON：[{"title": 窗口名, "items": [[角色, 文字], ...]}]
// 只开 AXManualAccessibility（屏幕阅读器同款），不开 AXEnhancedUserInterface：后者会搞乱 Chromium 系 App 的焦点
import Cocoa

// 由管理页服务（Python）拉起时，系统把权限记在 Python 头上；给 Python 开辅助功能等于给所有脚本开。
// 这里用自己重新拉起自己并「声明不归父进程负责」，权限就只认 axsnap 这一个程序。
if getenv("AXSNAP_SELF") == nil {
    typealias Disclaim = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>, Int32) -> Int32
    if let sym = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "responsibility_spawnattrs_setdisclaim") {
        var attr: posix_spawnattr_t?
        posix_spawnattr_init(&attr)
        _ = unsafeBitCast(sym, to: Disclaim.self)(&attr, 1)
        setenv("AXSNAP_SELF", "1", 1)
        var child: pid_t = 0
        let argv = CommandLine.unsafeArgv
        if posix_spawn(&child, argv[0], nil, &attr, argv, environ) == 0 {
            var st: Int32 = 0
            waitpid(child, &st, 0)
            exit((st >> 8) & 0xff)
        }
    }
}
if !AXIsProcessTrusted() {  // 没有辅助功能权限时什么都读不到，直接说清楚
    FileHandle.standardError.write("no accessibility permission\n".data(using: .utf8)!)
    exit(2)
}
if CommandLine.arguments[1] == "--vo-toggle" {  // 按 ⌘F5 开关 VoiceOver：管理服务自己没有模拟按键权限，借 axsnap 的授权
    let src = CGEventSource(stateID: .hidSystemState)
    for down in [true, false] {
        let e = CGEvent(keyboardEventSource: src, virtualKey: 96, keyDown: down)  // 96 = F5
        e?.flags = .maskCommand
        e?.post(tap: .cghidEventTap)
    }
    exit(0)
}
let pid = pid_t(CommandLine.arguments[1])!
let app = AXUIElementCreateApplication(pid)
AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)

func attr(_ e: AXUIElement, _ a: String) -> AnyObject? {
    var v: AnyObject?
    AXUIElementCopyAttributeValue(e, a as CFString, &v)
    return v
}

let skip: Set<String> = ["AXMenuBar", "AXMenu", "AXScrollBar", "AXTextField", "AXTextArea"]
var count = 0

func walk(_ e: AXUIElement, _ depth: Int, _ items: inout [[String]]) {
    if depth > 40 || count > 3000 { return }
    count += 1
    let role = attr(e, "AXRole") as? String ?? ""
    if skip.contains(role) { return }
    for a in ["AXDescription", "AXValue", "AXTitle"] {
        if let t = attr(e, a) as? String, !t.trimmingCharacters(in: .whitespaces).isEmpty {
            items.append([role, t])
            break
        }
    }
    for c in (attr(e, "AXChildren") as? [AXUIElement]) ?? [] { walk(c, depth + 1, &items) }
}

var out: [[String: Any]] = []
for w in (attr(app, "AXWindows") as? [AXUIElement]) ?? [] {
    var items: [[String]] = []
    count = 0
    walk(w, 0, &items)
    out.append(["title": attr(w, "AXTitle") as? String ?? "", "items": items])
}
let data = try! JSONSerialization.data(withJSONObject: out)
print(String(data: data, encoding: .utf8)!)

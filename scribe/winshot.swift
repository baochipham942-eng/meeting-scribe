// 截会议窗口：winshot <pid> <窗口标题片段> <输出.png>
// 按标题找这个进程的窗口（取面积最大的，压缩小窗也行），用系统 screencapture -l 截这一个窗口（被挡住也能截到），
// 然后打印 16x16 灰度缩略图的 256 个字节（十六进制），Python 拿它和上一张比，画面没变就不留。
// 退出码：0 成功；2 没有屏幕录制权限（窗口标题读不到）；3 没找到窗口；4 截图失败。
// 不加辅助功能那套：axsnap 一重编就要重新授权，这个程序只要屏幕录制权限（授给管理页服务的 python）。
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
guard args.count == 4, let pid = Int32(args[1]) else {
    FileHandle.standardError.write("用法：winshot <pid> <标题片段> <输出.png>\n".data(using: .utf8)!)
    exit(64)
}
let want = args[2], out = args[3]

let infos = (CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) as? [[String: Any]]) ?? []
let mine = infos.filter { ($0[kCGWindowOwnerPID as String] as? Int32) == pid && ($0[kCGWindowLayer as String] as? Int) == 0 }
if !mine.isEmpty && mine.allSatisfy({ $0[kCGWindowName as String] == nil }) {
    exit(2)
}
func area(_ w: [String: Any]) -> Double {
    guard let b = w[kCGWindowBounds as String] as? [String: Double] else { return 0 }
    return (b["Width"] ?? 0) * (b["Height"] ?? 0)
}
guard let win = mine.filter({ (($0[kCGWindowName as String] as? String) ?? "").contains(want) }).max(by: { area($0) < area($1) }),
      let wid = win[kCGWindowNumber as String] as? Int else {
    exit(3)
}

let p = Process()
p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
p.arguments = ["-x", "-o", "-l\(wid)", out]
try? p.run()
p.waitUntilExit()
guard p.terminationStatus == 0,
      let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: out) as CFURL, nil),
      let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    exit(4)
}

var px = [UInt8](repeating: 0, count: 256)
let ctx = CGContext(data: &px, width: 16, height: 16, bitsPerComponent: 8, bytesPerRow: 16,
                    space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)!
ctx.interpolationQuality = .medium
ctx.draw(img, in: CGRect(x: 0, y: 0, width: 16, height: 16))
print(px.map { String(format: "%02x", $0) }.joined())

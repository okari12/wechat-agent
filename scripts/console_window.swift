// Native Mac helper. Input comes only through stdin, never argv or a temp file.
import AppKit
import CoreImage

func qr(_ payload: String) -> CGImage? {
    guard let filter = CIFilter(name: "CIQRCodeGenerator") else { return nil }
    filter.setValue(Data(payload.utf8), forKey: "inputMessage")
    filter.setValue("M", forKey: "inputCorrectionLevel")
    guard let code = filter.outputImage else { return nil }
    let frame = code.extent.insetBy(dx: -5, dy: -5)
    let paper = CIImage(color: .white).cropped(to: frame)
    let scale = floor(720 / frame.width)
    let image = code.composited(over: paper).transformed(by: .init(scaleX: scale, y: scale))
    return CIContext(options: [.useSoftwareRenderer:true]).createCGImage(image, from: image.extent)
}

func validMobile(_ url: URL) -> Bool {
    guard url.scheme == "http", let host = url.host, let port = url.port,
          (1024...65535).contains(port), url.absoluteString == "http://\(host):\(port)/"
    else { return false }
    let parts = host.split(separator: ".").compactMap { UInt8($0) }
    return parts.count == 4 && parts[0] == 100 && (64...127).contains(parts[1])
}

func show(_ image: CGImage, title: String, instructions: String, next: Bool) -> Bool {
    let alert = NSAlert()
    alert.messageText = title
    alert.informativeText = instructions
    alert.addButton(withTitle: next ? "下一步" : "完成")
    if next { alert.addButton(withTitle: "取消") }
    let size = NSSize(width: 270, height: 270)
    let preview = NSImageView(frame: NSRect(origin: .zero, size: size))
    preview.image = NSImage(cgImage: image, size: size)
    preview.imageScaling = .scaleProportionallyUpOrDown
    alert.accessoryView = preview
    alert.window.sharingType = .none
    let expiry = Timer(timeInterval: 180, repeats: false) { _ in
        NSApplication.shared.abortModal()
    }
    RunLoop.main.add(expiry, forMode: .common)
    defer { expiry.invalidate() }
    return alert.runModal() == .alertFirstButtonReturn
}

let check = CommandLine.arguments.dropFirst().elementsEqual(["--verify"])
let bytes = FileHandle.standardInput.readDataToEndOfFile()
guard bytes.count < 4096, let data = try? JSONDecoder().decode([String:String].self, from: bytes)
else { exit(2) }
if let link = data["open"], data.count == 1 {
    guard let url = URL(string:link), let port = url.port, (1024...65535).contains(port),
          link.range(of: #"^http://127\.0\.0\.1:[0-9]{4,5}/#[A-Za-z0-9_-]{43}(\.video)?$"#,
                     options:.regularExpression) != nil else { exit(3) }
    if !check && !NSWorkspace.shared.open(url) { exit(4) }
    exit(0)
}
guard data.count == 2, let otp = data["otp"], let address = data["url"],
      let url = URL(string:address), validMobile(url),
      otp.range(of: #"^otpauth://totp/WeChat%20Agent:Owner\?secret=[A-Z2-7]{32,103}&issuer=WeChat%20Agent&digits=6&period=30$"#,
                options:.regularExpression) != nil,
      let first = qr(otp), let second = qr(address)
else { exit(5) }
if check {
    let detector = CIDetector(ofType: CIDetectorTypeQRCode, context: nil,
                              options: [CIDetectorAccuracy:CIDetectorAccuracyHigh])
    for (image, expected) in [(first,otp), (second,address)] {
        let features = detector?.features(in: CIImage(cgImage:image)) ?? []
        guard (features.first as? CIQRCodeFeature)?.messageString == expected else { exit(6) }
    }
    exit(0)
}
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
app.activate(ignoringOtherApps: true)
if show(first, title:"1 / 2　添加动态验证码",
        instructions:"在手机验证器里选择添加账号，扫描下方二维码，确认出现「WeChat Agent」后点下一步。\n\n请勿截图或转发。窗口会在三分钟后关闭。", next:true) {
    _ = show(second, title:"2 / 2　打开手机控制台",
             instructions:"手机连接同一 Tailscale 私网，用系统相机扫码打开，输入验证器里的六位动态码。建议将页面加入书签。\n\n\(address)", next:false)
}

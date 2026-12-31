import Cocoa
import WebKit
import UniformTypeIdentifiers
import Darwin

var PORT = 8765
var BASE = URL(string: "http://127.0.0.1:\(PORT)/")!

var usingBundledRuntime = false

func findProjectRoot() -> String? {
    var candidates: [String] = []
    if let env = ProcessInfo.processInfo.environment["WOOL_HOME"], !env.isEmpty {
        candidates.append(env)
    }
    var dir = Bundle.main.bundleURL
    for _ in 0..<6 {
        candidates.append(dir.path)
        dir = dir.deletingLastPathComponent()
    }
    for c in candidates {
        let wool = (c as NSString).appendingPathComponent("wool")
        if FileManager.default.fileExists(atPath: wool) { return c }
    }
    // 应用被单独拷走后，使用打包在 Resources/wool 里的运行时
    if let res = Bundle.main.resourceURL {
        let bundled = res.appendingPathComponent("wool").path
        if FileManager.default.fileExists(atPath: (bundled as NSString).appendingPathComponent("wool")) {
            usingBundledRuntime = true
            return bundled
        }
    }
    return nil
}

func appSupportDataDir() -> String {
    let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
    return base.appendingPathComponent("TokenDeck/data").path
}

func serverAlive() -> Bool {
    let sem = DispatchSemaphore(value: 0)
    var alive = false
    var req = URLRequest(url: URL(string: "http://127.0.0.1:\(PORT)/api/ping")!)
    req.timeoutInterval = 1.0
    URLSession.shared.dataTask(with: req) { _, resp, _ in
        if let http = resp as? HTTPURLResponse, http.statusCode == 200 { alive = true }
        sem.signal()
    }.resume()
    _ = sem.wait(timeout: .now() + 1.5)
    return alive
}

func isPortFree(_ port: Int) -> Bool {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    if fd < 0 { return false }
    defer { close(fd) }
    var yes: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
    var addr = sockaddr_in()
    addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = in_port_t(UInt16(port).bigEndian)
    addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
    let rc = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    return rc == 0
}

func pickPort() -> Int {
    for p in PORT..<(PORT + 20) where isPortFree(p) {
        return p
    }
    return PORT
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var backend: Process?
    var root: String?
    var watchdog: Timer?
    var updateSignal: DispatchSourceSignal?
    var backendStartedAt = Date.distantPast

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        if let iconURL = Bundle.main.url(forResource: "AppIcon", withExtension: "icns"),
           let icon = NSImage(contentsOf: iconURL) {
            NSApp.applicationIconImage = icon
        }
        buildMenu()
        root = findProjectRoot()
        signal(SIGUSR1, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: .main)
        source.setEventHandler { NSApp.terminate(nil) }
        source.resume()
        updateSignal = source
        if !serverAlive() {
            let chosen = pickPort()
            if chosen != PORT {
                PORT = chosen
                BASE = URL(string: "http://127.0.0.1:\(PORT)/")!
            }
            startBackend()
        }
        buildWindow()
        waitThenLoad()
        startWatchdog()
        NSApp.activate(ignoringOtherApps: true)
    }

    // 页面保持打开时后端进程若意外退出（休眠/被系统回收），自动重新拉起
    func startWatchdog() {
        watchdog?.invalidate()
        let timer = Timer(timeInterval: 2.0, repeats: true) { [weak self] _ in
            guard let self = self, self.root != nil else { return }
            DispatchQueue.global().async { [weak self] in
                guard let self = self, !serverAlive() else { return }
                DispatchQueue.main.async { [weak self] in
                    guard let self = self else { return }
                    if let p = self.backend, p.isRunning {
                        if Date().timeIntervalSince(self.backendStartedAt) < 12 { return }
                        kill(p.processIdentifier, SIGKILL)
                        self.backend = nil
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                            self?.startBackend()
                        }
                        return
                    }
                    self.startBackend()
                }
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        watchdog = timer
    }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 TokenDeck", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 TokenDeck", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 TokenDeck", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        main.addItem(editItem)
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let viewItem = NSMenuItem()
        main.addItem(viewItem)
        let view = NSMenu(title: "显示")
        view.addItem(withTitle: "重新载入", action: #selector(reloadPage), keyEquivalent: "r")
        viewItem.submenu = view
        NSApp.mainMenu = main
    }

    @objc func reloadPage() {
        webView.load(URLRequest(url: BASE))
    }

    func bundledBackendPath(_ root: String) -> String? {
        // 内置后端按架构目录区分：backend/macos-arm64 / backend/macos-x86_64
        #if arch(arm64)
        let archDir = "macos-arm64"
        #else
        let archDir = "macos-x86_64"
        #endif
        let candidates = [
            "backend/\(archDir)/TokenDeckBackend",
            "backend/TokenDeckBackend/TokenDeckBackend",
            "backend/TokenDeckBackend",
        ]
        for rel in candidates {
            let p = (root as NSString).appendingPathComponent(rel)
            var isDir: ObjCBool = false
            if FileManager.default.fileExists(atPath: p, isDirectory: &isDir),
               !isDir.boolValue,
               FileManager.default.isExecutableFile(atPath: p) {
                return p
            }
        }
        return nil
    }

    func startBackend() {
        guard let root = root else { return }
        if let p = backend, p.isRunning { return }
        let logDir = usingBundledRuntime ? appSupportDataDir() : (root as NSString).appendingPathComponent("data")
        try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true)
        let logPath = (logDir as NSString).appendingPathComponent("app-backend.log")
        if !FileManager.default.fileExists(atPath: logPath) {
            FileManager.default.createFile(atPath: logPath, contents: nil)
        }
        let logHandle = FileHandle(forWritingAtPath: logPath)
        logHandle?.seekToEndOfFile()
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PYTHONUNBUFFERED"] = "1"
        env["TOKENDECK_UPDATE_BUNDLE"] = Bundle.main.bundleURL.path
        if usingBundledRuntime {
            env["WOOL_DATA_DIR"] = appSupportDataDir()
        }

        func makeTask(_ exe: String, _ args: [String]) -> Process {
            let task = Process()
            task.currentDirectoryURL = URL(fileURLWithPath: root)
            task.executableURL = URL(fileURLWithPath: exe)
            task.arguments = args
            task.environment = env
            if let fh = logHandle {
                task.standardInput = FileHandle.nullDevice
                task.standardOutput = fh
                task.standardError = fh
            } else {
                task.standardInput = FileHandle.nullDevice
            }
            return task
        }

        var attempts: [(String, [String])] = []
        if let bundled = bundledBackendPath(root) {
            attempts.append((bundled, ["serve", "--port", "\(PORT)"]))
        }
        if FileManager.default.isExecutableFile(atPath: "/usr/bin/python3") {
            attempts.append(("/usr/bin/python3", [(root as NSString).appendingPathComponent("wool"), "serve", "--port", "\(PORT)"]))
        }
        attempts.append(("/usr/bin/env", ["python3", (root as NSString).appendingPathComponent("wool"), "serve", "--port", "\(PORT)"]))

        var lastError: Error?
        for (exe, args) in attempts {
            let task = makeTask(exe, args)
            do {
                try task.run()
                backend = task
                backendStartedAt = Date()
                return
            } catch {
                lastError = error
                let msg = "[TokenDeck] 启动后端失败（\(exe)）：\(error)\n"
                if let data = msg.data(using: .utf8), let fh = logHandle {
                    fh.seekToEndOfFile()
                    fh.write(data)
                }
                NSLog("启动后端失败（\(exe)）: \(error)")
            }
        }
        if let err = lastError, let fh = logHandle {
            fh.seekToEndOfFile()
            fh.write(Data("[TokenDeck] 所有后端启动方式均失败：\(err)\n".utf8))
        }
    }

    func buildWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1360, height: 880)
        window = NSWindow(contentRect: rect,
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "TokenDeck"
        window.minSize = NSSize(width: 1080, height: 720)
        window.center()
        window.setFrameAutosaveName("TokenDeckMainWindow")
        window.backgroundColor = NSColor(calibratedRed: 0.965, green: 0.961, blue: 0.949, alpha: 1)

        let cfg = WKWebViewConfiguration()
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        webView = WKWebView(frame: rect, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        window.contentView = webView
        window.makeKeyAndOrderFront(nil)
    }

    func waitThenLoad() {
        DispatchQueue.global().async { [weak self] in
            for _ in 0..<400 {
                if serverAlive() { break }
                usleep(150_000)
            }
            DispatchQueue.main.async {
                self?.webView.load(URLRequest(url: BASE))
            }
        }
    }

    // 后端还没监听成功时自动重试，避免打开就白屏
    var retryCount = 0
    func retryLoad() {
        guard retryCount < 60 else { return }
        retryCount += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
            guard let self = self else { return }
            if self.serverIsUp() {
                self.webView.load(URLRequest(url: BASE))
            } else {
                self.retryLoad()
            }
        }
    }
    func serverIsUp() -> Bool {
        return serverAlive()
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        retryCount = 0
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        retryLoad()
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        retryLoad()
    }

    // 外部链接（TRAE 登录页等）用系统默认浏览器打开，不在应用窗口里跳走
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.allow); return }
        let isLocal = url.host == "127.0.0.1" || url.host == "localhost" || url.scheme == "about"
        if !isLocal && (url.scheme == "http" || url.scheme == "https") {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    // WKWebView 默认不会弹出文件选择器：补上 JSON 导入的文件选择面板
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.title = "选择 JSON 文件"
        panel.message = "选择要从 TokenDeck 导入的账号 JSON 文件"
        panel.prompt = "导入"
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = [UTType.json]
        let downloads = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        let exportDir = downloads?.appendingPathComponent("TokenDeck 导出")
        if let d = exportDir, FileManager.default.fileExists(atPath: d.path) {
            panel.directoryURL = d
        } else {
            panel.directoryURL = downloads
        }
        NSApp.activate(ignoringOtherApps: true)
        panel.begin { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    // WKWebView 不会自行显示 JS 的 alert / confirm / prompt，必须由 WKUIDelegate 弹原生对话框；
    // 不实现时 confirm() 会直接返回 false，导致切号、删除等确认操作被静默取消。
    private func presentDialog(_ alert: NSAlert, for webView: WKWebView,
                               completion: @escaping (NSApplication.ModalResponse) -> Void) {
        NSApp.activate(ignoringOtherApps: true)
        if let window = webView.window, window.isVisible, window.attachedSheet == nil {
            alert.beginSheetModal(for: window) { response in
                DispatchQueue.main.async { completion(response) }
            }
        } else {
            completion(alert.runModal())
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "TokenDeck"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        presentDialog(alert, for: webView) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "TokenDeck"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        presentDialog(alert, for: webView) { response in
            completionHandler(response == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = "TokenDeck"
        alert.informativeText = prompt
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        presentDialog(alert, for: webView) { response in
            completionHandler(response == .alertFirstButtonReturn ? input.stringValue : nil)
        }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url, url.host != "127.0.0.1" {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        watchdog?.invalidate()
        watchdog = nil
        updateSignal?.cancel()
        if let p = backend, p.isRunning { p.terminate() }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()

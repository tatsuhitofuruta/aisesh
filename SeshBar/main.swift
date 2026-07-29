// SeshBar — macOS menu bar companion for aisesh (cross-CLI session search).
// Menu: open dashboard / reindex / restart server / quit (server keeps running).
// On launch, starts `aisesh serve` if nothing answers on 127.0.0.1:8378.

import AppKit

let BASE = URL(string: "http://127.0.0.1:8378")!
// First existing candidate wins; extend if you install aisesh elsewhere.
let AISESH = [
    "/opt/homebrew/bin/aisesh",
    "/usr/local/bin/aisesh",
    NSString(string: "~/.local/bin/aisesh").expandingTildeInPath,
    "/opt/homebrew/bin/sesh",  // legacy symlink name
].first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/opt/homebrew/bin/aisesh"

class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    var statusItem: NSStatusItem!
    let statusLine = NSMenuItem(title: "Checking…", action: nil, keyEquivalent: "")

    func applicationDidFinishLaunching(_ n: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let b = statusItem.button {
            b.image = NSImage(systemSymbolName: "text.magnifyingglass",
                              accessibilityDescription: "sesh")
        }
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        statusLine.isEnabled = false
        menu.addItem(statusLine)
        menu.addItem(.separator())
        menu.addItem(item("Open Dashboard", #selector(openDash), "o"))
        menu.addItem(item("Reindex", #selector(reindex), "r"))
        menu.addItem(.separator())
        menu.addItem(item("Restart Server", #selector(restartServer), ""))
        menu.addItem(item("Quit (server keeps running)", #selector(quit), "q"))
        statusItem.menu = menu
        ensureServer()
    }

    func item(_ title: String, _ action: Selector, _ key: String) -> NSMenuItem {
        let it = NSMenuItem(title: title, action: action, keyEquivalent: key)
        it.target = self
        return it
    }

    func menuWillOpen(_ menu: NSMenu) { refreshStatus() }

    func ensureServer() {
        check { up in if !up { self.spawnServer() } }
    }

    func spawnServer() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: AISESH)
        p.arguments = ["serve", "--no-open"]
        try? p.run()
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { self.refreshStatus() }
    }

    func check(_ cb: @escaping (Bool) -> Void) {
        var req = URLRequest(url: BASE.appendingPathComponent("api/overview"))
        req.timeoutInterval = 2
        URLSession.shared.dataTask(with: req) { d, _, _ in
            var line = "Server down"
            var up = false
            if let d = d,
               let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
               let c = o["claude"] as? Int, let x = o["codex"] as? Int {
                line = "Running — claude \(c) / codex \(x)"
                up = true
            }
            DispatchQueue.main.async { self.statusLine.title = line; cb(up) }
        }.resume()
    }

    func refreshStatus() { check { _ in } }

    @objc func openDash() {
        ensureServer()
        NSWorkspace.shared.open(BASE)
    }

    @objc func reindex() {
        var req = URLRequest(url: BASE.appendingPathComponent("api/reindex"))
        req.httpMethod = "POST"
        req.timeoutInterval = 600
        statusLine.title = "Reindexing…"
        URLSession.shared.dataTask(with: req) { _, _, _ in
            DispatchQueue.main.async { self.refreshStatus() }
        }.resume()
    }

    @objc func restartServer() {
        let k = Process()
        k.executableURL = URL(fileURLWithPath: "/bin/sh")
        k.arguments = ["-c", "lsof -ti :8378 | xargs kill 2>/dev/null"]
        try? k.run()
        k.waitUntilExit()
        spawnServer()
    }

    @objc func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()

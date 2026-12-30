// Lamix 任务桌面小部件（macOS 原生，SwiftUI + AppKit，无第三方依赖）
// 一个贴在桌面上的小卡片：lamix 在跑就显示我在跑的后台任务，没有任务就显示「没有任务在跑」；lamix 没在跑就自动隐藏。
// 数据来自本机 taskboard/server.py 的 /api/state（launchd 常驻 ai.lamix.taskboard）。
// 交互：拖标题栏移动（位置记住）；亮 / 暗切换；触控板捏合或拖右下角小斜线放大缩小（0.7–1.8 倍，字号跟着变，倍数记住）。
// 编译：bash build.sh → build/LamixTasks.app；常驻：launchd ai.lamix.taskwidget（install.sh）。
import SwiftUI
import AppKit

let baseWidth: CGFloat = 360

// MARK: - 数据模型（对应 server.py /api/state）
struct Counter: Codable { let label: String; let value: String }
struct TaskInfo: Codable, Identifiable {
    let id: String; let group: String; let title: String; let desc: String
    let status: String; let phase: String; let counters: [Counter]
}
struct Machine: Codable {
    let freePct: Int?; let swapUsedGb: Double?; let load: [Double]
    enum CodingKeys: String, CodingKey { case freePct = "free_pct", swapUsedGb = "swap_used_gb", load = "load" }
}
struct Probe: Codable { let label: String; let value: String; let checkedAt: String?
    enum CodingKeys: String, CodingKey { case label, value, checkedAt = "checked_at" } }
struct Event: Codable { let ts: String; let kind: String; let text: String }
struct Turn: Codable { let ts: String; let channel: String?; let duration: Int?; let tools: Int?; let preview: String }
struct Activity: Codable { let busy: Bool; let busySince: String?; let busyElapsed: Int?; let events: [Event]; let turns: [Turn]; let lastEventAge: Int?
    enum CodingKeys: String, CodingKey { case busy, busySince = "busy_since", busyElapsed = "busy_elapsed", events, turns, lastEventAge = "last_event_age" } }
struct BgTask: Codable { let taskId: String; let status: String; let prompt: String; let startedAt: String?; let age: Int?
    enum CodingKeys: String, CodingKey { case taskId = "task_id", status, prompt, startedAt = "started_at", age } }
struct Sched: Codable { let id: String; let desc: String?; let type: String?; let interval: Int?; let cron: String?; let next: String? }
struct StateResp: Codable { let updated: String; let tasks: [TaskInfo]; let machine: Machine; let probes: [Probe]; let activity: Activity?; let scheduled: [Sched]; let background: [BgTask] }

enum TaskStatus {
    static func color(_ s: String) -> Color {
        switch s { case "running": return .blue; case "done": return .green; case "failed": return .red; case "planned": return .purple; case "resident": return Color(red: 0.0, green: 0.6, blue: 0.9); default: return .gray }
    }
    static func label(_ s: String) -> String {
        switch s { case "running": return "运行中"; case "done": return "已完成"; case "failed": return "失败"; case "waiting": return "等待"; case "planned": return "已排期"; case "resident": return "常驻"; default: return s }
    }
}

@MainActor
final class Model: ObservableObject {
    @Published var state: StateResp?
    @Published var error: String?
    @Published var lamixAlive: Bool = true
    @Published var dark: Bool = UserDefaults.standard.string(forKey: "theme") != "light"   // 默认暗色，切换后记住
    @Published var scale: CGFloat = UserDefaults.standard.object(forKey: "scale") as? CGFloat ?? 1.0   // 0.7–1.8，记住
    var onUpdate: (() -> Void)?      // 数据刷新后（窗口高度随任务数变）
    var onLayout: (() -> Void)?      // 缩放变化后（窗口大小随倍数变）

    func toggleTheme() {
        dark.toggle()
        UserDefaults.standard.set(dark ? "dark" : "light", forKey: "theme")
    }

    func setScale(_ s: CGFloat, commit: Bool) {
        scale = min(max(s, 0.7), 1.8)
        if commit { UserDefaults.standard.set(Double(scale), forKey: "scale") }
        onLayout?()
    }

    private var seq = 0

    func refresh() {
        let alive = Self.lamixAlive()
        if alive != lamixAlive { lamixAlive = alive; onLayout?() }   // 显隐变化立刻生效，不等网络
        seq += 1
        let mySeq = seq
        guard let url = URL(string: "http://127.0.0.1:8795/api/state") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 25
        req.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: req) { [weak self] data, _, err in
            DispatchQueue.main.async {
                guard let self = self, mySeq == self.seq else { return }   // 旧请求的回调丢掉，不覆盖更新的状态
                if let data, let s = try? JSONDecoder().decode(StateResp.self, from: data) {
                    self.state = s
                    self.error = nil
                } else {
                    self.error = err?.localizedDescription ?? "读不到看板数据"
                }
                self.onUpdate?()
            }
        }.resume()
    }

    /// lamix daemon 活着吗：~/.lamix/heartbeat/<pid>.json 里 task_id=daemon、没被用户主动停掉、pid 还在、90 秒内更新过（和 daemon 核心口径一致）
    nonisolated static func lamixAlive() -> Bool {
        let fm = FileManager.default
        let dir = fm.homeDirectoryForCurrentUser.appendingPathComponent(".lamix/heartbeat")
        guard let files = try? fm.contentsOfDirectory(atPath: dir.path), files.first != nil else { return false }
        let now = Date()
        for f in files where f.hasSuffix(".json") {
            let p = dir.appendingPathComponent(f)
            guard let attrs = try? fm.attributesOfItem(atPath: p.path), let m = attrs[.modificationDate] as? Date,
                  now.timeIntervalSince(m) >= -60, now.timeIntervalSince(m) < 90,
                  let data = fm.contents(atPath: p.path),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (obj["task_id"] as? String) == "daemon", (obj["user_stopped"] as? Bool) != true,
                  let pid = (obj["pid"] as? NSNumber)?.int32Value, kill(pid, 0) == 0 else { continue }
            return true
        }
        return false
    }

    var active: [TaskInfo] { (state?.tasks ?? []).filter { $0.status == "running" || $0.status == "failed" } }
    var planned: [TaskInfo] { (state?.tasks ?? []).filter { $0.status == "planned" } }
    var resident: [TaskInfo] { (state?.tasks ?? []).filter { $0.status == "resident" } }
    var bgActive: [BgTask] { (state?.background ?? []).filter { $0.status == "running" } }

    /// 内容高度（按倍数）：头部 + 每个任务 + 小字行
    func contentHeight() -> CGFloat {
        let a = state?.activity
        let idle = active.isEmpty && bgActive.isEmpty && (a?.busy != true) && (a?.lastEventAge ?? 99999) > 600
        let rows = CGFloat(idle ? 1 : active.count)
        var h: CGFloat = 46 + 34 + 50 * rows + 12
        h += 46 * CGFloat(bgActive.count)
        if !(state?.scheduled.isEmpty ?? true) { h += 15 }
        if !planned.isEmpty { h += 16 }
        if !resident.isEmpty { h += 15 }
        h += 15 * CGFloat(state?.probes.count ?? 0)
        return h * scale
    }
}

// MARK: - 界面
struct WidgetView: View {
    @ObservedObject var model: Model
    var onDrag: (CGSize, Bool) -> Void
    @State private var dragLast: CGSize = .zero
    @State private var pinchBase: CGFloat?
    @State private var gripBase: CGFloat?

    private func S(_ v: CGFloat) -> CGFloat { v * model.scale }

    var body: some View {
        VStack(alignment: .leading, spacing: S(8)) {
            HStack(spacing: S(8)) {
                Circle().fill(model.lamixAlive ? Color.green : Color.gray).frame(width: S(8), height: S(8))
                Text("Lamix").font(.system(size: S(13), weight: .semibold)).foregroundColor(.primary)
                Text(header).font(.system(size: S(11))).foregroundColor(.secondary).lineLimit(1)
                Spacer(minLength: S(4))
                Button { model.toggleTheme() } label: { Image(systemName: model.dark ? "sun.max" : "moon").font(.system(size: S(11), weight: .semibold)) }
                    .buttonStyle(.plain).foregroundColor(.secondary).help("亮 / 暗切换")
                Button { model.refresh() } label: { Image(systemName: "arrow.clockwise").font(.system(size: S(11), weight: .semibold)) }
                    .buttonStyle(.plain).foregroundColor(.secondary).help("刷新")
            }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 3).onChanged { v in onDrag(v.translation, false) }.onEnded { v in onDrag(v.translation, true) })
            .onHover { h in NSCursor.closedHand.push(); if !h { NSCursor.pop() } }
            Divider().background(Color.white.opacity(0.1))
            ScrollView(.vertical) {   // 内容多了可以滚（伙伴 12-30：没有滚轮看不全）
                VStack(alignment: .leading, spacing: S(8)) {
                if let a = model.state?.activity { statusLine(a) }
            if model.active.isEmpty && model.bgActive.isEmpty && !isWorking {
                Text(model.error != nil ? "看板数据没取到" : "没有任务在跑")
                    .font(.system(size: S(15), weight: .medium)).foregroundColor(model.error != nil ? .orange : .secondary)
                    .frame(maxWidth: .infinity, alignment: .center).padding(.vertical, S(10))
            } else {
                ForEach(model.active) { t in TaskRow(t: t, S: S) }
                ForEach(model.bgActive, id: \.taskId) { b in
                    VStack(alignment: .leading, spacing: S(3)) {
                        HStack(spacing: S(6)) {
                            Circle().fill(Color.orange).frame(width: S(7), height: S(7))
                            Text("后台任务：" + (b.prompt.isEmpty ? b.taskId : String(b.prompt.prefix(28)))).font(.system(size: S(12), weight: .semibold)).foregroundColor(.primary).lineLimit(1)
                            Spacer(minLength: S(4))
                            Text("运行中" + (b.age.map { " · 已 \(fmt($0))" } ?? "")).font(.system(size: S(10), weight: .medium)).foregroundColor(.orange)
                        }
                        Text(b.taskId + (b.startedAt.map { " · \($0) 起" } ?? "")).font(.system(size: S(10))).foregroundColor(.secondary).lineLimit(1)
                    }
                    .padding(.vertical, S(2))
                }
                if let sc = model.state?.scheduled, !sc.isEmpty {
                    Text("定时看护：" + sc.map { "\($0.id)" + ($0.interval.map { " 每 \($0 / 60) 分" } ?? "") }.joined(separator: " · ")).font(.system(size: S(10))).foregroundColor(.secondary).lineLimit(1)
                }
            }
            if !model.planned.isEmpty {
                Text("已排期：" + model.planned.map { $0.title }.joined(separator: "、")).font(.system(size: S(11))).foregroundColor(.secondary).lineLimit(1)
            }
            if !model.resident.isEmpty {
                Text("常驻在线：" + model.resident.map { String($0.title.split(separator: "（").first ?? "") }.joined(separator: " · ")).font(.system(size: S(10))).foregroundColor(.secondary).lineLimit(1)
            }
            ForEach(model.state?.probes ?? [], id: \.label) { p in
                Text("\(p.label)：\(p.value)").font(.system(size: S(11))).foregroundColor(.secondary).lineLimit(1)
            }
                }
                .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxHeight: .infinity)
            HStack { Spacer()
                Image(systemName: "line.diagonal").font(.system(size: S(9), weight: .bold)).foregroundColor(.secondary.opacity(0.6))
                    .contentShape(Rectangle())
                    .gesture(DragGesture(minimumDistance: 1).onChanged { v in
                        if gripBase == nil { gripBase = model.scale }
                        model.setScale((gripBase ?? 1) * (baseWidth + v.translation.width) / baseWidth, commit: false)
                    }.onEnded { _ in gripBase = nil; model.setScale(model.scale, commit: true) })
                    .help("拖动放大缩小")
            }.frame(height: S(10))
        }
        .padding(S(12))
        .frame(width: baseWidth * model.scale, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: S(14)).fill(model.dark ? Color(nsColor: NSColor(white: 0.09, alpha: 0.97)) : Color(nsColor: NSColor(white: 0.98, alpha: 0.97))))
        .overlay(RoundedRectangle(cornerRadius: S(14)).stroke(model.dark ? Color.white.opacity(0.08) : Color.black.opacity(0.10)))
        .contentShape(RoundedRectangle(cornerRadius: S(14)))
        .gesture(MagnificationGesture().onChanged { v in           // 触控板捏合缩放
            if pinchBase == nil { pinchBase = model.scale }
            model.setScale((pinchBase ?? 1) * v, commit: false)
        }.onEnded { _ in pinchBase = nil; model.setScale(model.scale, commit: true) })
        .preferredColorScheme(model.dark ? .dark : .light)
        .animation(.easeOut(duration: 0.12), value: model.scale)
    }

    private var isWorking: Bool { model.state?.activity?.busy == true || (model.state?.activity?.lastEventAge ?? 99999) < 600 }

    private func statusLine(_ a: Activity) -> some View {   // 前台：只列最新一条
        HStack(spacing: S(6)) {
            Circle().fill(a.busy ? Color.blue : Color.gray).frame(width: S(7), height: S(7))
            let latest = a.events.last
            Text((a.busy ? "正在处理 · 已 \(fmt(a.busyElapsed ?? 0)) · " : "空闲 · 最近 \(fmt(a.lastEventAge ?? 0))前 · ") + (latest?.text ?? "—"))
                .font(.system(size: S(11), weight: .medium)).foregroundColor(a.busy ? .primary : .secondary).lineLimit(2)
                .help(latest.map { "\($0.ts) \($0.text)" } ?? "")
        }
        .padding(.vertical, S(2))
    }

    private func fmt(_ sec: Int) -> String {
        sec < 60 ? "\(sec) 秒" : (sec < 3600 ? "\(sec / 60) 分" : "\(sec / 3600) 小时 \((sec % 3600) / 60) 分")
    }

    private var header: String {
        if let s = model.state { return "更新 " + String(s.updated.suffix(8).prefix(5)) + " · 内存空闲 \(s.machine.freePct ?? 0)%" }
        if let e = model.error { return e }
        return "读取中…"
    }
}

struct TaskRow: View {
    let t: TaskInfo
    let S: (CGFloat) -> CGFloat
    var body: some View {
        VStack(alignment: .leading, spacing: S(3)) {
            HStack(spacing: S(6)) {
                Circle().fill(TaskStatus.color(t.status)).frame(width: S(7), height: S(7))
                Text(t.title).font(.system(size: S(12), weight: .semibold)).foregroundColor(.primary).lineLimit(1).help(t.desc)
                Spacer(minLength: S(4))
                Text(TaskStatus.label(t.status)).font(.system(size: S(10), weight: .medium)).foregroundColor(TaskStatus.color(t.status))
            }
            if !t.phase.isEmpty { Text(t.phase).font(.system(size: S(11))).foregroundColor(.secondary).lineLimit(1) }
            let cs = t.counters.filter { !$0.value.isEmpty && $0.value != "0" }
            if !cs.isEmpty { Text(cs.map { "\($0.label) \($0.value)" }.joined(separator: " · ")).font(.system(size: S(10))).foregroundColor(.secondary).lineLimit(2) }
        }
        .padding(.vertical, S(2))
    }
}

// MARK: - 桌面窗口
@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: NSPanel!
    var model = Model()
    var lastDrag: CGSize = .zero

    func applicationDidFinishLaunching(_ notification: Notification) {
        model.onUpdate = { [weak self] in self?.fit() }
        model.onLayout = { [weak self] in self?.fit() }
        let view = WidgetView(model: model, onDrag: { [weak self] tr, ended in self?.drag(tr, ended: ended) })
        let hosting = NSHostingView(rootView: view)
        hosting.sizingOptions = []   // 窗口大小由 fit() 按倍数定，不让 SwiftUI 的最小尺寸把窗口撑大
        panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: baseWidth, height: 200), styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)   // 桌面图标之上、普通窗口之下：像桌面小部件
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
        panel.isMovable = false
        panel.isMovableByWindowBackground = false
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.isFloatingPanel = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.contentView = hosting
        panel.identifier = NSUserInterfaceItemIdentifier("LamixTaskWidget")
        restorePosition()
        ensureOnScreen()   // 上次存在外接屏上的坐标，开机没接外接屏时不能留在屏幕外
        // 拔 / 接外接屏、改分辨率：窗口中心不在任何屏幕上就挪回主屏（伙伴 12-30：只在外接屏上能看到，拔掉就没了）
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { self?.ensureOnScreen() }
        }
        model.refresh()
        fit()
        if model.lamixAlive { panel.orderFrontRegardless() }
        Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                self.model.refresh()
            }
        }
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { false }

    /// 窗口大小 = 内容 × 倍数；顶边、右边不动（贴右上角），高度随任务数变
    func fit() {
        let w = baseWidth * model.scale
        let maxH = (NSScreen.main?.visibleFrame.height ?? 900) - 80   // 不超过屏幕；超出部分在卡片里滚动
        let h = min(model.contentHeight(), maxH)
        var f = panel.frame
        let top = f.maxY, right = f.maxX
        f.size = NSSize(width: w, height: h)
        f.origin = NSPoint(x: right - w, y: top - h)
        panel.setFrame(f, display: true)
        panel.contentView?.frame = NSRect(origin: .zero, size: f.size)
        if model.lamixAlive { panel.orderFrontRegardless() } else { panel.orderOut(nil) }   // lamix 没在跑 → 不显示
    }

    /// 窗口中心不在任何屏幕上（外接屏拔掉、分辨率变化）→ 挪到主屏右上角并记住新位置
    func ensureOnScreen() {
        guard panel != nil else { return }
        let f = panel.frame
        let mid = NSPoint(x: f.midX, y: f.midY)
        if NSScreen.screens.contains(where: { $0.frame.contains(mid) }) { return }
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let o = NSPoint(x: screen.maxX - f.width - 16, y: screen.maxY - 260)
        panel.setFrameOrigin(o)
        UserDefaults.standard.set(Double(o.x), forKey: "originX")
        UserDefaults.standard.set(Double(o.y), forKey: "originY")
    }

    private func restorePosition() {
        let d = UserDefaults.standard
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        var origin: NSPoint
        if d.object(forKey: "originX") != nil {
            origin = NSPoint(x: d.double(forKey: "originX"), y: d.double(forKey: "originY"))
        } else {
            origin = NSPoint(x: screen.maxX - baseWidth - 16, y: screen.maxY - 260)   // 默认贴右上角，往下一点
        }
        panel.setFrameOrigin(origin)
    }

    private func drag(_ tr: CGSize, ended: Bool) {
        let delta = CGSize(width: tr.width - lastDrag.width, height: tr.height - lastDrag.height)
        lastDrag = ended ? .zero : tr
        var o = panel.frame.origin
        o.x += delta.width
        o.y -= delta.height
        panel.setFrameOrigin(o)
        if ended {
            UserDefaults.standard.set(Double(o.x), forKey: "originX")
            UserDefaults.standard.set(Double(o.y), forKey: "originY")
        }
    }
}

@main
struct Entry {
    static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)   // 不占 Dock、不抢焦点
        app.run()
    }
}

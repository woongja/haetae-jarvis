// HaetaeBubble desktop HUD: subtitle (bottom), task cards (right), info cards (left).
// Data: Holodesk GET /api/hud (token-protected SSE, loopback). Panels never take focus and let
// clicks through (ignoresMouseEvents); only a small ✕ child panel per HUD panel is clickable.
// Panels are created on demand and released when hidden. One-shot hide timers, no polling.
import AppKit
import QuartzCore

// MARK: - Sanitizing (the server sanitizes too; this is the second line)

func hudClean(_ v: Any?, _ cap: Int) -> String {
    let s = (v as? String) ?? ""
    let scalars = s.unicodeScalars.map { CharacterSet.controlCharacters.contains($0) || CharacterSet.newlines.contains($0) ? " " : Character($0) }
    let one = String(scalars).split(separator: " ", omittingEmptySubsequences: true).joined(separator: " ")
    return one.count > cap ? String(one.prefix(cap - 1)) + "…" : one
}

/// Keeps the tail of a long subtitle so the newest words stay visible in two lines.
func hudTail(_ s: String, _ cap: Int) -> String {
    s.count > cap ? "…" + String(s.suffix(cap - 1)) : s
}

struct HudTask: Equatable {
    let id: String, title: String, status: String, statusKo: String, next: String, priv: Bool, kind: String
    let pct: Int?, now: String, agent: String          // worker progress (pct nil = indeterminate)
    let elapsed: Int
    let profile: String                                  // private | browser | app | dev | web (allowlist)
    let eta: Int?                                        // optional eta_s from the daemon (not sent yet)

    init?(_ o: [String: Any]) {
        let id = hudClean(o["id"], 40)
        guard !id.isEmpty else { return nil }
        self.id = id
        priv = (o["private"] as? Bool) ?? false
        kind = hudClean(o["kind"], 12)
        // Private tasks: kind only, whatever the server sent.
        title = priv ? "" : hudClean(o["title"], 60)
        next = priv ? "" : hudClean(o["next"], 60)
        status = hudClean(o["status"], 20)
        statusKo = hudClean(o["status_ko"], 12)
        // progress = {step, agent, tool, n_tools, pct|null}; private tasks carry step only
        let pr = (o["progress"] as? [String: Any]) ?? [:]
        if let p = pr["pct"] as? Int, !(pr["pct"] is Bool) { pct = max(0, min(100, p)) }
        else if let d = pr["pct"] as? Double { pct = max(0, min(100, Int(d))) } else { pct = nil }
        let step = hudClean(pr["step"], 60)
        let tool = priv ? "" : hudClean(pr["tool"], 24)
        let nTools = priv ? 0 : max(0, min(999, (pr["n_tools"] as? Int) ?? 0))
        var line = step
        if !tool.isEmpty { line += (line.isEmpty ? "" : " · ") + tool }
        if nTools > 1 { line += " (도구 \(nTools))" }
        now = line
        agent = priv ? "" : hudClean(pr["agent"], 14)
        elapsed = max(0, min(10_000_000, (o["elapsed_s"] as? Int) ?? 0))
        let pf = hudClean(o["profile"], 8)
        profile = priv ? "private" : (["web", "browser", "app", "dev"].contains(pf) ? pf : "web")
        if let e = o["eta_s"] as? Int, !(o["eta_s"] is Bool) { eta = max(0, min(10_000_000, e)) } else { eta = nil }
    }

    /// Identity/status part: a change here pops the task panel up; pct/now-only changes just refresh it.
    var key: String { id + "|" + status + "|" + title + "|" + next }
    var active: Bool { status == "running" || status == "queued" }

    var shownTitle: String {
        if priv { return (kind.isEmpty ? "비공개" : kind) + " 작업" }
        return title.isEmpty ? "작업" : title
    }

    var chip: (String, CGColor) {
        let label = statusKo.isEmpty ? HudTask.ko[status] ?? status : statusKo
        switch status {
        case "running", "queued": return (label, rgb(64, 132, 255))
        case "needs_confirm", "awaiting_approval", "login_required": return (label, rgb(255, 176, 64))
        case "done": return (label, rgb(70, 200, 140))
        case "failed", "timeout", "denied", "expired", "interrupted": return (label, rgb(255, 96, 110))
        default: return (label, rgb(120, 126, 140))
        }
    }
    static let ko = ["running": "진행 중", "queued": "대기", "needs_confirm": "승인 필요", "awaiting_approval": "승인 대기",
                     "done": "완료", "failed": "실패", "timeout": "시간 초과", "cancelled": "취소", "partial": "일부 완료",
                     "login_required": "로그인 필요", "interrupted": "중단", "denied": "거절", "expired": "만료"]
}

/// What the HUD shows, fed by Holodesk /api/hud:
/// hello / wake / turn_start / subtitle{role,text,dim} / subtitle_end / turn_end / tasks / state / card.
struct HudModel {
    var subtitle = ""          // assistant sentences of this turn, newest tail kept
    var user = ""              // the user's utterance (dim)
    var speaking = false
    var tasks: [HudTask] = []
    var pending = 0
    var info: [HudCard] = []
    var pendingItems: [HudPending] = []
    var workers = (active: 0, max: 0)
    var muted = false          // from hello/state on this channel (OR'ed with the bubble's own mute state)
    var appended = 0            // characters the last assistant subtitle added (typewriter)
    var holodeskVisible = false // Holodesk page on screen shows its own captions: no HUD subtitle then
    var taint = (on: false, left: 0)  // daemon: brain read external text, N user turns still limited (flag + count only)
    var turnActive = false      // between turn_start and subtitle_end/turn_end
    var voiced = false          // TTS started in this turn (state speaking / assistant subtitle)
    var heldCard: HudCard?      // answer card waiting for speech to start

    struct Effect: OptionSet { let rawValue: Int
        static let subtitle = Effect(rawValue: 1), tasks = Effect(rawValue: 2), info = Effect(rawValue: 4), subtitleDone = Effect(rawValue: 8),
                   clearInfo = Effect(rawValue: 16), hideSubtitle = Effect(rawValue: 256), progress = Effect(rawValue: 32), approvals = Effect(rawValue: 64), workers = Effect(rawValue: 128),
                   taint = Effect(rawValue: 512), finished = Effect(rawValue: 1024)
    }

    mutating func apply(_ ev: [String: Any], muted extMuted: Bool) -> Effect {
        var fx: Effect = []
        let type = ev["type"] as? String ?? ""
        if type == "hello" || type == "state" || type == "presence" {
            if let m = ev["muted"] as? Bool { muted = m }
            if let st = ev["state"] as? String, st == "muted" { muted = true }
            if let v = ev["holodesk_visible"] as? Bool, v != holodeskVisible {
                holodeskVisible = v
                if v { fx.insert(.hideSubtitle) }
            }
            if type == "state", (ev["state"] as? String) == "speaking" { fx.formUnion(startVoice()) }
        }
        let quiet = muted || extMuted
        switch type {
        case "hello":
            fx.formUnion(setTasks(ev).intersection([.approvals, .workers, .taint]))   // no task panel pop-up from hello
        case "wake":
            if !quiet { fx.formUnion([.tasks, .approvals]) }
        case "turn_start":
            if quiet { break }
            subtitle = ""
            user = ""
            appended = 0
            speaking = true
            turnActive = true
            voiced = false
            heldCard = nil
            if !info.isEmpty { info = []; fx.insert(.clearInfo) }    // cards belong to one answer
            fx.insert(.tasks)
        case "subtitle":
            if quiet { break }
            let text = hudClean(ev["text"], 200)
            if text.isEmpty { break }
            if (ev["role"] as? String) == "user" {
                user = hudTail(text, 80)
                appended = 0
            } else {
                appended = text.count + (subtitle.isEmpty ? 0 : 1)
                subtitle = hudTail(subtitle.isEmpty ? text : subtitle + " " + text, 160)
                fx.formUnion(startVoice())               // a sentence starts playing = TTS speaking
            }
            speaking = true
            fx.insert(.subtitle)
        case "subtitle_end", "turn_end":
            if speaking || type == "subtitle_end" { fx.insert(.subtitleDone) }
            speaking = false
            turnActive = false
            if let c = heldCard { info = [c]; heldCard = nil; fx.insert(.info) }   // no TTS: show at the answer's end
        case "tasks":
            fx.formUnion(setTasks(ev))     // shown on change, also while muted
        case "card":
            if quiet { break }
            guard let c = HudCard(ev) else { break }
            // answer cards open when TTS starts speaking; task summaries (not tied to a turn) open now
            if c.kind == .summary || !turnActive || voiced { info = [c]; fx.insert(.info) } else { heldCard = c }
        default: break
        }
        return fx
    }

    private mutating func startVoice() -> Effect {
        guard turnActive, !voiced else { return [] }
        voiced = true
        if let c = heldCard { info = [c]; heldCard = nil; return [.info] }
        return []
    }

    /// Returns .tasks for a structural change (new task, status, pending count), .progress for
    /// pct/now-only changes, .approvals when the pending items changed, .workers for the worker count.
    static let terminal: Set<String> = ["done", "partial", "failed", "timeout", "cancelled", "interrupted", "denied", "expired"]

    private mutating func setTasks(_ ev: [String: Any]) -> Effect {
        var fx: Effect = []
        let newTasks = Array(((ev["tasks"] as? [[String: Any]]) ?? []).compactMap(HudTask.init).prefix(6))
        let p = ev["pending"]
        let newPending = max(0, min(99, (p as? [Any])?.count ?? (p as? Int) ?? 0))
        let items = ((p as? [[String: Any]]) ?? []).compactMap(HudPending.init)
        if newTasks.map({ $0.key }) != tasks.map({ $0.key }) || newPending != pending { fx.insert(.tasks) }
        else if newTasks != tasks { fx.insert(.progress) }
        if items != pendingItems { fx.insert(.approvals) }
        // a task we saw running is now done/failed: the overlay shows it for a few seconds
        let wasActive = Set(tasks.filter { $0.active }.map { $0.id })
        if newTasks.contains(where: { wasActive.contains($0.id) && HudModel.terminal.contains($0.status) }) { fx.insert(.finished) }
        tasks = newTasks
        pending = newPending
        pendingItems = items
        if let t = ev["taint"] as? [String: Any] {
            let on = (t["on"] as? Bool) == true
            let left = on ? max(0, min(9, (t["turns_left"] as? Int) ?? 0)) : 0
            if on != taint.on || left != taint.left { taint = (on && left > 0, left); fx.insert(.taint) }
        }
        if let w = ev["workers"] as? [String: Any] {
            let nw = (active: max(0, min(9, (w["running"] as? Int) ?? 0)), max: max(0, min(9, (w["max"] as? Int) ?? 0)))
            if nw != workers { workers = nw; fx.insert(.workers) }
        }
        return fx
    }
}

// MARK: - Panels

/// Visible frame of the HUD screen. Probe-only override (HAETAE_BUBBLE_PROBE_SCREEN, "w,h") for small-screen tests.
var HUD_SCREEN_OVERRIDE: NSRect?
func hudScreen() -> NSRect {
    HUD_SCREEN_OVERRIDE ?? (NSScreen.screens.first ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 875)
}

/// Glass card view: dark frosted glass (hudWindow material + slate tint at 45%), 1 px white border at
/// 18%, a faint 1 px highlight inside the top edge. Radius 18 by default.
class GlassView: NSView {
    init(frame: NSRect, radius: CGFloat = 18, tint: CGFloat = 0.45, border: CGFloat = 0.18) {
        super.init(frame: frame)
        wantsLayer = true
        let fx = NSVisualEffectView(frame: bounds)
        fx.material = .hudWindow
        fx.blendingMode = .behindWindow
        fx.state = .active
        fx.appearance = NSAppearance(named: .vibrantDark)
        fx.wantsLayer = true
        fx.layer?.cornerRadius = radius
        fx.layer?.masksToBounds = true
        fx.autoresizingMask = [.width, .height]
        addSubview(fx)
        let t = CALayer()
        t.frame = bounds
        t.cornerRadius = radius
        t.backgroundColor = rgb(15, 23, 42, tint)
        t.borderWidth = 1
        t.borderColor = rgb(255, 255, 255, border)
        let hl = CALayer()                                  // top-edge highlight
        hl.frame = CGRect(x: radius, y: bounds.height - 2, width: max(0, bounds.width - 2 * radius), height: 1)
        hl.backgroundColor = rgb(255, 255, 255, 0.15)
        layer?.addSublayer(t)
        layer?.addSublayer(hl)
    }
    required init?(coder: NSCoder) { fatalError() }
}

func hudLabel(_ text: String, size: CGFloat, weight: NSFont.Weight = .regular, color: NSColor, lines: Int) -> NSTextField {
    let l = NSTextField(wrappingLabelWithString: text)
    l.font = NSFont.systemFont(ofSize: size, weight: weight)
    l.textColor = color
    l.maximumNumberOfLines = lines
    l.lineBreakMode = .byTruncatingTail
    l.cell?.truncatesLastVisibleLine = true
    l.isSelectable = false
    return l
}

/// One HUD panel (click-through) plus its clickable ✕ child panel.
final class HudPanel {
    let panel: OrbPanel
    let close: OrbPanel
    init(frame: NSRect, content: NSView, closeSize: CGFloat = 18, onClose: @escaping () -> Void) {
        panel = makePanel(frame)
        panel.ignoresMouseEvents = true
        panel.contentView = content
        close = makePanel(NSRect(x: frame.maxX - closeSize - 4, y: frame.maxY - closeSize - 4, width: closeSize, height: closeSize))
        let b = CloseButton(frame: NSRect(x: 0, y: 0, width: closeSize, height: closeSize), action: onClose)
        close.contentView = b
        panel.addChildWindow(close, ordered: .above)
    }
    func show() {
        panel.alphaValue = 0
        panel.orderFrontRegardless()
        close.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { c in c.duration = 0.18; panel.animator().alphaValue = 1 }
    }
    func dismiss() {
        panel.removeChildWindow(close)
        close.orderOut(nil)
        panel.orderOut(nil)
        close.close()
        panel.close()
    }
    var visible: Bool { panel.isVisible }
}

final class CloseButton: NSView {
    let action: () -> Void
    init(frame: NSRect, action: @escaping () -> Void) {
        self.action = action
        super.init(frame: frame)
        wantsLayer = true
        layer?.cornerRadius = frame.width / 2
        layer?.backgroundColor = rgb(30, 36, 60, 0.9)
        let x = CAShapeLayer()
        let p = CGMutablePath()
        let lo = bounds.midX - 3, hi = bounds.midX + 3
        p.move(to: CGPoint(x: lo, y: lo)); p.addLine(to: CGPoint(x: hi, y: hi))
        p.move(to: CGPoint(x: hi, y: lo)); p.addLine(to: CGPoint(x: lo, y: hi))
        x.path = p
        x.strokeColor = rgb(220, 228, 255)
        x.lineWidth = 1.4
        x.lineCap = .round
        x.contentsScale = NSScreen.main?.backingScaleFactor ?? 2
        layer?.addSublayer(x)
        toolTip = "닫기"
    }
    required init?(coder: NSCoder) { fatalError() }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseUp(with event: NSEvent) { action() }
}

// MARK: - Controller

final class HudController {
    var model = HudModel()
    let pixel = PixelSubtitle()                  // subtitle (floating text by default, retro pixel box as an option)
    let overlay = HudOverlay()                   // idle pills + overlay (task card, frame)
    private(set) var infoPanel: HudPanel?
    private var subHide: DispatchWorkItem?
    private var sideHide: DispatchWorkItem?
    let glow = EdgeGlow()
    var approvals: ApprovalController? {         // set by the app (needs the POST client)
        didSet {
            approvals?.onShow = { [weak self] in self?.overlay.expand("approval") }
            approvals?.onActivity = { [weak self] in self?.overlay.touch() }
            approvals?.onDecided = { [weak self] in self?.overlay.collapse() }
            approvals?.onFold = { [weak self] in self?.overlay.collapse() }
        }
    }
    var onWorkers: ((Int, Int) -> Void)?
    var onTaint: ((Bool, Int) -> Void)?
    var onChip: ((String) -> Void)?              // profile chip for the top-left status pill
    var panelsEnabled = true            // right-click "HUD 켜기/끄기"
    var glowEnabled = true              // right-click "작업 중 효과 켜기/끄기"
    var subtitleLinger: Double = 4      // after speech ends
    var sideLinger: Double = 8          // info card: after the last activity

    init() { overlay.hud = self }

    var taskPanel: GlassPanel? { overlay.taskCard }

    func handle(_ ev: [String: Any], muted: Bool) {
        if ev["type"] as? String == "estop" { emergencyStop(); return }
        if glowEnabled { working(ev) }
        guard panelsEnabled else { return }
        let fx = model.apply(ev, muted: muted)
        if fx.contains(.hideSubtitle) { hideSubtitle() }
        if !model.holodeskVisible {            // duplicate captions otherwise; cards and widgets still show
            if fx.contains(.subtitle) { showSubtitle(linger: nil) }
            if fx.contains(.subtitleDone) { showSubtitle(linger: subtitleLinger) }
        }
        if fx.contains(.clearInfo) { hideInfo() }
        if fx.contains(.info) { showInfo() }
        if fx.contains(.approvals) {
            approvals?.update(model.pendingItems, popUp: (ev["type"] as? String) == "wake")   // a new card opens the overlay
        }
        if !fx.intersection([.tasks, .progress, .approvals]).isEmpty {
            overlay.sync()                                     // pills + the open card; no pop-up from progress
            if fx.contains(.tasks) { overlay.touch() }
            onChip?(Profiles.chip(model.tasks))
        }
        if fx.contains(.finished), ProcessInfo.processInfo.systemUptime >= suppressFlashUntil { overlay.expand("flash") }
        if fx.contains(.workers) { onWorkers?(model.workers.active, model.workers.max) }
        if fx.contains(.taint) { onTaint?(model.taint.on, model.taint.left) }
        if fx.contains(.info) { armSide() }
    }

    private var suppressFlashUntil: TimeInterval = 0

    func emergencyStop() {
        // A trailing subtitle_end must not reveal a held answer. Keep the pending approval pill accessible.
        model.heldCard = nil
        model.info = []
        model.subtitle = ""
        model.user = ""
        model.speaking = false
        model.turnActive = false
        suppressFlashUntil = ProcessInfo.processInfo.systemUptime + 4
        hideSubtitle()
        hideInfo()
        overlay.collapse()
        glow.reset()
    }

    func hideAll() {
        hidePanels()
        glow.reset()
    }

    func hidePanels() {
        hideSubtitle(); hideInfo()
        overlay.teardown()
        approvals?.hide()
        subHide?.cancel(); sideHide?.cancel()
        onChip?("")
    }

    /// Edge glow while 자비스 works before it speaks: on at turn_start / state thinking, off when
    /// speech starts (assistant subtitle, state speaking) or the turn ends. Not tied to mute
    /// (mute only closes the mic) and not to background task events.
    func working(_ ev: [String: Any]) {
        switch ev["type"] as? String ?? "" {
        case "wake": glow.set(.listening)
        case "turn_start": if glow.mode == .off || glow.mode == .listening { glow.set(.thinking) }
        case "state":
            switch ev["state"] as? String ?? "" {
            case "listening", "heard": glow.set(.listening)
            case "searching", "tool", "working": glow.set(.searching)
            case "thinking": glow.set(.thinking)
            case "speaking": glow.set(.speaking)
            case "idle", "unavailable", "starting": glow.set(.off)
            default: break                      // "muted": mute only closes the mic
            }
        case "tool": glow.set(.searching)
        case "subtitle": if (ev["role"] as? String) != "user" { glow.set(.speaking) }
        case "subtitle_end", "turn_end": glow.set(.off)
        default: break
        }
    }

    // -- subtitle (bottom centre) with typewriter reveal; the user's words dim above (floating style)
    private func showSubtitle(linger: Double?) {
        if let l = linger {                        // the turn's speech ended
            pixel.lingerAfterEnd = l
            if pixel.visible { pixel.end() }
            return
        }
        if model.subtitle.isEmpty { return }               // 자비스's lines only (a user line alone shows nothing)
        pixel.update(text: model.subtitle, appended: model.appended, user: pixel.style == .float ? model.user : "")
    }

    private func hideSubtitle() { pixel.hide() }

    /// Kept for the progress report in state (bar shown for a known pct or an active task).
    private func showsBar(_ t: HudTask) -> Bool { t.pct != nil || t.active }

    // -- info cards (left, below the orb)
    private func showInfo() {
        guard let card = model.info.first else { return }
        let vf = screen
        let v = cardView(card, width: 300)
        let h = v.frame.height
        replace(&infoPanel, frame: NSRect(x: vf.minX + 16, y: vf.maxY - 80 - h, width: 300, height: h), content: v) { [weak self] in self?.hideInfo() }
    }

    private var screen: NSRect { hudScreen() }

    private func hideInfo() { infoPanel?.dismiss(); infoPanel = nil }

    // -- helpers
    private func replace(_ slot: inout HudPanel?, frame: NSRect, content: NSView, onClose: @escaping () -> Void) {
        let wasVisible = slot != nil
        slot?.dismiss()
        let p = HudPanel(frame: frame, content: content, onClose: onClose)
        slot = p
        if wasVisible {
            p.panel.orderFrontRegardless(); p.close.orderFrontRegardless()   // update in place, no fade
        } else {
            p.show()
        }
    }

    /// The info card hides after `sideLinger` s without activity; speech keeps it up.
    private func armSide() {
        sideHide?.cancel()
        let item = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            if self.model.speaking { self.armSide(); return }
            self.hideInfo()
            self.model.info = []                 // no clear event: a card lives for one answer
        }
        sideHide = item
        DispatchQueue.main.asyncAfter(deadline: .now() + sideLinger, execute: item)
    }

    var state: [String: Any] {
        glow.state.merging(panelState) { a, _ in a }.merging(approvals?.state ?? [:]) { a, _ in a }.merging(overlay.state) { a, _ in a }
    }

    private var panelState: [String: Any] {
        ["profile_chip": Profiles.chip(model.tasks),
         "taint": [model.taint.on, model.taint.left] as [Any], "held_card": model.heldCard != nil,
         "task_frame": taskPanel.map { [$0.card.minY, $0.card.maxY] } ?? [],
         "approval_frame": approvals?.frame.map { [$0.minY, $0.maxY] } ?? [], "subtitle": pixel.visible, "tasks": taskPanel != nil, "info": infoPanel != nil,
         "subtitle_shown": pixel.shownText, "arrow": pixel.arrow, "pixel_font": PixelFont.name, "subtitle_style": pixel.style.rawValue,
         "subtitle_user": pixel.userShown, "subtitle_close": pixel.closeGeometry,
         "subtitle_text": model.subtitle, "user": model.user,
         "task_titles": model.tasks.prefix(4).map { $0.shownTitle }, "pending": model.pending,
         "info_lines": model.info.first?.lines ?? [], "info_kind": model.info.first?.kind.rawValue ?? "",
         "info_text": model.info.first?.allText ?? [], "info_header": model.info.first?.shownHeader ?? [],
         "task_progress": model.tasks.prefix(4).map { ["pct": $0.pct ?? -1, "now": $0.now, "agent": $0.agent, "bar": showsBar($0)] as [String: Any] },
         "workers": [model.workers.active, model.workers.max],
         // everything but the pills, the approval card and the 접기 controls lets clicks through
         "click_through": [pixel.hp, infoPanel].compactMap { $0 }.allSatisfy { $0.panel.ignoresMouseEvents && !$0.close.ignoresMouseEvents }
            && (taskPanel?.panel.ignoresMouseEvents ?? true) && (overlay.state["frame_click_through"] as? Bool ?? true),
         "key": [pixel.hp, infoPanel].compactMap { $0 }.contains { $0.panel.isKeyWindow || $0.close.isKeyWindow }
            || (taskPanel?.panel.isKeyWindow ?? false) || (overlay.state["pills_key"] as? Bool ?? false)]
    }
}

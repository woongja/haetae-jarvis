// HUD redesign (2026-12-14, "chosen design"): idle pills + overlay mode, floating subtitle text.
//
// Idle: small glass pills 56 pt from the screen edges: W orb + status pill (top-left, main.swift),
// a task summary pill (top-right) and a "승인 대기" pill (bottom-right). The pills are the only new
// panels that take clicks: non-activating, never key, real mouse clicks only (same checks as the
// approval buttons), and a pill click only EXPANDS the overlay. It never approves anything.
// Overlay: opens on a pill click, on a new approval card, and for 3 s when a task finishes or fails.
// A click-through frame (rounded rect inset 14, radius 48, light dim) plus the task card (top-right)
// and the approval card (bottom-right, Approval.swift). It closes with "접기", after 8 s without
// changes (never while the mouse is over a card or an approval is armed), and after a decision.
// Outside clicks cannot close it: that would need a panel capturing every click on the screen.
import AppKit
import QuartzCore

// MARK: - Real-click check (shared by the approval buttons and the pills)

/// nil = a real hardware click on `v`; otherwise the reason it is refused.
func realClickReject(_ v: NSView, _ e: NSEvent, phase: NSEvent.EventType) -> String? {
    guard e.type == phase else { return "type" }
    guard e.timestamp > 0 else { return "timestamp" }
    guard let w = v.window, e.window === w, w.isVisible, w.occlusionState.contains(.visible) else { return "window" }
    guard NSApp.currentEvent === e else { return "not_from_event_stream" }
    let p = v.convert(e.locationInWindow, from: nil)
    guard v.bounds.contains(p), let hit = w.contentView?.hitTest(w.contentView!.convert(e.locationInWindow, from: nil)), hit === v else {
        return "not_under_cursor"
    }
    if let cg = e.cgEvent {
        // Hardware clicks come from the HID system event source; CGEventPost-style injection does not.
        if cg.getIntegerValueField(.eventSourceStateID) != Int64(CGEventSourceStateID.hidSystemState.rawValue) { return "synthetic_source" }
    } else {
        return "no_cgevent"
    }
    return nil
}

/// A clickable pill (or the "접기" control): real mouse clicks only, no keyboard or accessibility
/// activation, subviews never take the click. Its action only opens or closes HUD panels.
final class PillButton: NSView {
    var onClick: (() -> Void)?
    var onReject: ((String) -> Void)?
    private var downOnSelf = false

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
    }
    required init?(coder: NSCoder) { fatalError() }

    override var acceptsFirstResponder: Bool { false }
    override func isAccessibilityElement() -> Bool { false }
    override func accessibilityPerformPress() -> Bool { false }
    override func keyDown(with event: NSEvent) {}
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { frame.contains(point) ? self : nil }

    override func mouseDown(with e: NSEvent) {
        if let r = realClickReject(self, e, phase: .leftMouseDown) { downOnSelf = false; onReject?(r); return }
        downOnSelf = true
        alphaValue = 0.8
    }

    override func mouseUp(with e: NSEvent) {
        alphaValue = 1
        defer { downOnSelf = false }
        guard downOnSelf else { onReject?("no_down"); return }
        if let r = realClickReject(self, e, phase: .leftMouseUp) { onReject?(r); return }
        onClick?()
    }

    /// Probe-only entry. Does nothing unless PROBE_TRUST_CLICKS.
    func probeClick() { if PROBE_TRUST_CLICKS { onClick?() } }
}

/// Full screen frame of the HUD screen (pills and cards are placed from the real edges).
func hudFull() -> NSRect {
    HUD_SCREEN_OVERRIDE ?? (NSScreen.screens.first ?? NSScreen.main)?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
}

/// y of a top edge `inset` pt below the screen top, kept below the menu bar.
func hudTop(_ inset: CGFloat) -> CGFloat { min(hudFull().maxY - inset, hudScreen().maxY - 6) }
/// y of a bottom edge `inset` pt above the screen bottom, kept above the Dock.
func hudBottom(_ inset: CGFloat) -> CGFloat { max(hudFull().minY + inset, hudScreen().minY + 12) }
/// x of a right edge `inset` pt from the screen's right edge.
func hudRight(_ inset: CGFloat) -> CGFloat { min(hudFull().maxX - inset, hudScreen().maxX - 8) }

let SKY = rgb(56, 189, 248), PURPLE = rgb(168, 85, 247)

func label(_ s: String, _ size: CGFloat, _ weight: NSFont.Weight = .regular, alpha: CGFloat = 1, align: NSTextAlignment = .left) -> NSTextField {
    let l = hudLabel(s, size: size, weight: weight, color: NSColor(white: 1, alpha: alpha), lines: 1)
    l.alignment = align
    return l
}

func symbol(_ name: String, size: CGFloat, color: NSColor) -> NSImageView {
    let iv = NSImageView()
    if let img = NSImage(systemSymbolName: name, accessibilityDescription: nil)?
        .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: size, weight: .medium)) {
        iv.image = img
    }
    iv.contentTintColor = color
    iv.imageScaling = .scaleNone
    return iv
}

/// Glass capsule pill content (inside a PillButton).
func pillBackground(_ size: NSSize) -> GlassView {
    let g = GlassView(frame: NSRect(origin: .zero, size: size), radius: size.height / 2, tint: 0.34, border: 0.40)
    return g
}

/// A clickable pill panel: non-activating, never key, takes clicks (real clicks only).
func pillPanel(_ frame: NSRect, _ button: PillButton) -> OrbPanel {
    let p = makePanel(frame)
    p.ignoresMouseEvents = false
    p.contentView = button
    p.hasShadow = true
    return p
}

/// "접기" control (real clicks only; it only closes the overlay).
func foldButton(_ action: @escaping () -> Void) -> PillButton {
    let b = PillButton(frame: NSRect(x: 0, y: 0, width: 50, height: 24))
    b.layer?.cornerRadius = 8
    b.layer?.borderWidth = 1
    b.layer?.borderColor = rgb(255, 255, 255, 0.25)
    b.layer?.backgroundColor = rgb(255, 255, 255, 0.04)
    let l = label("접기", 11, .medium, alpha: 0.9, align: .center)
    l.frame = NSRect(x: 0, y: 4, width: 50, height: 15)
    b.addSubview(l)
    b.onClick = action
    return b
}

/// Gradient progress bar (#38bdf8 -> #a855f7, cyan glow). pct nil = a moving shimmer.
func glowBar(_ r: NSRect, pct: Int?, color: CGColor? = nil) -> NSView {
    let v = NSView(frame: r.insetBy(dx: 0, dy: -8))           // room for the glow
    v.wantsLayer = true
    let track = CALayer()
    track.frame = CGRect(x: 0, y: 8, width: r.width, height: r.height)
    track.backgroundColor = rgb(255, 255, 255, 0.08)
    track.cornerRadius = r.height / 2
    v.layer?.addSublayer(track)
    let fill = CAGradientLayer()
    fill.startPoint = CGPoint(x: 0, y: 0.5)
    fill.endPoint = CGPoint(x: 1, y: 0.5)
    fill.cornerRadius = r.height / 2
    fill.shadowColor = SKY
    fill.shadowOpacity = 0.6
    fill.shadowRadius = 6
    fill.shadowOffset = .zero
    if let c = color {
        fill.colors = [c, c]
        fill.frame = CGRect(x: 0, y: 8, width: r.width, height: r.height)
        fill.shadowColor = c
    } else if let p = pct {
        fill.colors = [SKY, PURPLE]
        fill.frame = CGRect(x: 0, y: 8, width: max(r.height, r.width * CGFloat(p) / 100), height: r.height)
    } else {
        let clip = CALayer()
        clip.frame = track.frame
        clip.masksToBounds = true
        clip.cornerRadius = r.height / 2
        fill.colors = [rgb(56, 189, 248, 0.05), rgb(168, 85, 247, 0.8), rgb(56, 189, 248, 0.05)]
        fill.frame = CGRect(x: -r.width * 0.4, y: 0, width: r.width * 0.4, height: r.height)
        fill.shadowOpacity = 0
        if !EdgeGlow.reduceMotion {
            let a = CABasicAnimation(keyPath: "position.x")
            a.fromValue = -r.width * 0.2
            a.toValue = r.width * 1.2
            a.duration = 1.6
            a.repeatCount = .infinity
            fill.add(a, forKey: "shimmer")
        } else {
            fill.frame = CGRect(x: 0, y: 0, width: r.width, height: r.height)
        }
        clip.addSublayer(fill)
        v.layer?.addSublayer(clip)
        return v
    }
    v.layer?.addSublayer(fill)
    return v
}

/// One glass card panel (task card / approval card). The window shadow is the card's drop shadow.
final class GlassPanel {
    let panel: OrbPanel
    let card: NSRect
    private(set) var foldPanel: OrbPanel?
    private(set) var fold: PillButton?

    init(frame: NSRect, content: NSView, clickable: Bool) {
        card = frame
        panel = makePanel(frame)
        panel.ignoresMouseEvents = !clickable
        panel.contentView = content
        panel.hasShadow = true
    }

    /// "접기" as a clickable child panel (for click-through cards), at `at` in card coordinates.
    func addFold(at: NSPoint, _ action: @escaping () -> Void) {
        let b = foldButton(action)
        let p = makePanel(NSRect(x: card.minX + at.x, y: card.minY + at.y, width: b.frame.width, height: b.frame.height))
        p.ignoresMouseEvents = false
        p.contentView = b
        panel.addChildWindow(p, ordered: .above)
        foldPanel = p
        fold = b
    }

    func show(fade: Bool) {
        panel.alphaValue = fade ? 0 : 1
        panel.orderFrontRegardless()
        foldPanel?.orderFrontRegardless()
        panel.invalidateShadow()
        if fade { NSAnimationContext.runAnimationGroup { c in c.duration = 0.18; panel.animator().alphaValue = 1 } }
    }

    func dismiss() {
        if let f = foldPanel { panel.removeChildWindow(f); f.orderOut(nil); f.close() }
        panel.orderOut(nil)
        panel.close()
    }
}

// MARK: - Floating subtitle text (default subtitle style; Pixel.swift keeps the retro box)

protocol SubtitleBox: AnyObject {
    var text: String { get set }
    var arrowShown: Bool { get }
    func setArrow(_ on: Bool)
}

extension PixelBoxView: SubtitleBox {}

/// Box-less subtitle: white text with two shadows (a soft 12 pt blur at 55% black and a tight 1 pt
/// one at 35%) so it reads over white editors and dark wallpapers alike. Optional faint scrim.
/// Bottom-aligned, centred, newest words kept (fitTail). The "ended" mark is a small breathing dot.
final class FloatTextView: NSView, SubtitleBox {
    var text = "" { didSet { if text != oldValue { layoutText(); needsDisplay = true } } }
    let font: NSFont
    let dim: Bool
    let maxLines: Int
    private let dot = CALayer()
    private var shown = ""
    private var textRect = NSRect.zero
    private(set) var firstLine = NSRect.zero

    init(frame: NSRect, dim: Bool, fontSize: CGFloat, maxLines: Int, scrim: Bool) {
        self.dim = dim
        self.maxLines = maxLines
        font = NSFont.systemFont(ofSize: fontSize, weight: dim ? .regular : .medium)
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = scrim ? rgb(0, 0, 0, 0.25) : .clear
        layer?.cornerRadius = 14
        dot.frame = CGRect(x: frame.width / 2 - 3, y: 1, width: 6, height: 6)
        dot.cornerRadius = 3
        dot.backgroundColor = rgb(255, 255, 255, 0.85)
        dot.shadowColor = rgb(0, 0, 0)
        dot.shadowOpacity = 0.5
        dot.shadowRadius = 3
        dot.shadowOffset = .zero
        dot.isHidden = true
        layer?.addSublayer(dot)
    }
    required init?(coder: NSCoder) { fatalError() }
    override var isFlipped: Bool { true }

    var arrowShown: Bool { !dot.isHidden }

    func setArrow(_ on: Bool) {
        if on == arrowShown { return }
        dot.isHidden = !on
        dot.removeAllAnimations()
        if on && !EdgeGlow.reduceMotion { dot.add(EmblemView.loop("opacity", 0.25, 1, 0.6), forKey: "breathe") }
    }

    private lazy var attributes: [NSAttributedString.Key: Any] = {
        let para = NSMutableParagraphStyle()
        para.alignment = .center
        para.lineBreakMode = .byWordWrapping
        para.lineSpacing = 2
        return [.font: font, .paragraphStyle: para, .foregroundColor: NSColor(white: 1, alpha: dim ? 0.78 : 1)]
    }()

    private func layoutText() {
        let w = bounds.width - 24
        let lineH = font.ascender - font.descender + font.leading + 2
        shown = PixelBoxView.fitTail(text, attrs: attributes, width: w, lines: maxLines, lineH: lineH)
        firstLine = .zero
        guard !shown.isEmpty else { return }
        // Measure the first wrapped line of the visible tail, including during typewriter reveal.
        let storage = NSTextStorage(string: shown, attributes: attributes)
        let layout = NSLayoutManager()
        let box = NSTextContainer(size: NSSize(width: w, height: 10_000))
        box.lineFragmentPadding = 0
        layout.addTextContainer(box)
        storage.addLayoutManager(layout)
        layout.ensureLayout(for: box)
        let h = ceil(layout.usedRect(for: box).height)
        let bottomPad: CGFloat = maxLines > 1 ? 12 : 3
        textRect = NSRect(x: 12, y: max(0, bounds.height - bottomPad - h), width: w, height: h)
        let line = layout.lineFragmentUsedRect(forGlyphAt: 0, effectiveRange: nil)
        firstLine = line.offsetBy(dx: textRect.minX, dy: textRect.minY)
    }

    override func draw(_ dirty: NSRect) {
        guard !shown.isEmpty else { return }
        let r = textRect
        var attrs = attributes
        // Readable on white too (user feedback 2026-12-14): dark halo, then a dark outline stroke,
        // then the white fill on top so the stroke only shows outside the glyphs.
        let soft = NSShadow()
        soft.shadowBlurRadius = 10
        soft.shadowOffset = NSSize(width: 0, height: -1)
        soft.shadowColor = NSColor(white: 0, alpha: 0.8)
        var halo = attrs
        halo[.shadow] = soft
        (shown as NSString).draw(with: r, options: [.usesLineFragmentOrigin], attributes: halo)
        var outline = attrs
        outline[.strokeColor] = NSColor(srgbRed: 0.05, green: 0.06, blue: 0.10, alpha: 0.92)
        outline[.strokeWidth] = 9.0              // positive = stroke only; % of the font size, centred on the edge
        (shown as NSString).draw(with: r, options: [.usesLineFragmentOrigin], attributes: outline)
        let tight = NSShadow()
        tight.shadowBlurRadius = 1.5
        tight.shadowOffset = .zero
        tight.shadowColor = NSColor(white: 0, alpha: 0.6)
        attrs[.shadow] = tight
        (shown as NSString).draw(with: r, options: [.usesLineFragmentOrigin], attributes: attrs)
    }
}

// MARK: - Profile chip (top-left status pill)

enum Profiles {
    static let rank = ["private": 5, "browser": 4, "app": 3, "dev": 2, "web": 1]
    static let name = ["private": "Private", "browser": "Browser", "app": "App", "dev": "Dev", "web": "Active"]
    static let icon = ["private": "lock.fill", "browser": "safari", "app": "macwindow",
                       "dev": "chevron.left.forwardslash.chevron.right", "web": "globe"]

    /// The most sensitive running profile (private > browser > app > dev > web) + "+N" for the rest.
    static func chip(_ tasks: [HudTask]) -> String {
        let act = tasks.filter { $0.active }
        guard let top = act.max(by: { (rank[$0.profile] ?? 0) < (rank[$1.profile] ?? 0) }) else { return "" }
        return (name[top.profile] ?? "Active") + (act.count > 1 ? " +\(act.count - 1)" : "")
    }
}

// MARK: - Overlay controller

final class HudOverlay {
    weak var hud: HudController?
    private(set) var isOpen = false
    private(set) var reason = ""
    private(set) var taskCard: GlassPanel?
    private var framePanel: OrbPanel?
    private var frameDim = false
    private(set) var summaryPill: OrbPanel?
    private(set) var summaryBtn: PillButton?
    private(set) var approvalPill: OrbPanel?
    private(set) var approvalBtn: PillButton?
    private(set) var summaryText = ""
    private(set) var approvalPillText = ""
    private var summaryKey = "", approvalKey = ""
    private var collapseItem: DispatchWorkItem?
    private(set) var rows: [[String: Any]] = []
    var idle: Double = 8          // collapse after this long without changes
    var flashHold: Double = 3     // task done/failed: overlay for 3 s
    var hoverCheck = true         // a card under the mouse keeps the overlay open (probes turn it off)
    var pillRejections: [String] = []

    /// why: "pill" (a pill click), "approval" (a new approval card), "flash" (task done/failed).
    func expand(_ why: String) {
        guard let hud = hud, hud.panelsEnabled else { return }
        let wasOpen = isOpen
        if why == "flash" && wasOpen { touch(); layoutTasks(); return }
        isOpen = true
        if !wasOpen || why != "flash" { reason = why }
        showFrame(dim: why != "flash")
        if why == "pill" { hud.approvals?.update(hud.model.pendingItems, popUp: true) }   // the waiting card comes back too
        layoutTasks()
        syncPills()
        arm(why == "flash" && !wasOpen ? flashHold : idle)
    }

    func collapse() {
        collapseItem?.cancel(); collapseItem = nil
        let was = isOpen
        isOpen = false
        reason = ""
        taskCard?.dismiss(); taskCard = nil; rows = []
        framePanel?.orderOut(nil); framePanel?.close(); framePanel = nil
        if was { hud?.approvals?.fold() }
        syncPills()
    }

    /// Something changed: keep the overlay up for another `idle` seconds.
    func touch() { if isOpen { arm(idle) } }

    /// New data: refresh the open card and the pills (no pop-up from here).
    func sync() {
        if isOpen {
            layoutTasks()
            if taskCard == nil && hud?.approvals?.hp == nil { collapse(); return }
        }
        syncPills()
    }

    func teardown() {
        collapse()
        removePill(&summaryPill, &summaryBtn); summaryKey = ""; summaryText = ""
        removePill(&approvalPill, &approvalBtn); approvalKey = ""; approvalPillText = ""
    }

    private func arm(_ s: Double) {
        collapseItem?.cancel()
        let item = DispatchWorkItem { [weak self] in self?.idleFired() }
        collapseItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + s, execute: item)
    }

    private func idleFired() {
        guard isOpen else { return }
        if hud?.approvals?.isArmed == true { arm(idle); return }
        if hoverCheck {
            let m = NSEvent.mouseLocation                        // a position read, no event monitoring
            let cards = [taskCard?.card, hud?.approvals?.frame].compactMap { $0 }
            if cards.contains(where: { $0.insetBy(dx: -8, dy: -8).contains(m) }) { arm(idle); return }
        }
        collapse()
    }

    // -- frame: click-through, below every HUD panel
    private func showFrame(dim: Bool) {
        if framePanel != nil && frameDim == dim { return }
        framePanel?.orderOut(nil); framePanel?.close()
        let full = hudFull()
        let p = makePanel(full)
        p.ignoresMouseEvents = true
        p.level = NSWindow.Level(rawValue: NSWindow.Level.floating.rawValue - 1)   // under the pills and cards
        let v = NSView(frame: NSRect(origin: .zero, size: full.size))
        v.wantsLayer = true
        v.layer?.backgroundColor = dim ? rgb(6, 10, 22, 0.30) : .clear
        let path = CGPath(roundedRect: v.bounds.insetBy(dx: 14, dy: 14), cornerWidth: 48, cornerHeight: 48, transform: nil)
        for (w, a) in [(12.0, 0.10), (1.5, 0.55)] as [(CGFloat, CGFloat)] {
            let s = CAShapeLayer()
            s.path = path
            s.fillColor = nil
            s.strokeColor = rgb(150, 180, 255, a)
            s.lineWidth = w
            v.layer?.addSublayer(s)
        }
        p.contentView = v
        p.alphaValue = 0
        p.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { c in c.duration = 0.2; p.animator().alphaValue = 1 }
        framePanel = p
        frameDim = dim
    }

    // -- task card (top 64 / right 56, 460 wide, up to 3 rows, always above the approval card)
    static func ordered(_ ts: [HudTask]) -> [HudTask] { ts.filter { $0.active } + ts.filter { !$0.active } }

    func layoutTasks() {
        guard let hud = hud, isOpen else { return }
        let tasks = HudOverlay.ordered(hud.model.tasks)
        if tasks.isEmpty && reason != "pill" { taskCard?.dismiss(); taskCard = nil; rows = []; return }
        let w: CGFloat = 460, padX: CGFloat = 26, padY: CGFloat = 20, headH: CGFloat = 26, rowH: CGFloat = 76
        let top = hudTop(64)
        let floorY = (hud.approvals?.frame.map { $0.maxY + 12 }) ?? hudScreen().minY + 8
        let room = top - floorY
        var list = Array(tasks.prefix(3))
        func height(_ n: Int, more: Bool) -> CGFloat { padY * 2 + headH + (n == 0 ? 40 : CGFloat(n) * rowH) + (more ? 20 : 0) }
        while list.count > 1 && height(list.count, more: true) > room { list.removeLast() }
        let more = tasks.count - list.count
        let h = height(list.count, more: more > 0)
        let v = GlassView(frame: NSRect(x: 0, y: 0, width: w, height: h), radius: 22)
        let dot = CALayer()
        dot.frame = CGRect(x: padX, y: h - padY - 16, width: 7, height: 7)
        dot.cornerRadius = 3.5
        dot.backgroundColor = SKY
        dot.shadowColor = SKY; dot.shadowOpacity = 1; dot.shadowRadius = 4; dot.shadowOffset = .zero
        let dotHost = NSView(frame: dot.frame.insetBy(dx: -5, dy: -5)); dotHost.wantsLayer = true; dot.frame.origin = CGPoint(x: 5, y: 5); dotHost.layer?.masksToBounds = false; dotHost.layer?.addSublayer(dot); v.addSubview(dotHost)   // above the glass (UI check 2026-12-14)
        let head = label("진행 중인 작업", 12, .medium, alpha: 0.95)
        head.frame = NSRect(x: padX + 16, y: h - padY - 20, width: 200, height: 16)
        v.addSubview(head)
        var y = h - padY - headH
        rows = []
        if list.isEmpty {
            let l = label("진행 중인 작업이 없어요", 12, alpha: 0.6)
            l.frame = NSRect(x: padX, y: y - 30, width: w - 2 * padX, height: 16)
            v.addSubview(l)
        }
        for (i, t) in list.enumerated() {
            drawRow(t, in: v, top: y, w: w, padX: padX, rowH: rowH)
            y -= rowH
            if i < list.count - 1 {
                let d = CALayer()
                d.frame = CGRect(x: padX, y: y, width: w - 2 * padX, height: 1)
                d.backgroundColor = rgb(255, 255, 255, 0.08)
                v.layer?.addSublayer(d)
            }
        }
        if more > 0 {
            let l = label("외 \(more)개 더", 11, alpha: 0.55)
            l.frame = NSRect(x: padX, y: padY - 2, width: 200, height: 15)
            v.addSubview(l)
        }
        let frame = NSRect(x: hudRight(56) - w, y: top - h, width: w, height: h)
        let p = GlassPanel(frame: frame, content: v, clickable: false)
        p.addFold(at: NSPoint(x: w - padX - 50, y: h - padY - 22)) { [weak self] in self?.collapse() }
        let fresh = taskCard == nil
        taskCard?.dismiss()
        taskCard = p
        p.show(fade: fresh)
    }

    static func etaText(_ t: HudTask) -> String {
        if let e = t.eta { return e >= 60 ? "\(e / 60)분 남음" : "\(max(1, e))초 남음" }
        if !t.active || t.elapsed <= 0 { return "" }
        return t.elapsed >= 60 ? "\(t.elapsed / 60)분째" : "\(t.elapsed)초째"
    }

    private func drawRow(_ t: HudTask, in v: NSView, top: CGFloat, w: CGFloat, padX: CGFloat, rowH: CGFloat) {
        let failed = ["failed", "timeout", "denied", "expired", "interrupted", "cancelled"].contains(t.status)
        let iconName = t.status == "done" ? "checkmark" : failed ? "exclamationmark.triangle" : (Profiles.icon[t.profile] ?? "globe")
        let accent = t.priv ? NSColor(srgbRed: 0.79, green: 0.63, blue: 1, alpha: 1) : NSColor(srgbRed: 0.49, green: 0.77, blue: 1, alpha: 1)
        let ring = NSView(frame: NSRect(x: padX, y: top - 16 - 40, width: 40, height: 40))
        ring.wantsLayer = true
        ring.layer?.cornerRadius = 20
        ring.layer?.borderWidth = 1
        ring.layer?.borderColor = t.priv ? rgb(168, 85, 247, 0.5) : rgb(120, 170, 255, 0.45)
        let ic = symbol(iconName, size: 15, color: accent)
        ic.frame = ring.bounds
        ring.addSubview(ic)
        v.addSubview(ring)
        let x = padX + 40 + 16, right = w - padX
        let title = t.priv ? "메일·일정 작업" : t.shownTitle
        let pctText: String
        if t.active { pctText = (t.priv || t.pct == nil) ? "진행 중" : "\(t.pct!)%" } else { pctText = t.chip.0 }
        let summary = t.priv ? "" : t.now
        let eta = t.priv ? "" : HudOverlay.etaText(t)
        // a one-line row (no summary / ETA, e.g. private) centres the title on the icon (UI check 2026-12-14)
        let dy: CGFloat = summary.isEmpty && eta.isEmpty ? 10 : 0
        let pl = label(pctText, t.active && !t.priv && t.pct != nil ? 17 : 13, .medium, align: .right)
        pl.frame = NSRect(x: right - 90, y: top - 16 - 21 - dy, width: 90, height: 22)
        v.addSubview(pl)
        let tl = label(title, 14, .medium)
        tl.frame = NSRect(x: x, y: top - 16 - 19 - dy, width: right - 96 - x, height: 18)
        v.addSubview(tl)
        if !summary.isEmpty {
            let sl = label(summary, 11, alpha: 0.6)
            sl.frame = NSRect(x: x, y: top - 16 - 38, width: right - 90 - x, height: 15)
            v.addSubview(sl)
        }
        if !eta.isEmpty {
            let el = label(eta, 11, alpha: 0.6, align: .right)
            el.frame = NSRect(x: right - 84, y: top - 16 - 38, width: 84, height: 15)
            v.addSubview(el)
        }
        let barR = NSRect(x: x, y: top - 16 - 52, width: right - x, height: 3)
        if !t.active {
            v.addSubview(glowBar(barR, pct: 100, color: t.chip.1.copy(alpha: 0.8)))
        } else {
            v.addSubview(glowBar(barR, pct: t.priv ? nil : t.pct))
        }
        rows.append(["icon": iconName, "title": title, "summary": summary, "pct": pctText, "eta": eta,
                     "bar": t.priv || t.pct == nil ? (t.active ? "shimmer" : "full") : "pct"])
    }

    // -- idle pills
    private func removePill(_ p: inout OrbPanel?, _ b: inout PillButton?) {
        p?.orderOut(nil); p?.close(); p = nil; b = nil
    }

    func syncPills() {
        guard let hud = hud, hud.panelsEnabled else {
            removePill(&summaryPill, &summaryBtn); removePill(&approvalPill, &approvalBtn)
            summaryKey = ""; approvalKey = ""; summaryText = ""; approvalPillText = ""
            return
        }
        // top-right summary: running tasks + the average of the known percentages (private ones count, no text)
        let act = hud.model.tasks.filter { $0.active }
        if !isOpen && !act.isEmpty {
            let known = act.compactMap { $0.pct }
            let avg = known.isEmpty ? nil : Int((Double(known.reduce(0, +)) / Double(known.count)).rounded())
            summaryText = "작업 \(act.count)개 진행 중" + (avg.map { " · 평균 \($0)%" } ?? "")
            let key = summaryText
            if key != summaryKey || summaryPill == nil {
                summaryKey = key
                removePill(&summaryPill, &summaryBtn)
                let w: CGFloat = avg == nil ? 214 : 300, h: CGFloat = 52
                let b = PillButton(frame: NSRect(x: 0, y: 0, width: w, height: h))
                b.addSubview(pillBackground(b.frame.size))
                let l1 = label("작업 \(act.count)개 진행 중", 11, alpha: 0.85)
                l1.frame = NSRect(x: 20, y: avg == nil ? 18 : 27, width: 140, height: 15)
                b.addSubview(l1)
                if let a = avg {
                    let l2 = label("평균 \(a)%", 17, .medium)
                    l2.frame = NSRect(x: 20, y: 7, width: 110, height: 21)
                    b.addSubview(l2)
                    b.addSubview(glowBar(NSRect(x: 132, y: 24, width: 110, height: 4), pct: a))
                }
                let chev = symbol("chevron.down", size: 11, color: .white)
                chev.frame = NSRect(x: w - 40, y: 13, width: 26, height: 26)
                chev.wantsLayer = true
                chev.layer?.cornerRadius = 13
                chev.layer?.borderWidth = 1
                chev.layer?.borderColor = rgb(255, 255, 255, 0.5)
                b.addSubview(chev)
                b.onClick = { [weak self] in self?.expand("pill") }
                b.onReject = { [weak self] r in self?.pillRejections.append(r) }
                let p = pillPanel(NSRect(x: hudRight(56) - w, y: hudTop(56) - h, width: w, height: h), b)
                p.orderFrontRegardless()
                summaryPill = p; summaryBtn = b
            }
        } else {
            removePill(&summaryPill, &summaryBtn); summaryKey = ""; summaryText = ""
        }
        // bottom-right approval pill: something waits and its card is not on screen
        let items = hud.model.pendingItems
        let n = max(items.count, hud.model.pending)
        if n > 0 && hud.approvals?.hp == nil {
            let one = items.count == 1 ? items[0].title : ""
            let line1 = !one.isEmpty ? String(one.prefix(16)) + " 승인 대기" : "승인 대기 \(n)건"
            let line2 = items.contains(where: { $0.eligible }) ? "눌러서 내용 확인" : "문자·전화로 승인해 주세요"
            approvalPillText = line1 + " · " + line2
            if approvalPillText != approvalKey || approvalPill == nil {
                approvalKey = approvalPillText
                removePill(&approvalPill, &approvalBtn)
                let font = NSFont.systemFont(ofSize: 13, weight: .medium)
                let tw = max(ceil((line1 as NSString).size(withAttributes: [.font: font]).width),
                             ceil((line2 as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 11)]).width))
                let w = min(360, tw + 22 + 16 + 36 + 14), h: CGFloat = 60
                let b = PillButton(frame: NSRect(x: 0, y: 0, width: w, height: h))
                b.addSubview(pillBackground(b.frame.size))
                let l1 = label(line1, 13, .medium)
                l1.frame = NSRect(x: 22, y: 31, width: w - 22 - 66, height: 17)
                b.addSubview(l1)
                let l2 = label(line2, 11, alpha: 0.85)
                l2.frame = NSRect(x: 22, y: 13, width: w - 22 - 66, height: 15)
                b.addSubview(l2)
                let bang = NSView(frame: NSRect(x: w - 50, y: 12, width: 36, height: 36))
                bang.wantsLayer = true
                bang.layer?.cornerRadius = 18
                bang.layer?.borderWidth = 2
                bang.layer?.borderColor = rgb(240, 184, 255, 0.9)
                let bl = label("!", 15, .bold, align: .center)
                bl.frame = NSRect(x: 0, y: 8, width: 36, height: 19)
                bang.addSubview(bl)
                b.addSubview(bang)
                b.onClick = { [weak self] in self?.expand("pill") }   // expands only: never approves
                b.onReject = { [weak self] r in self?.pillRejections.append(r) }
                let p = pillPanel(NSRect(x: hudRight(56) - w, y: hudBottom(72), width: w, height: h), b)
                p.orderFrontRegardless()
                approvalPill = p; approvalBtn = b
            }
        } else {
            removePill(&approvalPill, &approvalBtn); approvalKey = ""; approvalPillText = ""
        }
    }

    var state: [String: Any] {
        let pills = [summaryPill, approvalPill].compactMap { $0 }
        return ["overlay": isOpen, "overlay_reason": reason, "overlay_frame": framePanel != nil, "overlay_dim": framePanel != nil && frameDim,
                "frame_click_through": framePanel?.ignoresMouseEvents ?? true,
                "summary_pill": summaryPill != nil, "summary_text": summaryText,
                "approval_pill": approvalPill != nil, "approval_pill_text": approvalPillText,
                "pills_take_clicks": pills.allSatisfy { !$0.ignoresMouseEvents },
                "pills_key": pills.contains { $0.isKeyWindow } || (taskCard?.foldPanel?.isKeyWindow ?? false),
                "task_rows": rows, "task_card_click_through": taskCard?.panel.ignoresMouseEvents ?? true,
                "pill_rejections": pillRejections]
    }
}

// 1-click approval card. The only HUD panel that takes clicks (never focus).
// Two steps: a first real click arms the button and fetches a daemon nonce
// (POST /api/approve_click), a second real click on the same button within 5 s
// confirms with that nonce. Items without one-click approval can only be denied.
// Only real mouse clicks count: no keyboard activation, no accessibility press action, no
// synthetic events (see GuardButton.rejectReason).
import AppKit
import QuartzCore

struct HudPending: Equatable {
    let n: Int, id: String, title: String, kind: String, text: String, oneClick: Bool
    var payment: Bool { kind == "payment" }
    var eligible: Bool { !id.isEmpty }

    init?(_ o: [String: Any]) {
        guard let n = o["n"] as? Int, (1...99).contains(n) else { return nil }
        self.n = n
        let id = (o["id"] as? String) ?? ""
        self.id = id.range(of: "^[0-9a-f]{6}$", options: .regularExpression) != nil ? id : ""
        let priv = (o["private"] as? Bool) == true
        title = priv ? "메일·일정 작업" : hudClean(o["title"], 60)
        kind = hudClean(o["kind"], 12)
        let raw = priv ? "" : (o["body"] as? String) ?? ""
        text = hudCleanBlock(raw, 2400)                    // daemon HUD_BODY_MAX is 2400
        // Approve only when the daemon says one_click AND the card shows the body exactly as sent:
        // a body the cleaner changed or cut is never one-click (the card must equal the SMS read-back).
        oneClick = (o["one_click"] as? Bool) == true && !text.isEmpty && text == raw
            && hudClean(o["kind"], 12) != "payment" && !priv
    }
}

/// Like hudClean but keeps line breaks (approval text is shown as a block).
func hudCleanBlock(_ v: Any?, _ cap: Int) -> String {
    let s = (v as? String) ?? ""
    let lines = s.components(separatedBy: .newlines).map { hudClean($0, cap) }
    var out = lines.joined(separator: "\n")
    while out.contains("\n\n\n") { out = out.replacingOccurrences(of: "\n\n\n", with: "\n\n") }
    out = out.trimmingCharacters(in: .whitespacesAndNewlines)
    return out.count > cap ? String(out.prefix(cap - 1)) + "…" : out
}

/// In --probe-approve only: lets the probe drive the two-step logic without a real mouse.
/// Never set in a normal launch (only the probe switch in main.swift writes it).
var PROBE_TRUST_CLICKS = false

final class GuardButton: NSView {
    let label = NSTextField(labelWithString: "")
    var onClick: (() -> Void)?
    var onReject: ((String) -> Void)?
    private var downOnSelf = false
    private let base: CGColor
    private let gauge = CALayer()          // cooldown: fills while the daemon would still refuse (visual only)
    private(set) var gaugeDuration: Double = 0

    init(frame: NSRect, title: String, color: CGColor) {
        base = color
        super.init(frame: frame)
        wantsLayer = true
        layer?.cornerRadius = 8
        layer?.backgroundColor = color
        label.stringValue = title
        label.font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        label.textColor = .white
        label.alignment = .center
        label.frame = NSRect(x: 4, y: (frame.height - 16) / 2, width: frame.width - 8, height: 16)
        addSubview(label)
        gauge.anchorPoint = CGPoint(x: 0, y: 0)
        gauge.frame = CGRect(x: 0, y: 0, width: frame.width, height: 3)
        gauge.backgroundColor = rgb(255, 255, 255, 0.85)
        gauge.cornerRadius = 1.5
        gauge.isHidden = true
        layer?.masksToBounds = true
        layer?.addSublayer(gauge)
    }
    required init?(coder: NSCoder) { fatalError() }

    // No keyboard or accessibility activation path.
    override var acceptsFirstResponder: Bool { false }
    override func isAccessibilityElement() -> Bool { false }
    override func accessibilityPerformPress() -> Bool { false }
    override func keyDown(with event: NSEvent) {}
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { frame.contains(point) ? self : nil }   // label never takes the click

    /// Thin bar along the bottom filling over `seconds` (the daemon's arm delay / arm->confirm gap).
    /// The button looks dimmed until it is full. Purely visual: the daemon still enforces the timing.
    /// The button refuses clicks until this moment (the show delay is enforced here, not only drawn).
    var liveAt = Date.distantPast

    func cooldown(_ seconds: Double) {
        liveAt = Date().addingTimeInterval(seconds)
        gaugeDuration = seconds
        gauge.removeAllAnimations()
        gauge.isHidden = false
        let a = CABasicAnimation(keyPath: "bounds.size.width")
        a.fromValue = 0
        a.toValue = bounds.width
        a.duration = seconds
        a.isRemovedOnCompletion = true
        gauge.add(a, forKey: "fill")
        let dim = CABasicAnimation(keyPath: "opacity")
        dim.fromValue = 0.55
        dim.toValue = 1
        dim.duration = seconds
        dim.timingFunction = CAMediaTimingFunction(name: .easeIn)
        layer?.add(dim, forKey: "live")
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        gauge.bounds.size.width = bounds.width
        CATransaction.commit()
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds + 0.15) { [weak self] in
            guard let self = self, self.gaugeDuration == seconds else { return }
            self.gauge.isHidden = true                     // full: the button is live
        }
    }

    func set(title: String, armed: Bool) {
        label.stringValue = title
        layer?.backgroundColor = armed ? rgb(255, 150, 40) : base
    }

    /// nil = a real click on this button; otherwise the reason it is refused (realClickReject, Overlay.swift:
    /// event type, timestamp, own visible window, from the event stream, under the cursor, HID source).
    func rejectReason(_ e: NSEvent, phase: NSEvent.EventType) -> String? {
        if Date() < liveAt { return "too_early" }
        return realClickReject(self, e, phase: phase)
    }

    override func mouseDown(with e: NSEvent) {
        if let r = rejectReason(e, phase: .leftMouseDown) { downOnSelf = false; onReject?(r); return }
        downOnSelf = true
        layer?.opacity = 0.75
    }

    override func mouseUp(with e: NSEvent) {
        layer?.opacity = 1
        defer { downOnSelf = false }
        guard downOnSelf else { onReject?("no_down"); return }
        if let r = rejectReason(e, phase: .leftMouseUp) { onReject?(r); return }
        onClick?()
    }

    /// Probe-only entry (two-step logic tests). Does nothing unless PROBE_TRUST_CLICKS.
    func probeClick() { if PROBE_TRUST_CLICKS { onClick?() } }
}


/// Two-step ring (132 pt, 7 pt gradient stroke with a cyan glow): "1 / 2 STEP" fills over the show
/// delay, "2 / 2 STEP" counts the 5 s confirm window down. Drawn only; the daemon keeps the real timers.
final class RingView: NSView {
    private let arc = CAShapeLayer()
    private let num = NSTextField(labelWithString: "1")
    private(set) var step = 1
    private(set) var duration: Double = 0

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        let b = bounds
        let c = CGPoint(x: b.midX, y: b.midY)
        let r = b.width / 2 - 10
        let path = CGMutablePath()
        path.addArc(center: c, radius: r, startAngle: .pi / 2, endAngle: .pi / 2 - 2 * .pi, clockwise: true)   // from 12 o'clock, clockwise
        let track = CAShapeLayer()
        track.path = path
        track.fillColor = nil
        track.strokeColor = rgb(255, 255, 255, 0.08)
        track.lineWidth = 7
        layer?.addSublayer(track)
        let glowBox = CALayer()
        glowBox.frame = b
        glowBox.shadowColor = SKY
        glowBox.shadowOpacity = 0.6
        glowBox.shadowRadius = 8
        glowBox.shadowOffset = .zero
        let grad = CAGradientLayer()
        grad.frame = b
        grad.colors = [PURPLE, SKY]
        grad.startPoint = CGPoint(x: 0, y: 1)
        grad.endPoint = CGPoint(x: 1, y: 0)
        arc.path = path
        arc.fillColor = nil
        arc.strokeColor = rgb(0, 0, 0)
        arc.lineWidth = 7
        arc.lineCap = .round
        arc.strokeEnd = 0
        grad.mask = arc
        glowBox.addSublayer(grad)
        layer?.addSublayer(glowBox)
        num.font = NSFont.systemFont(ofSize: 30, weight: .medium)
        num.textColor = .white
        num.alignment = .right
        num.frame = NSRect(x: c.x - 40, y: c.y - 8, width: 44, height: 36)
        addSubview(num)
        let of = NSTextField(labelWithString: "/ 2")
        of.font = NSFont.systemFont(ofSize: 14)
        of.textColor = NSColor(white: 1, alpha: 0.6)
        of.frame = NSRect(x: c.x + 6, y: c.y - 3, width: 30, height: 18)
        addSubview(of)
        let st = NSTextField(labelWithString: "STEP")
        st.font = NSFont.systemFont(ofSize: 11)
        st.textColor = NSColor(white: 1, alpha: 0.7)
        st.alignment = .center
        st.frame = NSRect(x: c.x - 30, y: c.y - 26, width: 60, height: 14)
        addSubview(st)
    }
    required init?(coder: NSCoder) { fatalError() }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }      // decoration only

    private func run(from: CGFloat, to: CGFloat, _ seconds: Double) {
        duration = seconds
        arc.removeAllAnimations()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        arc.strokeEnd = to
        CATransaction.commit()
        guard seconds > 0 else { return }
        let a = CABasicAnimation(keyPath: "strokeEnd")
        a.fromValue = from
        a.toValue = to
        a.duration = seconds
        a.timingFunction = CAMediaTimingFunction(name: .linear)
        arc.add(a, forKey: "ring")
    }

    /// Step 1: fills over the show delay (counted from when the card is on screen).
    func fill(_ seconds: Double) { step = 1; num.stringValue = "1"; run(from: 0, to: 1, seconds) }
    /// Step 2: counts the confirm window down.
    func countdown(_ seconds: Double) { step = 2; num.stringValue = "2"; run(from: 1, to: 0, seconds) }
    /// Back to step 1, ready.
    func ready() { step = 1; num.stringValue = "1"; run(from: 1, to: 1, 0) }
}

final class ApprovalController {
    let post: (String, [String: Any], @escaping ([String: Any]?) -> Void) -> Void
    private(set) var hp: GlassPanel?
    private(set) var item: HudPending?
    private(set) var allow: GuardButton?
    private(set) var deny: GuardButton?
    private(set) var ring: RingView?
    private(set) var foldBtn: PillButton?
    private var stepMark: NSTextField?
    private weak var headerDot: NSView?
    private var status: NSTextField?
    private var waiting = false
    private var armed: (decision: String, nonce: String, at: Date)?
    private var disarm: DispatchWorkItem?
    private var autoHide: DispatchWorkItem?
    private var ready: DispatchWorkItem?
    private var dismissedId = ""
    var armWindow: Double = 5
    static let SHOW_DELAY = 1.5      // daemon: card shown >= 1.5 s before arming
    static let CONFIRM_GAP = 0.6     // daemon: >= 0.6 s between arm and confirm
    var lastSay = ""
    var frame: NSRect? { hp?.card }
    var rejections: [String] = []
    var isArmed: Bool { armed != nil }
    var onShow: (() -> Void)?        // a card came up: the overlay opens
    var onActivity: (() -> Void)?    // arm / disarm: keeps the overlay open
    var onDecided: (() -> Void)?     // decided and its result shown: the overlay closes
    var onFold: (() -> Void)?        // "접기"

    init(post: @escaping (String, [String: Any], @escaping ([String: Any]?) -> Void) -> Void) { self.post = post }

    /// Any pending item with a valid handle can be denied. Only oneClick can be approved.
    func update(_ pending: [HudPending], popUp: Bool) {
        let elig = pending.filter { $0.eligible }
        guard let first = elig.first(where: { $0.id != dismissedId }) ?? (popUp ? elig.first : nil) else { hide(); return }
        if first == item, hp != nil { return }
        if hp == nil && !popUp && first.id == dismissedId { return }
        show(first, more: elig.count - 1)
    }

    /// Folded away by the user (or the overlay closing): stays away until a pill click or a new item.
    func fold() {
        if let id = item?.id { dismissedId = id }
        hide()
    }

    func hide() {
        disarm?.cancel(); autoHide?.cancel(); ready?.cancel()
        waiting = false
        armed = nil
        hp?.dismiss()
        hp = nil; item = nil; allow = nil; deny = nil; status = nil; ring = nil; foldBtn = nil; stepMark = nil
    }

    private func show(_ it: HudPending, more: Int) {
        hide()
        item = it
        let w: CGFloat = 460, pad: CGFloat = 22, ringS: CGFloat = 132
        let bottom = hudBottom(72)
        let moreH: CGFloat = more > 0 ? 16 : 0
        let fixed: CGFloat = pad + 18 + 10 + 14 + ringS + pad + moreH
        // ~10 lines of the read-back; on small screens less, so a 1-row task card still fits above
        // whole lines only, so the last visible line is never cut in half (UI check 2026-12-14)
        let lineH = NSLayoutManager().defaultLineHeight(for: NSFont.systemFont(ofSize: 12))
        let rawH = max(46, min(10 * 15.5 + 6, hudTop(64) - bottom - fixed - 160))
        let textH = floor((rawH - 4) / lineH) * lineH + 4
        let h = fixed + textH
        let v = GlassView(frame: NSRect(x: 0, y: 0, width: w, height: h), radius: 22, tint: 0.5)
        // Clip only the disk. Its host draws the same purple glow outside the circle.
        let dotHost = NSView(frame: NSRect(x: pad, y: h - pad - 13, width: 7, height: 7))
        dotHost.wantsLayer = true
        dotHost.layer?.masksToBounds = false
        dotHost.layer?.shadowPath = CGPath(ellipseIn: dotHost.bounds, transform: nil)
        dotHost.layer?.shadowColor = PURPLE
        dotHost.layer?.shadowOpacity = 1
        dotHost.layer?.shadowRadius = 4
        dotHost.layer?.shadowOffset = .zero
        let dot = NSView(frame: dotHost.bounds)
        dot.wantsLayer = true
        dot.layer?.cornerRadius = dot.bounds.width / 2
        dot.layer?.masksToBounds = true
        dot.layer?.backgroundColor = PURPLE
        dotHost.addSubview(dot)
        v.addSubview(dotHost)
        headerDot = dot
        let head = hudLabel("승인 필요 · \(it.n)번 · " + (it.title.isEmpty ? "작업" : it.title), size: 12, weight: .medium, color: .white, lines: 1)
        head.frame = NSRect(x: pad + 16, y: h - pad - 17, width: w - 2 * pad - 16 - 60, height: 16)
        v.addSubview(head)
        let fb = foldButton { [weak self] in
            guard let self = self else { return }
            if let f = self.onFold { f() } else { self.fold() }
        }
        fb.frame.origin = NSPoint(x: w - pad - 50, y: h - pad - 20)
        v.addSubview(fb)
        foldBtn = fb
        // the body: exactly the daemon's text (the SMS read-back), scrollable, not selectable
        let sv = NSScrollView(frame: NSRect(x: pad - 4, y: pad + ringS + 14 + moreH, width: w - 2 * pad + 8, height: textH))
        sv.hasVerticalScroller = true
        sv.drawsBackground = false
        sv.borderType = .noBorder
        let tv = NSTextView(frame: NSRect(x: 0, y: 0, width: sv.contentSize.width, height: textH))
        tv.isEditable = false
        tv.isSelectable = false
        tv.drawsBackground = false
        tv.textContainerInset = NSSize(width: 2, height: 2)
        tv.isVerticallyResizable = true
        tv.autoresizingMask = [.width]
        tv.textContainer?.widthTracksTextView = true
        tv.textStorage?.setAttributedString(NSAttributedString(string: it.text.isEmpty ? it.title : it.text,
            attributes: [.font: NSFont.systemFont(ofSize: 12), .foregroundColor: NSColor(white: 1, alpha: 0.78)]))
        sv.documentView = tv
        v.addSubview(sv)
        if more > 0 {
            let m = hudLabel("외 \(more)건 대기 중", size: 10.5, color: NSColor(white: 1, alpha: 0.5), lines: 1)
            m.frame = NSRect(x: pad, y: pad + ringS + 8, width: 200, height: 14)
            v.addSubview(m)
        }
        let colW = w - 2 * pad - ringS - 18
        let st = hudLabel("", size: 11, color: NSColor(white: 1, alpha: 0.6), lines: 2)
        v.addSubview(st)
        status = st
        if !it.oneClick {
            let pl = hudLabel(it.payment ? "이 요청은 문자로 승인해 주세요" : "이 카드에서는 거절만 할 수 있어요", size: 13, weight: .semibold, color: NSColor(srgbRed: 1, green: 0.78, blue: 0.4, alpha: 1), lines: 1)
            pl.frame = NSRect(x: pad, y: pad + 70, width: colW, height: 18)
            v.addSubview(pl)
        } else {
            // row 1 "계획 검토": ✓ once the show delay has passed
            let r1 = NSView(frame: NSRect(x: pad, y: pad + ringS - 36, width: colW, height: 36))
            r1.wantsLayer = true
            r1.layer?.cornerRadius = 12
            r1.layer?.backgroundColor = rgb(255, 255, 255, 0.05)
            r1.layer?.borderWidth = 1
            r1.layer?.borderColor = rgb(255, 255, 255, 0.1)
            let n1 = label("1", 13, alpha: 0.6); n1.frame = NSRect(x: 12, y: 9, width: 16, height: 17); r1.addSubview(n1)
            let t1 = label("계획 검토", 13); t1.frame = NSRect(x: 32, y: 9, width: colW - 100, height: 17); r1.addSubview(t1)
            let mk = label("검토 중", 12, alpha: 0.6, align: .right); mk.frame = NSRect(x: colW - 70, y: 9, width: 58, height: 17); r1.addSubview(mk)
            stepMark = mk
            v.addSubview(r1)
            // row 2 "실행 승인" = the allow button; deny is always there
            let a = GuardButton(frame: NSRect(x: pad, y: pad + ringS - 80, width: colW, height: 36), title: "실행 승인", color: rgb(56, 189, 248, 0.14))
            a.layer?.cornerRadius = 12
            a.layer?.borderWidth = 1
            a.layer?.borderColor = rgb(124, 196, 255, 0.8)
            let n2 = label("2", 13, alpha: 0.6); n2.frame = NSRect(x: 12, y: 9, width: 16, height: 17); a.addSubview(n2)
            // same column as row 1: number at 12, text at 32, left-aligned (UI check 2026-12-14)
            a.label.alignment = .left
            a.label.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
            a.label.frame = NSRect(x: 32, y: 9, width: colW - 76, height: 17)
            a.onClick = { [weak self] in self?.tap("approve") }
            a.onReject = { [weak self] r in self?.rejected(r) }
            v.addSubview(a)
            allow = a
        }
        let d = GuardButton(frame: NSRect(x: pad, y: pad + 12, width: 64, height: 26), title: "거절", color: rgb(255, 255, 255, 0.06))
        d.layer?.cornerRadius = 13
        d.layer?.borderWidth = 1
        d.layer?.borderColor = rgb(255, 255, 255, 0.25)
        d.onClick = { [weak self] in self?.tap("deny") }
        d.onReject = { [weak self] r in self?.rejected(r, deny: true) }
        v.addSubview(d)
        deny = d
        st.frame = NSRect(x: pad + 74, y: pad + 6, width: colW - 74, height: 32)
        let rg = RingView(frame: NSRect(x: w - pad - ringS, y: pad, width: ringS, height: ringS))
        v.addSubview(rg)
        ring = rg
        let p = GlassPanel(frame: NSRect(x: hudRight(56) - w, y: bottom, width: w, height: h), content: v, clickable: true)   // the one card that takes clicks
        hp = p
        p.show(fade: true)
        // the show delay is counted from here: the whole card is on screen now
        allow?.cooldown(ApprovalController.SHOW_DELAY); deny?.cooldown(ApprovalController.SHOW_DELAY)
        ring?.fill(ApprovalController.SHOW_DELAY)
        let r = DispatchWorkItem { [weak self] in
            self?.stepMark?.stringValue = "✓"
            self?.stepMark?.textColor = NSColor(srgbRed: 0.56, green: 0.94, blue: 0.75, alpha: 1)
        }
        ready = r
        DispatchQueue.main.asyncAfter(deadline: .now() + ApprovalController.SHOW_DELAY, execute: r)
        armAutoHide()
        onShow?()
    }

    private func rejected(_ r: String, deny: Bool = false) {
        rejections.append(r)
        elog("approval click refused: \(r)")                  // reason code only
        status?.stringValue = (deny ? "거절 실패 · " : "") + "마우스로 직접 눌러 주세요"
    }

    private func tap(_ decision: String) {
        guard !waiting, let it = item, decision == "deny" || (decision == "approve" && it.oneClick) else { return }
        waiting = true
        armAutoHide()
        onActivity?()
        if let a = armed, a.decision == decision, Date().timeIntervalSince(a.at) <= armWindow {
            confirm(it, a)
            return
        }
        arm(it, decision)
    }

    private func arm(_ it: HudPending, _ decision: String) {
        disarm?.cancel()
        armed = nil
        resetButtons()
        status?.stringValue = "확인 중…"
        // The daemon returns ok=false while awaiting confirmation. Only confirm + nonce arms.
        post("/api/approve_click", ["id_hash": it.id, "decision": decision]) { [weak self, weak card = hp] r in
            guard let self = self, let card = card, self.hp === card else { return }
            self.waiting = false
            guard let r = r, r["confirm"] as? Bool == true,
                  let nonce = r["nonce"] as? String, nonce.range(of: "^[A-Za-z0-9_-]{8,64}\\z", options: .regularExpression) != nil else {
                self.failed(decision, r)
                return
            }
            self.armed = (decision, nonce, Date())
            let b = decision == "approve" ? self.allow : self.deny
            b?.set(title: decision == "approve" ? "한 번 더 눌러 확정 (5초)" : "확정", armed: true)
            b?.cooldown(ApprovalController.CONFIRM_GAP)
            self.ring?.countdown(self.armWindow)
            self.onActivity?()
            self.status?.stringValue = decision == "approve" ? "허용하려면 한 번 더 누르세요" : "거절하려면 한 번 더 누르세요"
            let item = DispatchWorkItem { [weak self] in
                self?.armed = nil
                self?.resetButtons()
                self?.ring?.ready()
                self?.onActivity?()
                self?.status?.stringValue = "시간이 지나 취소됐어요"
            }
            self.disarm = item
            DispatchQueue.main.asyncAfter(deadline: .now() + self.armWindow, execute: item)
        }
    }

    private func confirm(_ it: HudPending, _ a: (decision: String, nonce: String, at: Date)) {
        disarm?.cancel()
        armed = nil
        resetButtons()
        allow?.isHidden = true
        deny?.isHidden = true
        status?.stringValue = "처리 중…"
        post("/api/approve_click", ["id_hash": it.id, "decision": a.decision, "nonce": a.nonce]) { [weak self, weak card = hp] r in
            guard let self = self, let card = card, self.hp === card else { return }
            guard r?["ok"] as? Bool == true else {
                self.waiting = false
                self.failed(a.decision, r)
                return
            }
            let say = hudClean(r?["say"], 80)
            self.lastSay = say.isEmpty ? "처리했어요" : say
            self.status?.stringValue = self.lastSay
            self.dismissedId = it.id
            let item = DispatchWorkItem { [weak self] in
                self?.hide()
                self?.onDecided?()                      // the overlay closes after a decision
            }
            self.autoHide?.cancel()
            self.autoHide = item
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5, execute: item)
        }
    }

    private func failed(_ decision: String, _ reply: [String: Any]?) {
        let say = hudClean(reply?["say"], 60)
        lastSay = (decision == "deny" ? "거절 실패" : "승인 실패") + (say.isEmpty ? "" : " · " + say)
        status?.stringValue = lastSay
        allow?.isHidden = false
        deny?.isHidden = false
        ring?.ready()
        onActivity?()
    }

    private func resetButtons() {
        allow?.set(title: "실행 승인", armed: false)
        deny?.set(title: "거절", armed: false)
    }

    private func armAutoHide() {
        autoHide?.cancel()
        let item = DispatchWorkItem { [weak self] in self?.hide() }   // comes back on the next wake or list change
        autoHide = item
        DispatchQueue.main.asyncAfter(deadline: .now() + 45, execute: item)
    }

    var state: [String: Any] {
        ["approval": hp != nil, "approval_id": item?.id ?? "", "approval_buttons": [allow, deny].compactMap { $0 }.filter { !$0.isHidden }.count,
         "approval_dot": headerDot?.layer.map { [$0.bounds.width, $0.bounds.height, $0.cornerRadius] } ?? [],
         "approval_dot_clipped": headerDot?.layer?.masksToBounds ?? false,
         "approval_click_through": hp?.panel.ignoresMouseEvents ?? true, "approval_key": hp?.panel.isKeyWindow ?? false,
         "allow_title": allow?.label.stringValue ?? "", "allow_gauge": allow?.gaugeDuration ?? 0, "deny_gauge": deny?.gaugeDuration ?? 0, "approval_status": status?.stringValue ?? "",
         "ring_step": ring?.step ?? 0, "ring_duration": ring?.duration ?? 0, "step1_mark": stepMark?.stringValue ?? "",
         "approval_say": lastSay, "rejections": rejections]
    }
}

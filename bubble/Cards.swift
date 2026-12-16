// Typed info cards for the desktop HUD, rendered natively (no WebView, no links, plain text only).
// {"type":"card","kind":"list|table|schedule|weather|draft|text", ...}; no kind = text ("lines").
import AppKit
import QuartzCore

struct SchedRow: Equatable { let time: String, title: String, place: String }

struct HudCard: Equatable {
    enum Kind: String { case list, table, schedule, weather, draft, text, compare, summary }
    var kind: Kind = .text
    var title = ""
    var lines: [String] = []          // text, list items, draft body lines
    var rows: [[String]] = []         // table (row 0 = header)
    var sched: [SchedRow] = []
    var place = "", icon = "", temp = "", desc = "", hi = "", lo = ""
    var to = "", subject = ""

    /// Canonical card: {kind: list|table|schedule|weather|draft|text, title<=40, rows [[cell<=40] x<=4] x<=6, lines?}.
    /// Per-kind row conventions: weather [["현재","3°"],["최고",..],["최저",..],["상태","맑음"]],
    /// schedule [["HH:MM","title","place"]], draft [["받는 사람",..],["제목",..],["본문",..]].
    init?(_ ev: [String: Any]) {
        kind = Kind(rawValue: (ev["kind"] as? String) ?? "text") ?? .text
        title = hudClean(ev["title"], 40)
        let raw: [[String]] = ((ev["rows"] as? [Any]) ?? []).prefix(6).compactMap { r in
            let cells: [Any] = (r as? [Any]) ?? ((r is String) ? [r] : [])
            let row = cells.prefix(4).map { hudClean($0, 40) }
            return row.allSatisfy { $0.isEmpty } ? nil : row
        }
        let extra = Array(((ev["lines"] as? [Any]) ?? []).prefix(12).map { hudClean($0, 160) }.filter { !$0.isEmpty }.prefix(4))
        func joined(_ r: [String]) -> String { r.filter { !$0.isEmpty }.joined(separator: " · ") }
        switch kind {
        case .text:
            var out: [String] = []
            var total = 0
            for c in raw.map(joined) + extra where total < 300 && out.count < 4 {
                let room = 300 - total
                let piece = c.count > room ? String(c.prefix(room - 1)) + "…" : c
                out.append(piece)
                total += piece.count
            }
            lines = out
            if lines.isEmpty { return nil }
        case .list:
            lines = Array((raw.map(joined) + extra).prefix(8))
            if lines.isEmpty { return nil }
        case .table:
            let cols = raw.map { $0.count }.max() ?? 0
            rows = raw.map { $0 + Array(repeating: "", count: cols - $0.count) }
            if rows.isEmpty { return nil }
        case .compare:
            // header (cells <=20) + <=5 rows (cells <=40), 2-3 columns, every row the same width; else no card
            guard raw.count >= 2, raw.count <= 6, (2...3).contains(raw[0].count), raw.allSatisfy({ $0.count == raw[0].count }) else { return nil }
            rows = raw.enumerated().map { i, r in r.map { String($0.prefix(i == 0 ? 20 : 40)) } }
        case .summary:
            // task summary from Holodesk (fixed fields): [[label, value]] x <=4
            rows = raw.prefix(4).filter { $0.count >= 2 }.map { [String($0[0].prefix(12)), String($0[1].prefix(24))] }
            if rows.isEmpty { return nil }
        case .schedule:
            sched = raw.map { r in
                r.count >= 2 ? SchedRow(time: String(r[0].prefix(11)), title: r[1], place: r.count > 2 ? r[2] : "")
                             : SchedRow(time: "", title: r[0], place: "")
            }.filter { !$0.title.isEmpty }
            if sched.isEmpty { return nil }
        case .weather:
            for r in raw where r.count >= 2 {
                let v = String(r[1].prefix(24))
                switch r[0] {
                case "현재", "기온", "온도": temp = String(v.prefix(8))
                case "최고": hi = String(v.prefix(8))
                case "최저": lo = String(v.prefix(8))
                case "상태", "날씨": desc = v
                case "장소", "지역", "위치": place = String(v.prefix(20))
                default: break
                }
            }
            icon = HudCard.weatherIcon(desc)
            if temp.isEmpty && desc.isEmpty { return nil }
        case .draft:
            var body: [String] = []
            for r in raw where r.count >= 2 {
                switch r[0] {
                case "받는 사람", "받는사람", "수신": to = r[1]
                case "제목": subject = r[1]
                case "본문", "내용": body.append(joined(Array(r.dropFirst())))
                default: body.append(joined(r))
                }
            }
            lines = Array((body + extra).prefix(3))
            if to.isEmpty && subject.isEmpty && lines.isEmpty { return nil }
        }
    }

    /// Weather icon from the Korean condition text.
    static func weatherIcon(_ d: String) -> String {
        if d.contains("뇌우") || d.contains("천둥") || d.contains("번개") { return "storm" }
        if d.contains("눈") { return "snow" }
        if d.contains("비") || d.contains("소나기") { return "rain" }
        if d.contains("안개") || d.contains("황사") || d.contains("미세") { return "fog" }
        if d.contains("구름 조금") || d.contains("구름조금") || d.contains("구름 많") || d.contains("구름많") { return "partly" }
        if d.contains("흐림") || d.contains("흐리") || d.contains("구름") { return "cloud" }
        if d.contains("맑") { return "sun" }
        return ""
    }

    /// Compare: fixed option numbers on the header (display only). A first header cell that is a
    /// label (항목/구분/기준/비교/empty) stays unnumbered; the option columns get [1][2](...).
    var shownHeader: [String] {
        guard kind == .compare, let h = rows.first else { return [] }
        let label = ["항목", "구분", "기준", "비교", ""].contains(h[0])
        var n = 0
        return h.enumerated().map { i, c in
            if i == 0 && label { return c }
            n += 1
            return "[\(n)] " + c
        }
    }

    /// Flat text of everything shown (tests / probes).
    var allText: [String] {
        var t = [title] + lines + rows.flatMap { $0 } + sched.flatMap { [$0.time, $0.title, $0.place] }
        t += [place, temp, desc, hi, lo, to, subject]
        return t.filter { !$0.isEmpty }
    }
}

// MARK: - Rendering

let ACCENT = NSColor(srgbRed: 0.62, green: 0.72, blue: 1, alpha: 1)
let DIM = NSColor(white: 0.68, alpha: 1)
let BRIGHT = NSColor(white: 0.95, alpha: 1)

/// Builds a glass card for one HudCard. Rows are stacked top-down; returns the sized view.
func cardView(_ c: HudCard, width w: CGFloat) -> NSView {
    var items: [(NSView, CGFloat, CGFloat)] = []      // view, height, gap above
    func add(_ v: NSView, _ h: CGFloat, gap: CGFloat = 4) { items.append((v, h, gap)) }
    let inner = w - 28

    if !c.title.isEmpty {
        let t = hudLabel(c.title, size: 12.5, weight: .semibold, color: NSColor(srgbRed: 0.6, green: 0.86, blue: 1, alpha: 1), lines: 1)
        add(t, 17, gap: 0)
    }
    switch c.kind {
    case .text:
        let b = hudLabel(c.lines.joined(separator: "\n"), size: 12.5, color: BRIGHT, lines: 4)
        add(b, min(68, b.sizeThatFits(NSSize(width: inner, height: 200)).height))
    case .list:
        for it in c.lines {
            let row = NSView()
            let dot = CALayer()
            row.wantsLayer = true
            dot.frame = CGRect(x: 2, y: 6, width: 5, height: 5)
            dot.cornerRadius = 2.5
            dot.backgroundColor = rgb(140, 120, 255)
            row.layer?.addSublayer(dot)
            let l = hudLabel(it, size: 12, color: BRIGHT, lines: 1)
            l.frame = NSRect(x: 14, y: 0, width: inner - 14, height: 16)
            row.addSubview(l)
            add(row, 16, gap: 3)
        }
    case .compare:
        let cols = max(2, c.rows.first?.count ?? 2)
        let cw = inner / CGFloat(cols)
        for (ri, r) in c.rows.enumerated() {
            let row = NSView()
            row.wantsLayer = true
            if ri == 0 { row.layer?.backgroundColor = rgb(120, 90, 255, 0.32); row.layer?.cornerRadius = 5 }
            else if ri % 2 == 0 { row.layer?.backgroundColor = rgb(255, 255, 255, 0.05); row.layer?.cornerRadius = 4 }
            for (ci, raw) in r.enumerated() {
                let cell = ri == 0 ? c.shownHeader[ci] : raw
                let l = hudLabel(cell, size: ri == 0 ? 11.5 : 11, weight: ri == 0 || ci == 0 ? .semibold : .regular,
                                 color: ri == 0 ? ACCENT : (ci == 0 ? DIM : BRIGHT), lines: 2)
                l.frame = NSRect(x: CGFloat(ci) * cw + 5, y: 1, width: cw - 8, height: ri == 0 ? 16 : 30)
                row.addSubview(l)
            }
            add(row, ri == 0 ? 19 : 32, gap: ri == 0 ? 4 : 1)
        }
    case .summary:
        for r in c.rows {
            let row = NSView()
            let k = hudLabel(r[0], size: 11.5, color: DIM, lines: 1)
            k.frame = NSRect(x: 0, y: 0, width: 78, height: 16)
            let v = hudLabel(r[1], size: 12, weight: r[0] == "상태" ? .semibold : .regular,
                             color: r[0] == "상태" ? NSColor(srgbRed: 0.55, green: 0.9, blue: 0.7, alpha: 1) : BRIGHT, lines: 1)
            v.frame = NSRect(x: 82, y: 0, width: inner - 82, height: 16)
            row.addSubview(k); row.addSubview(v)
            add(row, 17, gap: 3)
        }
    case .table:
        let cols = max(1, c.rows.first?.count ?? 1)
        let cw = inner / CGFloat(cols)
        for (ri, r) in c.rows.enumerated() {
            let row = NSView()
            row.wantsLayer = true
            if ri == 0 { row.layer?.backgroundColor = rgb(90, 80, 200, 0.28); row.layer?.cornerRadius = 4 }
            for (ci, cell) in r.enumerated() {
                let l = hudLabel(cell, size: 11.5, weight: ri == 0 ? .semibold : .regular, color: ri == 0 ? ACCENT : BRIGHT, lines: 1)
                l.frame = NSRect(x: CGFloat(ci) * cw + 4, y: 1, width: cw - 6, height: 15)
                row.addSubview(l)
            }
            add(row, 18, gap: ri == 0 ? 4 : 1)
        }
    case .schedule:
        for s in c.sched {
            let row = NSView()
            let chip = hudLabel(s.time.isEmpty ? "–" : s.time, size: 10.5, weight: .semibold, color: .white, lines: 1)
            chip.alignment = .center
            chip.wantsLayer = true
            chip.layer?.backgroundColor = rgb(110, 90, 255, 0.75)
            chip.layer?.cornerRadius = 7
            chip.frame = NSRect(x: 0, y: s.place.isEmpty ? 2 : 8, width: 52, height: 15)
            row.addSubview(chip)
            let t = hudLabel(s.title, size: 12, weight: .medium, color: BRIGHT, lines: 1)
            t.frame = NSRect(x: 60, y: s.place.isEmpty ? 1 : 14, width: inner - 60, height: 16)
            row.addSubview(t)
            if !s.place.isEmpty {
                let p = hudLabel(s.place, size: 10.5, color: DIM, lines: 1)
                p.frame = NSRect(x: 60, y: 0, width: inner - 60, height: 14)
                row.addSubview(p)
            }
            add(row, s.place.isEmpty ? 19 : 30, gap: 4)
        }
    case .weather:
        let row = NSView()
        let sym = ["sun": "sun.max.fill", "partly": "cloud.sun.fill", "cloud": "cloud.fill", "rain": "cloud.rain.fill",
                   "snow": "cloud.snow.fill", "storm": "cloud.bolt.rain.fill", "fog": "cloud.fog.fill"][c.icon] ?? "thermometer.medium"
        let iv = NSImageView(frame: NSRect(x: 0, y: 4, width: 40, height: 40))
        let cfg = NSImage.SymbolConfiguration(pointSize: 30, weight: .regular)
            .applying(NSImage.SymbolConfiguration(paletteColors: [NSColor(srgbRed: 0.85, green: 0.9, blue: 1, alpha: 1),
                                                                  NSColor(srgbRed: 1, green: 0.78, blue: 0.3, alpha: 1),
                                                                  NSColor(srgbRed: 0.45, green: 0.7, blue: 1, alpha: 1)]))
        iv.image = NSImage(systemSymbolName: sym, accessibilityDescription: c.desc)?.withSymbolConfiguration(cfg)
        row.addSubview(iv)
        let temp = hudLabel(c.temp, size: 26, weight: .semibold, color: BRIGHT, lines: 1)
        temp.frame = NSRect(x: 48, y: 12, width: 90, height: 32)
        row.addSubview(temp)
        let d = hudLabel([c.place, c.desc].filter { !$0.isEmpty }.joined(separator: " · "), size: 12, color: BRIGHT, lines: 1)
        d.frame = NSRect(x: 140, y: 26, width: inner - 140, height: 16)
        row.addSubview(d)
        let hl = hudLabel([c.hi.isEmpty ? "" : "최고 " + c.hi, c.lo.isEmpty ? "" : "최저 " + c.lo].filter { !$0.isEmpty }.joined(separator: "  "),
                          size: 11, color: DIM, lines: 1)
        hl.frame = NSRect(x: 140, y: 8, width: inner - 140, height: 15)
        row.addSubview(hl)
        add(row, 48, gap: 2)
    case .draft:
        if !c.to.isEmpty { add(hudLabel("받는 사람  " + c.to, size: 11.5, color: DIM, lines: 1), 15, gap: 2) }
        if !c.subject.isEmpty { add(hudLabel(c.subject, size: 12.5, weight: .semibold, color: BRIGHT, lines: 1), 17) }
        let sep = NSView()
        sep.wantsLayer = true
        sep.layer?.backgroundColor = rgb(120, 110, 255, 0.4)
        add(sep, 1, gap: 4)
        if !c.lines.isEmpty {
            let b = hudLabel(c.lines.joined(separator: "\n"), size: 12, color: NSColor(white: 0.85, alpha: 1), lines: 3)
            add(b, min(50, b.sizeThatFits(NSSize(width: inner, height: 200)).height), gap: 4)
        }
    }

    let h = items.reduce(CGFloat(24)) { $0 + $1.1 + $1.2 }
    let v = GlassView(frame: NSRect(x: 0, y: 0, width: w, height: h))
    var y = h - 12
    for (view, vh, gap) in items {
        y -= gap + vh
        view.frame = NSRect(x: 14, y: y, width: inner, height: vh)
        v.addSubview(view)
    }
    return v
}

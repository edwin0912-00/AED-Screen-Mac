import AppKit
import SwiftUI
import CoreImage

// MARK: - Data models

struct ServerInfo: Codable {
    var lan_ip: String
    var port: Int
    var view_url: String
}

struct VDInfo: Codable {
    var active: Bool
    var id: Int?
    var width: Int
    var height: Int
    var refresh: Int
}

struct ConfigInfo: Codable {
    var fps: Int
    var scale: Double
}

struct LastDevice: Codable {
    var label: String
    var ip: String
    var ts: String
}

struct AppState: Codable {
    var server: ServerInfo
    var vd: VDInfo
    var config: ConfigInfo
    var autoconnect: Bool
    var mode: String
    var source_label: String
    var clients: Int
    var capture_ok: Bool
    var last_device: LastDevice?
}

// MARK: - Observable model

@MainActor
class StateModel: ObservableObject {
    @Published var appState: AppState?
    @Published var statusText: String = "підключаюсь…"
    @Published var isLoading: Bool = true
    @Published var selectedFPS: Double = 30
    @Published var qrImage: NSImage?

    private var pollingTimer: Timer?
    private var currentURL: String = ""

    func startPolling() {
        pollingTimer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            Task { @MainActor in
                await self.fetchState()
            }
        }
        Task { @MainActor in
            await fetchState()
        }
    }

    func stopPolling() {
        pollingTimer?.invalidate()
        pollingTimer = nil
    }

    func fetchState() async {
        guard let url = URL(string: "http://127.0.0.1:8080/api/state") else { return }
        do {
            let (data, _) = try await URLSession.shared.data(from: url)
            let decoder = JSONDecoder()
            let state = try decoder.decode(AppState.self, from: data)
            self.appState = state
            self.selectedFPS = Double(state.config.fps)
            self.isLoading = false
            self.statusText = ""
            // Generate QR if URL changed
            if state.server.view_url != currentURL {
                currentURL = state.server.view_url
                generateQR(for: state.server.view_url)
            }
        } catch {
            self.isLoading = true
            self.statusText = "запускаю…"
        }
    }

    func generateQR(for urlString: String) {
        guard let data = urlString.data(using: .utf8) else { return }
        let filter = CIFilter(name: "CIQRCodeGenerator")
        filter?.setValue(data, forKey: "inputMessage")
        filter?.setValue("M", forKey: "inputCorrectionLevel")
        guard let output = filter?.outputImage else { return }
        // Scale up crisp with nearest-neighbor
        let scale: CGFloat = 10
        let transform = CGAffineTransform(scaleX: scale, y: scale)
        let scaled = output.transformed(by: transform)
        let rep = NSCIImageRep(ciImage: scaled)
        let img = NSImage(size: rep.size)
        img.addRepresentation(rep)
        self.qrImage = img
    }

    func postConfig(_ body: [String: Any]) {
        guard let url = URL(string: "http://127.0.0.1:8080/api/config") else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        URLSession.shared.dataTask(with: request).resume()
    }

    func postVDCreate(width: Int, height: Int) {
        guard let url = URL(string: "http://127.0.0.1:8080/api/vd/create") else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body: [String: Any] = ["width": width, "height": height, "refresh": 60]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        URLSession.shared.dataTask(with: request).resume()
    }
}

// MARK: - QR NSImage → SwiftUI Image

struct QRView: View {
    let image: NSImage?

    var body: some View {
        if let img = image {
            Image(nsImage: img)
                .interpolation(.none)
                .resizable()
                .scaledToFit()
                .frame(width: 190, height: 190)
                .clipShape(RoundedRectangle(cornerRadius: 8))
        } else {
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(hex: "#10141a"))
                .frame(width: 190, height: 190)
                .overlay(ProgressView())
        }
    }
}

// MARK: - Robot Mascot (matches mascot_reference.html exactly)
//
// Layout (scaled from 96×128 reference at totalHeight=56pt):
//   scale = 56/128 ≈ 0.4375
//   head : 58×48 at (19,8)  → 25.4×21pt at (8.3,3.5)
//   body : 44×46 at (26,54) → 19.25×20.1pt at (11.4,23.6)
//   wave : 78×22 at (9,100) → 34.1×9.6pt at (3.9,43.75)
//   totalHeight = 128*scale ≈ 56pt
//
// Animations (driven by TimelineView):
//   breathe  (1.9s)  : head translateY 0→-3→0 & scale 1→1.025→1
//   bodyBreathe (1.9s): body translateY 0→2→0 & scaleX 1→0.96→1
//   blink    (4.2s)  : eye scaleY 1→1→0.15→1 (blink at 92–100% of cycle)
//   wave     (0.9s)  : each bar height 7→21→7 & opacity 0.45→1→0.45
//                      staggered delays: 0/90/180/270/360ms

private struct RobotMascot: View {
    // Reference canvas: 96×128.  We'll render at this scale factor:
    private let totalH: CGFloat = 56   // pt tall (head+body+wave)
    private var sc: CGFloat { totalH / 128.0 }

    // Colors
    private let headTop    = Color(red: 0.957, green: 0.957, blue: 0.961) // #f4f4f5
    private let headBot    = Color(red: 0.843, green: 0.843, blue: 0.863) // #d7d7dc
    private let bodyTop    = Color(red: 0.812, green: 0.824, blue: 0.847) // #cfd2d8
    private let bodyBot    = Color(red: 0.553, green: 0.573, blue: 0.612) // #8d929c
    private let eyeColor   = Color(red: 0.125, green: 0.129, blue: 0.149) // #202126
    private let waveTop    = Color(red: 1.000, green: 0.302, blue: 0.361) // #ff4d5c
    private let waveBot    = Color(red: 0.608, green: 0.122, blue: 0.173) // #9b1f2c

    // Breath easing: sine ease-in-out  (0→-3px translation, 0→+0.025 scale)
    private func breathePhase(_ elapsed: Double) -> CGFloat {
        let t = elapsed.truncatingRemainder(dividingBy: 1.9) / 1.9
        // sine ease-in-out: (1 - cos(π*t)) / 2
        return CGFloat((1.0 - cos(.pi * t * 2.0)) / 2.0)  // 0…1…0 over one period
    }

    // Blink phase (4.2s period): returns scaleY for eye
    // blink happens at ~92–100% of period (fast squint)
    private func blinkScale(_ elapsed: Double) -> CGFloat {
        let t = elapsed.truncatingRemainder(dividingBy: 4.2) / 4.2
        // blink window: 0.92 … 0.96 (close), 0.96 … 1.0 (open)
        if t < 0.92 { return 1.0 }
        if t < 0.96 {
            // close: 0→1 within window → scaleY 1→0.15
            let p = (t - 0.92) / 0.04
            return 1.0 - 0.85 * CGFloat(p)
        }
        // open: 0→1 → scaleY 0.15→1
        let p = (t - 0.96) / 0.04
        return 0.15 + 0.85 * CGFloat(p)
    }

    // Wave bar phase for bar i (delay = i*0.09s, period 0.9s)
    // Returns (relHeight in 7…21, opacity in 0.45…1)
    private func waveBar(_ elapsed: Double, _ i: Int) -> (CGFloat, CGFloat) {
        let delay = Double(i) * 0.09
        let t = (elapsed - delay).truncatingRemainder(dividingBy: 0.9)
        let tPos = t < 0 ? t + 0.9 : t
        // sine: 0→π → 0→1→0
        let phase = CGFloat((1.0 - cos(.pi * tPos / 0.9 * 2.0)) / 2.0)
        let h = 7.0 + 14.0 * phase          // 7…21 px in reference
        let op = 0.45 + 0.55 * phase         // 0.45…1
        return (h, op)
    }

    var body: some View {
        TimelineView(.animation) { tl in
            let elapsed = tl.date.timeIntervalSinceReferenceDate

            // Breath values
            let bp        = breathePhase(elapsed)
            let headDY    = -3.0 * bp * sc      // translateY: 0 → -3*sc
            let headScale = 1.0 + 0.025 * bp
            let bodyDY    =  2.0 * bp * sc
            let bodyScaleX = 1.0 - 0.04 * bp

            // Blink
            let eyeScaleY = blinkScale(elapsed)

            // Wave bars (5)
            let bars: [(CGFloat, CGFloat)] = (0..<5).map { waveBar(elapsed, $0) }

            ZStack(alignment: .top) {
                // HEAD
                let headW = 58.0 * sc
                let headH = 48.0 * sc
                let headX = 19.0 * sc
                let headY =  8.0 * sc

                RoundedRectangle(cornerRadius: 20.0 * sc)
                    .fill(
                        LinearGradient(
                            colors: [headTop, headBot],
                            startPoint: .top, endPoint: .bottom
                        )
                    )
                    .frame(width: headW, height: headH)
                    .shadow(color: .black.opacity(0.18), radius: 6 * sc, x: 0, y: 6 * sc)
                    .overlay(
                        // inner top highlight
                        RoundedRectangle(cornerRadius: 20.0 * sc)
                            .fill(
                                LinearGradient(
                                    colors: [Color.white.opacity(0.9), Color.clear],
                                    startPoint: .top, endPoint: UnitPoint(x: 0.5, y: 0.35)
                                )
                            )
                    )
                    .overlay(
                        // Eyes + mouth drawn as a ZStack overlay
                        ZStack {
                            // Left eye
                            Circle()
                                .fill(eyeColor)
                                .frame(width: 7 * sc, height: 7 * sc)
                                .scaleEffect(x: 1.0, y: eyeScaleY, anchor: .center)
                                .offset(x: -9 * sc, y: -4 * sc)

                            // Right eye
                            Circle()
                                .fill(eyeColor)
                                .frame(width: 7 * sc, height: 7 * sc)
                                .scaleEffect(x: 1.0, y: eyeScaleY, anchor: .center)
                                .offset(x: 9 * sc, y: -4 * sc)

                            // Mouth (small curved bottom border, bottom-half arc)
                            // CSS: width 14px, height 5px, border-radius 0 0 12px 12px,
                            //      border-bottom: 2px solid rgba(32,33,38,.7)
                            // We approximate with a short arc path
                            Path { p in
                                let mW = 14.0 * sc
                                let mH =  5.0 * sc
                                let mX = -mW / 2.0
                                let mY =  5.0 * sc   // offset downward from center
                                p.move(to: CGPoint(x: mX, y: mY))
                                p.addQuadCurve(
                                    to:      CGPoint(x: mX + mW, y: mY),
                                    control: CGPoint(x: mX + mW / 2, y: mY + mH)
                                )
                            }
                            .stroke(eyeColor.opacity(0.7),
                                    style: StrokeStyle(lineWidth: 2.0 * sc, lineCap: .round))
                        }
                    )
                    .scaleEffect(headScale)
                    .offset(x: headX - (96.0 * sc / 2.0) + headW / 2.0,
                            y: headY + headDY)

                // BODY
                let bodyW = 44.0 * sc
                let bodyH = 46.0 * sc
                let bodyX = 26.0 * sc
                let bodyY = 54.0 * sc

                RoundedRectangle(cornerRadius: 18.0 * sc)
                    .fill(
                        LinearGradient(
                            colors: [bodyTop, bodyBot],
                            startPoint: .top, endPoint: .bottom
                        )
                    )
                    .frame(width: bodyW, height: bodyH)
                    .shadow(color: .black.opacity(0.16), radius: 7 * sc, x: 0, y: 7 * sc)
                    .scaleEffect(x: bodyScaleX, y: 1.0)
                    .offset(x: bodyX - (96.0 * sc / 2.0) + bodyW / 2.0,
                            y: bodyY + bodyDY)

                // WAVE BARS (5 bars)
                // Reference: bottom: 6px, height area 22px, gap 5px, bar w 4px
                let waveAreaY: CGFloat = (128.0 - 6.0 - 22.0) * sc  // top of wave area
                let barW:  CGFloat = 4.0 * sc
                let barGap: CGFloat = 5.0 * sc
                let barsTotal = 5.0 * barW + 4.0 * barGap
                let waveStartX = (96.0 * sc - barsTotal) / 2.0 - 96.0 * sc / 2.0

                ForEach(0..<5, id: \.self) { i in
                    let (barH, barOp) = bars[i]
                    let barHeightPt = barH * sc
                    let barX = waveStartX + CGFloat(i) * (barW + barGap)
                    RoundedRectangle(cornerRadius: 99)
                        .fill(
                            LinearGradient(
                                colors: [waveTop, waveBot],
                                startPoint: .top, endPoint: .bottom
                            )
                        )
                        .frame(width: barW, height: barHeightPt)
                        .opacity(barOp)
                        .offset(x: barX + barW / 2.0,
                                y: waveAreaY + (22.0 * sc - barHeightPt) / 2.0)
                }
            }
            .frame(width: 96.0 * sc, height: 128.0 * sc)
        }
    }
}

// MARK: - Main Popover Content View

struct PopoverView: View {
    @ObservedObject var model: StateModel

    @State private var modeSelection: String = "fit"
    @State private var settingsExpanded: Bool = false
    @State private var localFPS: Double = 30

    var body: some View {
        ZStack {
            Color(hex: "#0a0d11").ignoresSafeArea()

            ScrollView(.vertical, showsIndicators: false) {
                VStack(spacing: 0) {
                    headerSection
                    Divider().background(Color(hex: "#222b36"))
                    lastDeviceSection
                    Divider().background(Color(hex: "#222b36"))
                    qrSection
                    Divider().background(Color(hex: "#222b36"))
                    controlsSection
                    Divider().background(Color(hex: "#222b36"))
                    settingsSection
                    Divider().background(Color(hex: "#222b36"))
                    quitSection
                }
            }
        }
        .frame(width: 300)
        .onReceive(model.$appState) { state in
            if let state = state {
                modeSelection = state.mode
                localFPS = Double(state.config.fps)
            }
        }
    }

    // MARK: Header
    var headerSection: some View {
        VStack(spacing: 6) {
            RobotMascot()
            HStack(spacing: 8) {
                Text("AED Screen")
                    .font(.system(size: 14, weight: .semibold, design: .rounded))
                    .foregroundColor(Color(hex: "#eaf0f5"))
                Spacer()
                if model.isLoading {
                    Text(model.statusText)
                        .font(.system(size: 11))
                        .foregroundColor(Color(hex: "#8b95a3"))
                } else {
                    let hasClients = (model.appState?.clients ?? 0) > 0
                    Circle()
                        .fill(hasClients ? Color(hex: "#2ee6a6") : Color(hex: "#8b95a3"))
                        .frame(width: 8, height: 8)
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }

    // MARK: Last device
    var lastDeviceSection: some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text("Останній пристрій")
                    .font(.system(size: 10, weight: .medium))
                    .foregroundColor(Color(hex: "#8b95a3"))
                if let dev = model.appState?.last_device {
                    Text("\(dev.label) · \(dev.ts)")
                        .font(.system(size: 12))
                        .foregroundColor(Color(hex: "#eaf0f5"))
                } else {
                    Text("ще не підключався")
                        .font(.system(size: 12))
                        .foregroundColor(Color(hex: "#8b95a3"))
                }
            }
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    // MARK: QR
    var qrSection: some View {
        VStack(spacing: 8) {
            QRView(image: model.qrImage)
                .padding(.top, 12)

            if let viewURL = model.appState?.server.view_url {
                HStack(spacing: 6) {
                    Text(viewURL)
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundColor(Color(hex: "#8b95a3"))
                        .lineLimit(2)
                        .textSelection(.enabled)
                    Spacer()
                    Button("Копіювати") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(viewURL, forType: .string)
                    }
                    .buttonStyle(AEDButtonStyle(compact: true))
                }
                .padding(.horizontal, 14)
            }
        }
        .padding(.bottom, 12)
    }

    // MARK: Controls (mode + autoconnect)
    var controlsSection: some View {
        VStack(spacing: 10) {
            HStack {
                Text("Режим")
                    .font(.system(size: 12))
                    .foregroundColor(Color(hex: "#8b95a3"))
                Spacer()
                Picker("", selection: $modeSelection) {
                    Text("16:9").tag("fit")
                    Text("Full · Island").tag("fill")
                }
                .pickerStyle(.segmented)
                .frame(width: 160)
                .tint(Color(red: 0.18, green: 0.90, blue: 0.65))
                .onChange(of: modeSelection) { newVal in
                    model.postConfig(["mode": newVal])
                }
            }

            HStack {
                Text("Автопідключення")
                    .font(.system(size: 12))
                    .foregroundColor(Color(hex: "#8b95a3"))
                Spacer()
                Toggle("", isOn: Binding(
                    get: { model.appState?.autoconnect ?? true },
                    set: { val in model.postConfig(["autoconnect": val]) }
                ))
                .toggleStyle(SwitchToggleStyle(tint: Color(hex: "#2ee6a6")))
                .labelsHidden()
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    // MARK: Settings (collapsible)
    var settingsSection: some View {
        DisclosureGroup(isExpanded: $settingsExpanded) {
            VStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Роздільність")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundColor(Color(hex: "#8b95a3"))
                    HStack(spacing: 6) {
                        ForEach([
                            (1280, 800, "1280×800"),
                            (1920, 1080, "1920×1080"),
                            (2560, 1440, "2560×1440")
                        ], id: \.2) { w, h, label in
                            Button(label) {
                                model.postVDCreate(width: w, height: h)
                            }
                            .buttonStyle(AEDButtonStyle(compact: true))
                        }
                    }
                }

                HStack {
                    Text("FPS: \(Int(localFPS))")
                        .font(.system(size: 12))
                        .foregroundColor(Color(hex: "#8b95a3"))
                        .frame(width: 60, alignment: .leading)
                    Slider(value: $localFPS, in: 5...60, step: 1)
                        .accentColor(Color(hex: "#2ee6a6"))
                        .onChange(of: localFPS) { newVal in
                            model.postConfig(["fps": Int(newVal)])
                        }
                }
            }
            .padding(.top, 8)
        } label: {
            Text("Налаштування")
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(Color(hex: "#8b95a3"))
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .accentColor(Color(hex: "#8b95a3"))
    }

    // MARK: Quit
    var quitSection: some View {
        HStack {
            Spacer()
            Button("Вийти") {
                AppDelegate.shared?.quit()
            }
            .buttonStyle(AEDButtonStyle(compact: false, destructive: true))
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }
}

// MARK: - Custom button style

struct AEDButtonStyle: ButtonStyle {
    var compact: Bool = false
    var destructive: Bool = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: compact ? 10 : 12, weight: .medium))
            .foregroundColor(destructive ? Color(hex: "#ff453a") : Color(hex: "#eaf0f5"))
            .padding(.horizontal, compact ? 8 : 14)
            .padding(.vertical, compact ? 4 : 7)
            .background(
                RoundedRectangle(cornerRadius: 6)
                    .fill(Color(hex: "#10141a"))
                    .overlay(
                        RoundedRectangle(cornerRadius: 6)
                            .stroke(
                                destructive ? Color(hex: "#ff453a").opacity(0.5) : Color(hex: "#222b36"),
                                lineWidth: 1
                            )
                    )
            )
            .opacity(configuration.isPressed ? 0.7 : 1.0)
    }
}

// MARK: - Color hex extension

extension Color {
    init(hex: String) {
        let hex = hex.trimmingCharacters(in: CharacterSet.alphanumerics.inverted)
        var int: UInt64 = 0
        Scanner(string: hex).scanHexInt64(&int)
        let a, r, g, b: UInt64
        switch hex.count {
        case 6:
            (a, r, g, b) = (255, int >> 16, int >> 8 & 0xff, int & 0xff)
        case 8:
            (a, r, g, b) = (int >> 24, int >> 16 & 0xff, int >> 8 & 0xff, int & 0xff)
        default:
            (a, r, g, b) = (255, 0, 0, 0)
        }
        self.init(
            .sRGB,
            red: Double(r) / 255,
            green: Double(g) / 255,
            blue: Double(b) / 255,
            opacity: Double(a) / 255
        )
    }
}

// MARK: - AppDelegate

@MainActor
class AppDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    static weak var shared: AppDelegate?

    var statusItem: NSStatusItem!
    var popover: NSPopover!
    var model = StateModel()
    var backendProcess: Process?

    func applicationDidFinishLaunching(_ notification: Notification) {
        AppDelegate.shared = self

        setupStatusItem()
        setupPopover()
        model.startPolling()

        // Check if backend is running in a separate task so it never blocks polling
        Task { @MainActor in
            if await self.pingBackend() == false {
                self.launchBackend()
            }
        }
    }

    func pingBackend() async -> Bool {
        guard let url = URL(string: "http://127.0.0.1:8080/api/state") else { return false }
        do {
            var request = URLRequest(url: url)
            request.timeoutInterval = 1.5
            let (_, response) = try await URLSession.shared.data(for: request)
            if let http = response as? HTTPURLResponse {
                return http.statusCode == 200
            }
        } catch {}
        return false
    }

    func launchBackend() {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        let root = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("aed-screen")
        process.arguments = [root.appendingPathComponent("run_backend.sh").path]
        process.currentDirectoryURL = root
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try? process.run()
        backendProcess = process
    }

    func setupStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = statusItem.button {
            button.image = makeMascotImage()
            button.image?.isTemplate = true
            button.action = #selector(togglePopover)
            button.target = self
        }
    }

    func makeMascotImage() -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let image = NSImage(size: size)
        image.lockFocus()

        let context = NSGraphicsContext.current!.cgContext
        context.setStrokeColor(NSColor.black.cgColor)
        context.setFillColor(NSColor.black.cgColor)

        let s = size.width
        let r = s * 0.22
        let margin = s * 0.08
        let rect = CGRect(x: margin, y: margin, width: s - margin * 2, height: s - margin * 2)
        let path = NSBezierPath(roundedRect: rect, xRadius: r, yRadius: r)
        path.lineWidth = s * 0.08
        path.stroke()

        // Eyes
        let eyeW = s * 0.14
        let eyeH = s * 0.14
        let eyeY = s - s * 0.32 - eyeH  // flip y for AppKit coords
        let leftEye = NSBezierPath(roundedRect: CGRect(x: s * 0.27, y: eyeY, width: eyeW, height: eyeH), xRadius: 1, yRadius: 1)
        leftEye.fill()
        let rightEye = NSBezierPath(roundedRect: CGRect(x: s * 0.59, y: eyeY, width: eyeW, height: eyeH), xRadius: 1, yRadius: 1)
        rightEye.fill()

        // Smile (AppKit coords: y=0 at bottom)
        let smileY = s * 0.38  // in AppKit (flipped from SwiftUI)
        let smilePath = NSBezierPath()
        smilePath.move(to: NSPoint(x: s * 0.30, y: smileY + s * 0.10))
        smilePath.curve(to: NSPoint(x: s * 0.70, y: smileY + s * 0.10),
                        controlPoint1: NSPoint(x: s * 0.40, y: smileY - s * 0.04),
                        controlPoint2: NSPoint(x: s * 0.60, y: smileY - s * 0.04))
        smilePath.lineWidth = s * 0.08
        smilePath.lineCapStyle = .round
        smilePath.stroke()

        image.unlockFocus()
        return image
    }

    func setupPopover() {
        popover = NSPopover()
        popover.contentSize = NSSize(width: 300, height: 500)
        popover.behavior = .transient
        popover.delegate = self
        let content = PopoverView(model: model)
        popover.contentViewController = NSHostingController(rootView: content)
    }

    @objc func togglePopover() {
        guard let button = statusItem.button else { return }
        if popover.isShown {
            popover.performClose(nil)
        } else {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            popover.contentViewController?.view.window?.makeKey()
        }
    }

    func quit() {
        model.stopPolling()
        backendProcess?.terminate()
        NSApp.terminate(nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        model.stopPolling()
        backendProcess?.terminate()
    }
}

// MARK: - Entry point (top-level code is the entry point for single-file swiftc)
// Top-level code runs on the main thread, so MainActor.assumeIsolated is safe here.

let app = NSApplication.shared
let delegate = MainActor.assumeIsolated { AppDelegate() }
app.delegate = delegate
app.setActivationPolicy(.accessory)   // agent app, no Dock icon
app.run()

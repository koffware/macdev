import MacDevCore
import SwiftUI

/// One site's PHP switch, step by step. Each step mirrors one backend call, so every status
/// shown is what MacDev is actually doing at that moment.
struct PHPSwitchProgress: Equatable, Identifiable {
    enum Step: Int, CaseIterable, Identifiable {
        /// Probe the new version's FPM address.
        case knock
        /// Restart its Homebrew service, only when the probe got no answer.
        case wake
        /// Probe again while the restarted FPM binds its address.
        case recheck
        /// Change the site's fastcgi_pass, test and reload nginx, then probe once more.
        case rewire

        var id: Int { rawValue }
    }

    enum State: Equatable {
        case pending, active, done, skipped, warning, failed
    }

    enum Outcome: Equatable {
        case running, switched
        case failed(String)
    }

    let id = UUID()
    let siteID: String
    let domain: String
    let fromVersion: String?
    let toVersion: String
    var address: String?
    var service: String?
    private(set) var states: [Step: State] = Dictionary(uniqueKeysWithValues: Step.allCases.map { ($0, .pending) })
    private(set) var outcome = Outcome.running

    init(site: Site, toVersion: String) {
        siteID = site.id
        domain = site.domain
        fromVersion = site.phpVersion
        self.toVersion = toVersion
    }

    var isFinished: Bool { outcome != .running }
    var activeStep: Step? { Step.allCases.first { states[$0] == .active } }
    /// Whether nginx was being changed when the switch failed; the backend restores it then.
    var failedWhileRewiring: Bool { states[.rewire] == .failed }
    var completedFraction: Double {
        if isFinished { return 1 }
        let finished = Step.allCases.filter { [.done, .skipped, .warning].contains(states[$0]) }
        return Double(finished.count) / Double(Step.allCases.count)
    }

    mutating func start(_ step: Step) { states[step] = .active }

    mutating func mark(_ step: Step, _ state: State) { states[step] = state }

    mutating func succeed() {
        if let step = activeStep { states[step] = .done }
        outcome = .switched
    }

    /// The running step fails; steps that never ran are skipped.
    mutating func fail(_ message: String) {
        if let step = activeStep { states[step] = .failed }
        for step in Step.allCases where states[step] == .pending { states[step] = .skipped }
        outcome = .failed(message)
    }

    // MARK: Copy

    private var target: String { address ?? "its FPM address" }
    private var serviceName: String { service ?? "PHP \(toVersion)" }
    private var previous: String { fromVersion.map { "PHP \($0)" } ?? "its current PHP" }

    func title(of step: Step) -> String {
        switch step {
        case .knock: "Knock on PHP \(toVersion)’s door"
        case .wake: "Wake it up if nobody answers"
        case .recheck: "Wait for it to pick up"
        case .rewire: "Rewire nginx"
        }
    }

    func detail(of step: Step) -> String {
        switch (step, states[step] ?? .pending) {
        case (.knock, .pending): "Check that PHP-FPM is listening at \(target)"
        case (.knock, .active): "Knocking on \(target)…"
        case (.knock, .warning): "Nobody answered at \(target)"
        case (.knock, _): "PHP \(toVersion) answered at \(target)"
        case (.wake, .pending): "Only needed if the knock goes unanswered"
        case (.wake, .active): "Restarting \(serviceName). A gentle nudge, no cold water…"
        case (.wake, .done): "\(serviceName) restarted and rubbing its eyes"
        case (.wake, .failed): "\(serviceName) refused to get out of bed"
        case (.wake, _): "Already awake, no restart needed"
        case (.recheck, .pending): "Give it a few seconds to find its slippers"
        case (.recheck, .active): "Waiting for PHP \(toVersion) to find its slippers…"
        case (.recheck, .done): "PHP \(toVersion) is up and listening at \(target)"
        case (.recheck, .failed): "Still nobody home at \(target)"
        case (.recheck, _): "Answered on the first knock"
        case (.rewire, .pending): "Point \(domain) at PHP \(toVersion), config test first"
        case (.rewire, .active): "Swapping cables. nginx -t first, so no sparks…"
        case (.rewire, .done): "nginx now sends \(domain) to PHP \(toVersion)"
        case (.rewire, .failed): "Put the old cable back: \(domain) uses \(previous) again"
        case (.rewire, _): "Not touched, so \(domain) stays on \(previous)"
        }
    }

    var headline: String {
        switch outcome {
        case .switched: "\(domain) now speaks PHP \(toVersion)"
        case .failed: "\(domain) stays on \(previous)"
        case .running: activeStep.map { detail(of: $0) } ?? "Getting ready…"
        }
    }

    var subheadline: String {
        switch outcome {
        case .switched:
            states[.wake] == .done
                ? "PHP \(toVersion) needed a wake-up restart, but everyone’s talking now."
                : "Smooth handover. No restarts, no drama."
        case .failed(let message): message
        case .running: "Switching \(domain) from \(previous) to PHP \(toVersion)"
        }
    }
}

/// A window-wide modal for a PHP switch: a dimmed backdrop that swallows clicks, and a centred
/// dialog that follows the steps live. It can only be closed once the switch has finished.
struct PHPSwitchModal: View {
    let progress: PHPSwitchProgress
    let onClose: () -> Void

    var body: some View {
        ZStack {
            Color.black.opacity(0.38)
                .ignoresSafeArea()
                .contentShape(Rectangle())
                .onTapGesture {}  // Swallow clicks: the app is blocked while the dialog is up.
                .transition(.opacity)
            dialog
                .transition(.scale(scale: 0.92).combined(with: .opacity))
        }
        .accessibilityAddTraits(.isModal)
    }

    private var dialog: some View {
        VStack(spacing: 18) {
            VStack(spacing: 10) {
                headerIcon
                    .font(.system(size: 40))
                    .frame(width: 64, height: 64)
                    .background(tint.opacity(0.14), in: Circle())
                Text(progress.headline)
                    .font(.title3.weight(.semibold))
                    .multilineTextAlignment(.center)
                    .contentTransition(.opacity)
                    .fixedSize(horizontal: false, vertical: true)
                Text(progress.subheadline)
                    .font(.callout).foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ProgressView(value: progress.completedFraction)
                .progressViewStyle(.linear)
                .tint(tint)
            VStack(alignment: .leading, spacing: 10) {
                ForEach(PHPSwitchProgress.Step.allCases) { step in stepRow(step) }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(14)
            .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
            .overlay {
                RoundedRectangle(cornerRadius: 8).strokeBorder(Color(nsColor: .separatorColor), lineWidth: 0.5)
            }
            footer
        }
        .padding(24)
        .frame(width: 440)
        .background(Color(nsColor: .windowBackgroundColor), in: RoundedRectangle(cornerRadius: 14))
        .overlay { RoundedRectangle(cornerRadius: 14).strokeBorder(Color(nsColor: .separatorColor), lineWidth: 0.5) }
        .shadow(color: .black.opacity(0.3), radius: 30, y: 12)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Switching PHP: \(progress.headline)")
    }

    @ViewBuilder private var footer: some View {
        HStack {
            if progress.isFinished {
                Spacer()
                Button(progress.outcome == .switched ? "Done" : "Close", action: onClose)
                    .keyboardShortcut(.defaultAction)
                    .controlSize(.large)
                // Esc closes too, once there is nothing left to wait for.
                Button("", action: onClose).keyboardShortcut(.cancelAction).hidden().frame(width: 0)
            } else {
                Text("Hang tight, this only takes a few seconds.")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
            }
        }
        .frame(minHeight: 28)
    }

    private var tint: Color {
        switch progress.outcome {
        case .running: .accentColor
        case .switched: .green
        case .failed: progress.failedWhileRewiring ? .orange : .red
        }
    }

    /// A symbol per phase with a looping effect while it runs, and a bounce when the switch ends.
    @ViewBuilder private var headerIcon: some View {
        switch progress.outcome {
        case .switched:
            Image(systemName: "checkmark.seal.fill").foregroundStyle(.green)
                .symbolEffect(.bounce, value: progress.outcome)
        case .failed:
            Image(
                systemName: progress.failedWhileRewiring
                    ? "arrow.uturn.backward.circle.fill" : "exclamationmark.triangle.fill"
            )
            .foregroundStyle(tint)
            .symbolEffect(.bounce, value: progress.outcome)
        case .running:
            switch progress.activeStep {
            case .knock?:
                Image(systemName: "door.left.hand.closed").foregroundStyle(tint)
                    .symbolEffect(.pulse, options: .repeating)
            case .wake?:
                Image(systemName: "sunrise.fill").foregroundStyle(.orange)
                    .symbolEffect(.pulse, options: .repeating)
            case .recheck?:
                Image(systemName: "antenna.radiowaves.left.and.right").foregroundStyle(tint)
                    .symbolEffect(.variableColor.iterative, options: .repeating)
            case .rewire?, nil:
                Image(systemName: "cable.connector").foregroundStyle(tint)
                    .symbolEffect(.pulse, options: .repeating)
            }
        }
    }

    private func stepRow(_ step: PHPSwitchProgress.Step) -> some View {
        let state = progress.states[step] ?? .pending
        return HStack(alignment: .firstTextBaseline, spacing: 10) {
            stepIcon(state).frame(width: 16)
            VStack(alignment: .leading, spacing: 1) {
                Text(progress.title(of: step)).fontWeight(state == .active ? .semibold : .regular)
                Text(progress.detail(of: step)).font(.caption).foregroundStyle(.secondary)
                    .contentTransition(.opacity)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .opacity(state == .pending || state == .skipped ? 0.55 : 1)
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder private func stepIcon(_ state: PHPSwitchProgress.State) -> some View {
        switch state {
        case .active: ProgressView().controlSize(.small)
        case .pending: Image(systemName: "circle").foregroundStyle(.secondary)
        case .done: Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
        case .skipped: Image(systemName: "minus.circle").foregroundStyle(.secondary)
        case .warning: Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.orange)
        case .failed: Image(systemName: "xmark.circle.fill").foregroundStyle(.red)
        }
    }
}

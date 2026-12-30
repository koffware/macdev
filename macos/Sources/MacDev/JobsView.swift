import AppKit
import MacDevCore
import SwiftUI

enum JobSelection {
    /// Job names cannot contain a colon, so this never collides with one.
    static let overview = "jobs:all"
}

struct JobsSidebar: View {
    @ObservedObject var store: SiteStore
    @Binding var selection: String?

    var body: some View {
        List(selection: $selection) {
            Section("Jobs") {
                Label("All Jobs", systemImage: "clock.arrow.2.circlepath").tag(JobSelection.overview)
                ForEach(store.jobs) { job in
                    Label {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(job.name).lineLimit(1)
                            Text("\(job.statusTitle) · \(job.scheduleTitle)")
                                .font(.caption).lineLimit(1)
                                .foregroundStyle(job.needsAttention ? Color.red : Color.secondary)
                        }
                    } icon: {
                        Image(systemName: job.isWorker ? "arrow.triangle.2.circlepath" : "clock")
                    }
                    .tag(job.id)
                }
            }
        }
        .listStyle(.sidebar)
    }
}

struct JobsView: View {
    @ObservedObject var store: SiteStore
    @Binding var selection: String?
    let onAdd: () -> Void
    @State private var editing: Job?
    @State private var removing: Job?

    var body: some View {
        Group {
            if let job = store.jobs.first(where: { $0.id == selection }) {
                JobDetailView(store: store, job: job, onEdit: { editing = job }, onRemove: { removing = job })
                    .id(job.id)
            } else {
                overview
            }
        }
        .task {
            // Runs start and end on their own, so keep the states current while this page is open.
            while !Task.isCancelled {
                await store.loadJobs()
                try? await Task.sleep(for: .seconds(5))
            }
        }
        .sheet(item: $editing) { job in JobEditor(store: store, job: job) { selection = $0 } }
        .confirmationDialog(
            "Remove \(removing?.name ?? "job")?",
            isPresented: Binding(get: { removing != nil }, set: { if !$0 { removing = nil } }),
            titleVisibility: .visible
        ) {
            if let job = removing {
                Button("Remove \(job.name)", role: .destructive) {
                    Task { await store.controlJob(job, action: "remove") }
                }
            }
        } message: {
            Text("The job is stopped and its schedule deleted. Project files and the job’s log are kept.")
        }
    }

    private var overview: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let error = store.jobsError { Text(error).foregroundStyle(.red).textSelection(.enabled) }
            List(store.jobs) { job in row(job) }
                .listStyle(.inset(alternatesRowBackgrounds: true))
                .overlay {
                    if store.jobs.isEmpty && store.jobsError == nil {
                        if store.hasLoadedJobs {
                            ContentUnavailableView {
                                Label("No jobs yet", systemImage: "clock.arrow.2.circlepath")
                            } description: {
                                Text("Run a command on a schedule, or keep a worker running.")
                            } actions: {
                                Button("Add Job", action: onAdd).disabled(store.isBusy)
                            }
                        } else {
                            ProgressView("Reading jobs…")
                        }
                    }
                }
            Text(
                "Jobs run while you are logged in. Runs missed during sleep happen once on wake; runs missed while the Mac is off are skipped."
            )
            .font(.caption).foregroundStyle(.secondary)
        }
        .padding(20)
        .frame(maxWidth: 1000, maxHeight: .infinity, alignment: .topLeading)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func row(_ job: Job) -> some View {
        HStack(spacing: 14) {
            Image(systemName: job.isWorker ? "arrow.triangle.2.circlepath" : "clock")
                .font(.title2).foregroundStyle(.secondary).frame(width: 28)
            VStack(alignment: .leading, spacing: 5) {
                Text(job.name).fontWeight(.semibold)
                HStack(spacing: 10) {
                    JobStatusLabel(job: job)
                    Text(job.scheduleTitle).foregroundStyle(.secondary)
                    if let next = job.nextRunDate {
                        Text("Next \(next.formatted(.relative(presentation: .named)))").foregroundStyle(.secondary)
                    }
                }
                .font(.caption)
                if let command = job.command {
                    Text(command).font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.middle).help(command)
                }
            }
            Spacer()
            JobControls(
                store: store, job: job, showDetails: { selection = job.id }, onEdit: { editing = job },
                onRemove: { removing = job })
        }
        .padding(.vertical, 6)
        .contentShape(Rectangle())
        .onTapGesture(count: 2) { selection = job.id }
    }
}

private struct JobStatusLabel: View {
    let job: Job

    var body: some View {
        Label(job.statusTitle, systemImage: icon).foregroundStyle(color)
    }

    private var icon: String {
        if job.needsAttention { return "exclamationmark.circle.fill" }
        return job.isActive ? "checkmark.circle.fill" : "pause.circle"
    }

    private var color: Color {
        if job.needsAttention { return .red }
        return job.isActive ? .green : .secondary
    }
}

private struct JobControls: View {
    @ObservedObject var store: SiteStore
    let job: Job
    var showDetails: (() -> Void)?
    let onEdit: () -> Void
    let onRemove: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            if job.state != "unreadable" { primary }
            Menu {
                if let showDetails {
                    Button("Show Details", action: showDetails)
                    Divider()
                }
                Button("Edit…", action: onEdit).disabled(job.revision == nil)
                Button("Stop") { control("stop") }.disabled(!job.isActive)
                Divider()
                Button("Remove…", role: .destructive, action: onRemove)
            } label: {
                Image(systemName: "ellipsis")
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().frame(width: 24)
            .help("More actions").accessibilityLabel("Actions for \(job.name)")
        }
        .disabled(store.isBusy)
    }

    @ViewBuilder private var primary: some View {
        if !job.isActive {
            Button("Start") { control("start") }.help("Start \(job.name) and launch it at login")
        } else if job.isWorker {
            Button("Restart") { control("restart") }.help("Restart the worker, for example after changing its code")
        } else {
            Button("Run Now") { control("run") }
                .disabled(job.isRunning).help("Run the command now, without waiting for its schedule")
        }
    }

    private func control(_ action: String) { Task { await store.controlJob(job, action: action) } }
}

private struct JobDetailView: View {
    @ObservedObject var store: SiteStore
    let job: Job
    let onEdit: () -> Void
    let onRemove: () -> Void

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                HStack(alignment: .center, spacing: 18) {
                    VStack(alignment: .leading, spacing: 7) {
                        Text(job.name).font(.title2.weight(.semibold)).textSelection(.enabled)
                        JobStatusLabel(job: job).font(.callout)
                    }
                    Spacer(minLength: 12)
                    if job.revision != nil { Button("Edit…", action: onEdit).disabled(store.isBusy) }
                    JobControls(store: store, job: job, onEdit: onEdit, onRemove: onRemove)
                }
                if let error = job.error ?? store.jobsError {
                    Text(error).font(.callout).foregroundStyle(.red).textSelection(.enabled)
                }
                Divider()
                if job.error == nil {
                    section("Schedule") { schedule }
                    section("Command") { command }
                }
                if let log = job.log {
                    section("Output") {
                        LogFileRow(
                            title: "Log", path: log.path, exists: log.exists, size: log.size,
                            modified: log.modifiedDate,
                            open: { NSWorkspace.shared.open(URL(fileURLWithPath: log.path)) },
                            read: { await store.readJobLog(job) })
                    }
                }
                section("Definition") {
                    DetailRow("LaunchAgent") {
                        PathText(value: job.configPath)
                        Spacer(minLength: 0)
                        Button("Show in Finder") { store.revealFile(job.configPath) }
                    }
                }
            }
            .padding(20)
            .frame(maxWidth: 1060, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    @ViewBuilder private var schedule: some View {
        DetailRow("Runs") {
            Text(job.scheduleTitle)
            if let cron = job.cron, cron != job.scheduleTitle {
                Text(cron).font(.system(.callout, design: .monospaced)).foregroundStyle(.secondary)
            }
        }
        Divider()
        if let next = job.nextRunDate {
            DetailRow("Next run") { Text(next.formatted(date: .abbreviated, time: .shortened)) }
            Divider()
        }
        if let pid = job.pid {
            DetailRow("Process") { Text("PID \(String(pid))") }
            Divider()
        }
        DetailRow("Last exit") {
            Text(job.lastExit.map { $0 == "0" ? "Succeeded" : (Int($0) == nil ? $0 : "Exit code \($0)") } ?? "—")
                .foregroundStyle(job.lastRunFailed && !job.isWorker ? .red : .primary)
        }
    }

    @ViewBuilder private var command: some View {
        DetailRow("Command") {
            Text(job.command ?? "").font(.system(.callout, design: .monospaced)).textSelection(.enabled)
        }
        Divider()
        DetailRow("Folder") {
            PathText(value: job.directory ?? "")
            Spacer(minLength: 0)
            if let directory = job.directory { Button("Show in Finder") { store.revealFile(directory) } }
        }
        if let version = job.phpVersion {
            Divider()
            DetailRow("PHP") {
                Text("PHP \(version)")
                Text(job.followsSite == true ? "Follows the site" : "Fixed").foregroundStyle(.secondary)
            }
        }
    }

    private func section<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title).font(.headline)
            WorkspacePanel(content: content)
        }
    }
}

struct JobEditor: View {
    @ObservedObject var store: SiteStore
    let job: Job?
    let onSaved: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var draft = JobDraft()
    @State private var isWorker = false
    @State private var cron = "0 3 * * *"

    private static let presets = ["*/5 * * * *", "*/15 * * * *", "0 * * * *", "0 3 * * *"]

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(job == nil ? "Add Job" : "Edit \(draft.name)").font(.title2.weight(.semibold))
            Form {
                if job == nil {
                    TextField("Name", text: $draft.name, prompt: Text("myapp-cleanup"))
                    caption("Lowercase letters, digits, - and _. Names are shared by all projects.")
                }
                HStack {
                    TextField("Project folder", text: $draft.directory, prompt: Text("~/workspace/myapp"))
                    Menu("Site") {
                        ForEach(store.sites.filter { $0.projectRoot != nil }) { site in
                            Button(site.domain) { draft.directory = site.projectRoot ?? "" }
                        }
                    }
                    .fixedSize().disabled(store.sites.isEmpty)
                    Button("Choose…") { chooseFolder() }
                }
                TextField("Command", text: $draft.command, prompt: Text("bin/console app:cleanup"))
                caption("Runs in the project folder without a shell. For pipes or &&, use sh -c '…'.")
                Picker("Run", selection: $isWorker) {
                    Text("On a schedule").tag(false)
                    Text("Always, as a worker").tag(true)
                }
                .pickerStyle(.radioGroup)
                if isWorker {
                    caption(
                        "Starts now and at login, and restarts whenever it exits. Use this for queue consumers and Symfony Scheduler, such as messenger:consume scheduler_default."
                    )
                } else {
                    HStack {
                        TextField("Schedule", text: $cron, prompt: Text("0 3 * * *"))
                        Menu("Presets") {
                            ForEach(Self.presets, id: \.self) { preset in
                                Button(Job.describe(preset)) { cron = preset }
                            }
                        }
                        .fixedSize()
                    }
                    caption(
                        Job.describe(trimmedCron) == trimmedCron
                            ? "Minute, hour, day, month, weekday, in local time." : Job.describe(trimmedCron))
                }
                Picker("PHP version", selection: $draft.phpVersion) {
                    Text("Same as the site").tag(String?.none)
                    ForEach(store.phpVersions, id: \.self) { Text("PHP \($0)").tag(String?.some($0)) }
                }
            }
            .textFieldStyle(.roundedBorder)
            if let error = store.error {
                ScrollView {
                    Text(error).foregroundStyle(.red).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 100)
            }
            HStack {
                if store.isBusy { ProgressView().controlSize(.small) }
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction).disabled(store.isBusy)
                Button(job == nil ? "Create Job" : "Save Changes") { save() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(
                        store.isBusy || !draft.hasValidName || draft.command.isEmpty || draft.directory.isEmpty
                            || (!isWorker && trimmedCron.isEmpty))
            }
        }
        .padding(24).frame(width: 630)
        .interactiveDismissDisabled(store.isBusy)
        .onAppear {
            if let job {
                draft = JobDraft(job)
                isWorker = job.isWorker
                cron = job.cron ?? cron
            }
            store.error = nil
        }
    }

    private var trimmedCron: String { cron.trimmingCharacters(in: .whitespaces) }

    private func caption(_ text: String) -> some View {
        Text(text).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    }

    private func save() {
        var draft = draft
        draft.cron = isWorker ? nil : trimmedCron
        Task {
            if await store.saveJob(draft) {
                onSaved(draft.name)
                dismiss()
            }
        }
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.message = "Choose the project folder the command runs in."
        panel.prompt = "Choose"
        if !draft.directory.isEmpty {
            let home = FileManager.default.homeDirectoryForCurrentUser
            panel.directoryURL =
                draft.directory.hasPrefix("~/")
                ? home.appendingPathComponent(String(draft.directory.dropFirst(2)))
                : URL(fileURLWithPath: draft.directory)
        }
        if panel.runModal() == .OK, let url = panel.url { draft.directory = url.path }
    }
}

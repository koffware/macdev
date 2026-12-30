import Foundation

public struct JobList: Decodable, Sendable { public let jobs: [Job] }

/// A command launchd runs for MacDev: on a cron schedule, or kept running as a worker.
public struct Job: Decodable, Identifiable, Equatable, Sendable {
    public let name: String
    /// "running", "scheduled", "restarting", "stopped", "not-loaded", or "unreadable".
    public let state: String
    /// nil for a worker.
    public let cron: String?
    /// ISO 8601; nil for workers and stopped jobs.
    public let nextRun: String?
    public let pid: Int?
    /// An exit code, or a signal such as "Terminated: 15"; nil before the first run ends.
    public let lastExit: String?
    public let phpVersion: String?
    public let followsSite: Bool?
    public let directory: String?
    public let command: String?
    public let log: SiteLog?
    public let configPath: String
    public let revision: String?
    /// Why the job's file could not be read; the other details are missing then.
    public let error: String?

    enum CodingKeys: String, CodingKey {
        case name, state, cron, pid, directory, command, log, revision, error
        case nextRun = "next_run"
        case lastExit = "last_exit"
        case phpVersion = "php_version"
        case followsSite = "follows_site"
        case configPath = "config_path"
    }

    public var id: String { name }
    public var isWorker: Bool { cron == nil }
    public var isRunning: Bool { state == "running" }
    /// Whether launchd has the job, so it can be run or restarted.
    public var isActive: Bool { ["running", "scheduled", "restarting"].contains(state) }
    public var nextRunDate: Date? { nextRun.flatMap { try? Date($0, strategy: .iso8601) } }
    public var lastRunFailed: Bool { lastExit.map { $0 != "0" } ?? false }
    public var needsAttention: Bool {
        ["not-loaded", "unreadable", "restarting"].contains(state) || (state == "scheduled" && lastRunFailed)
    }

    public var statusTitle: String {
        switch state {
        case "running": "Running"
        case "scheduled": lastRunFailed ? "Last run failed" : "Scheduled"
        case "restarting": "Waiting to restart"
        case "stopped": "Stopped"
        case "not-loaded": "Not loaded"
        case "unreadable": "Unreadable"
        default: state.capitalized
        }
    }

    public var scheduleTitle: String { cron.map(Self.describe) ?? "Worker" }

    /// Plain words for common schedules; other expressions are shown as written.
    public static func describe(_ cron: String) -> String {
        let fields = cron.split(separator: " ").map(String.init)
        guard fields.count == 5, fields[2...].allSatisfy({ $0 == "*" }) else { return cron }
        let (minute, hour) = (fields[0], fields[1])
        if hour == "*" {
            if minute == "*" { return "Every minute" }
            if minute == "0" { return "Every hour" }
            if minute.hasPrefix("*/"), let step = Int(minute.dropFirst(2)), step > 1, 60.isMultiple(of: step) {
                return "Every \(step) minutes"
            }
        }
        if let minute = Int(minute), let hour = Int(hour) {
            return "Every day at " + String(format: "%02d:%02d", hour, minute)
        }
        return cron
    }
}

/// What the job editor saves.
public struct JobDraft: Equatable, Sendable {
    public var name = ""
    public var command = ""
    public var directory = ""
    /// nil keeps the command running as a worker.
    public var cron: String?
    /// nil follows the PHP version of the folder's site.
    public var phpVersion: String?
    /// Set when editing, so a job changed elsewhere is not overwritten.
    public var revision: String?

    public init() {}

    public init(_ job: Job) {
        name = job.name
        command = job.command ?? ""
        directory = job.directory ?? ""
        cron = job.cron
        phpVersion = job.followsSite == true ? nil : job.phpVersion
        revision = job.revision
    }

    /// Matches the backend's rule for job names.
    public var hasValidName: Bool { name.wholeMatch(of: /[a-z0-9][a-z0-9_-]{0,62}/) != nil }

    var arguments: [String] {
        // "--option=value" keeps values that begin with a dash from being read as options.
        var arguments = ["job-save", "--name", name, "--command=\(command)", "--directory=\(directory)"]
        if let cron { arguments.append("--cron=\(cron)") }
        if let phpVersion { arguments += ["--version", phpVersion] }
        if let revision { arguments += ["--revision", revision] }
        return arguments
    }
}

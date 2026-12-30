import Foundation
import XCTest

@testable import MacDevCore

final class JobsTests: XCTestCase {
    private func job(_ overrides: [String: Any] = [:]) throws -> Job {
        var fields: [String: Any] = [
            "name": "cleanup", "state": "scheduled", "cron": "0 3 * * *", "next_run": "2026-12-31T02:00:00Z",
            "pid": NSNull(), "last_exit": "0", "php_version": "8.4", "follows_site": true, "directory": "/work/app",
            "command": "php bin/console app:clean", "config_path": "/a.plist", "revision": "abc", "error": NSNull(),
            "log": ["kind": "output", "path": "/a.log", "exists": false, "size": NSNull(), "modified": NSNull()],
        ]
        fields.merge(overrides) { $1 }
        return try JSONDecoder().decode(Job.self, from: JSONSerialization.data(withJSONObject: fields))
    }

    func testStates() throws {
        XCTAssertEqual(try job().statusTitle, "Scheduled")
        XCTAssertNotNil(try job().nextRunDate)
        XCTAssertFalse(try job().needsAttention)
        XCTAssertEqual(try job(["last_exit": "3"]).statusTitle, "Last run failed")
        XCTAssertTrue(try job(["last_exit": "3"]).needsAttention)
        // A worker that was restarted has a signal as its last exit, which is not a problem.
        let worker = try job(["state": "running", "cron": NSNull(), "last_exit": "Terminated: 15"])
        XCTAssertFalse(worker.needsAttention)
        XCTAssertEqual(worker.scheduleTitle, "Worker")
        XCTAssertFalse(try job(["state": "stopped"]).isActive)
    }

    func testDecodesUnreadableJob() throws {
        let data = Data(#"{"name":"x","state":"unreadable","config_path":"/x","error":"bad file"}"#.utf8)
        let job = try JSONDecoder().decode(Job.self, from: data)
        XCTAssertTrue(job.needsAttention)
        XCTAssertNil(job.revision)
    }

    func testDescribesCommonSchedules() {
        XCTAssertEqual(Job.describe("*/15 * * * *"), "Every 15 minutes")
        XCTAssertEqual(Job.describe("0 * * * *"), "Every hour")
        XCTAssertEqual(Job.describe("5 3 * * *"), "Every day at 03:05")
        // Not evenly spaced, or limited to some days: shown as written.
        for cron in ["*/7 * * * *", "0 3 * * 1", "@daily", "0 9-17 * * *"] { XCTAssertEqual(Job.describe(cron), cron) }
    }

    func testDraftArguments() throws {
        var draft = JobDraft(try job())
        XCTAssertNil(draft.phpVersion, "A job that follows its site has no fixed version")
        XCTAssertEqual(
            draft.arguments,
            [
                "job-save", "--name", "cleanup", "--command=php bin/console app:clean", "--directory=/work/app",
                "--cron=0 3 * * *", "--revision", "abc",
            ])
        draft.cron = nil
        draft.revision = nil
        draft.phpVersion = "8.2"
        XCTAssertEqual(draft.arguments.suffix(2), ["--version", "8.2"])
        XCTAssertFalse(draft.arguments.contains { $0.hasPrefix("--cron") })
        XCTAssertTrue(draft.hasValidName)
        for name in ["", "My Job", "-x", "a.b"] {
            draft.name = name
            XCTAssertFalse(draft.hasValidName)
        }
    }
}

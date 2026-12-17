import XCTest
@testable import VoxNote

final class HistoryGroupingTests: XCTestCase {
    private func entry(_ id: Int64, group: String? = nil) -> TranscriptEntry {
        TranscriptEntry(
            id: id,
            text: "text \(id)",
            createdAtMs: id * 1000,
            language: "auto",
            deviceName: "phone",
            jobID: "job-\(id)",
            groupID: group
        )
    }

    func testEntriesWithoutAGroupStaySeparate() {
        let items = HistoryGrouping.build([entry(1), entry(2)])
        XCTAssertEqual(items.count, 2)
        if case .single(let first) = items[0] {
            XCTAssertEqual(first.id, 1)
        } else {
            XCTFail("expected a single entry")
        }
    }

    func testGroupedEntriesBecomeOneItemInChronologicalOrder() {
        // History is newest first: segment 3, then segment 2, then segment 1.
        let items = HistoryGrouping.build([
            entry(3, group: "m1"),
            entry(1, group: "m1"),
            entry(2, group: "m1")
        ])
        XCTAssertEqual(items.count, 1)
        guard case .group(let id, let parts) = items[0] else {
            XCTFail("expected a group")
            return
        }
        XCTAssertEqual(id, "m1")
        XCTAssertEqual(parts.map { $0.id }, [1, 2, 3])
    }

    func testGroupKeepsThePositionOfItsNewestPart() {
        let items = HistoryGrouping.build([
            entry(10, group: "m2"),
            entry(20),
            entry(11, group: "m1")
        ])
        XCTAssertEqual(items.count, 3)
        if case .group(let id, _) = items[0] {
            XCTAssertEqual(id, "m2")
        } else {
            XCTFail("expected the group first")
        }
        if case .single(let single) = items[1] {
            XCTAssertEqual(single.id, 20)
        } else {
            XCTFail("expected a single entry")
        }
        if case .group(let id, let parts) = items[2] {
            XCTAssertEqual(id, "m1")
            XCTAssertEqual(parts.map { $0.id }, [11])
        } else {
            XCTFail("expected the older group last")
        }
    }

    func testDifferentGroupsDoNotMerge() {
        let items = HistoryGrouping.build([
            entry(1, group: "a"),
            entry(2, group: "b")
        ])
        XCTAssertEqual(items.count, 2)
    }

    func testItemIdentifiersAreUnique() {
        let items = HistoryGrouping.build([
            entry(1),
            entry(2, group: "m"),
            entry(3, group: "m")
        ])
        let identifiers = items.map { $0.id }
        XCTAssertEqual(Set(identifiers).count, identifiers.count)
    }
}

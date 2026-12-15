"""One-shot cleanup: merge duplicate profiles and activities in an existing DB.

For each group of profiles sharing a name, the oldest (lowest id) is kept. Activities
under the duplicates are moved to the keeper; if an activity with the same name already
exists on the keeper, the duplicate's executions are re-pointed to the keeper's activity
and the duplicate activity is deleted. Finally, duplicate profiles are deleted.

Usage: python scripts/dedupe_profiles.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import db


def dedupe(dry_run: bool = False) -> None:
    with db.connect() as conn:
        profiles = conn.execute("SELECT id, name FROM profiles ORDER BY id ASC").fetchall()
        by_name: dict[str, list[int]] = defaultdict(list)
        for row in profiles:
            by_name[row["name"]].append(row["id"])

        total_profiles_removed = 0
        total_activities_merged = 0

        for name, ids in by_name.items():
            if len(ids) <= 1:
                continue
            keeper = ids[0]
            dupes = ids[1:]
            print(f"Profile '{name}': keeping #{keeper}, merging {dupes}")

            for dup_id in dupes:
                # For each activity on the duplicate profile, decide: merge into
                # keeper's existing activity, or move it over.
                activities = conn.execute(
                    "SELECT id, name FROM activities WHERE profile_id = ?",
                    (dup_id,),
                ).fetchall()
                for act in activities:
                    existing = conn.execute(
                        "SELECT id FROM activities WHERE profile_id = ? AND name = ? ORDER BY id ASC LIMIT 1",
                        (keeper, act["name"]),
                    ).fetchone()
                    if existing:
                        # Re-point this duplicate activity's executions to the keeper's
                        # activity, then delete the duplicate.
                        if not dry_run:
                            conn.execute(
                                "UPDATE executions SET activity_id = ? WHERE activity_id = ?",
                                (existing["id"], act["id"]),
                            )
                            conn.execute("DELETE FROM activities WHERE id = ?", (act["id"],))
                        total_activities_merged += 1
                        print(
                            f"  Activity '{act['name']}' #{act['id']} → merged into #{existing['id']}"
                        )
                    else:
                        if not dry_run:
                            conn.execute(
                                "UPDATE activities SET profile_id = ? WHERE id = ?",
                                (keeper, act["id"]),
                            )
                        print(
                            f"  Activity '{act['name']}' #{act['id']} → moved to profile #{keeper}"
                        )

                if not dry_run:
                    conn.execute("DELETE FROM profiles WHERE id = ?", (dup_id,))
                total_profiles_removed += 1

        # Also dedupe activities within each remaining profile (same (profile_id, name)
        # appearing more than once — can happen if the seed itself was buggy earlier).
        for prof in conn.execute("SELECT id FROM profiles").fetchall():
            acts = conn.execute(
                "SELECT id, name FROM activities WHERE profile_id = ? ORDER BY id ASC",
                (prof["id"],),
            ).fetchall()
            by_act_name: dict[str, list[int]] = defaultdict(list)
            for a in acts:
                by_act_name[a["name"]].append(a["id"])
            for aname, aids in by_act_name.items():
                if len(aids) <= 1:
                    continue
                keep_act, dup_acts = aids[0], aids[1:]
                print(f"Activity '{aname}' in profile #{prof['id']}: keeping #{keep_act}, removing {dup_acts}")
                for dup in dup_acts:
                    if not dry_run:
                        conn.execute(
                            "UPDATE executions SET activity_id = ? WHERE activity_id = ?",
                            (keep_act, dup),
                        )
                        conn.execute("DELETE FROM activities WHERE id = ?", (dup,))
                    total_activities_merged += 1

        action = "Would remove" if dry_run else "Removed"
        print(
            f"\n{action} {total_profiles_removed} duplicate profiles and "
            f"merged {total_activities_merged} duplicate activities."
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
    args = parser.parse_args()
    dedupe(dry_run=args.dry_run)


if __name__ == "__main__":
    main()

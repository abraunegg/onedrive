"""Account-root housekeeping boundaries for the measured standard-suite hotspots."""
# Preserve the standard test order and full subject scope. Move the cleanup of
# already executed cohorts forward, rather than repeatedly pulling their files.
CLEANUP_BOUNDARIES = (3, 13, 24, 25, 33)


def needs_checkpoint(previous_case_id, next_case_id):
    return (previous_case_id is not None and
            any(int(previous_case_id) < boundary <= int(next_case_id)
                for boundary in CLEANUP_BOUNDARIES))


def planned_checkpoints(case_ids):
    """A filtered suite cleans only when it actually crosses a boundary."""
    return [current for previous, current in zip(case_ids, case_ids[1:])
            if needs_checkpoint(previous, current)]

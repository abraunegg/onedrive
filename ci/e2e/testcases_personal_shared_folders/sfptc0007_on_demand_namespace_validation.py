from framework.shared_folder_on_demand import SharedFolderOnDemandNamespaceCase
from testcases_personal_shared_folders.shared_folder_common import (
    EXPECTED_TYPED_MANIFEST,
    REQUIRED_STDOUT_MARKERS,
)


class SharedFolderPersonalTestCase0007OnDemandNamespaceValidation(SharedFolderOnDemandNamespaceCase):
    case_id = "sfptc0007"
    name = "personal shared folders on-demand namespace validation"
    description = (
        "Validate Milestone 1 read-only cloud-only presentation across the existing "
        "Personal Shared Folder fixture"
    )
    expected_manifest = tuple(EXPECTED_TYPED_MANIFEST)
    required_stdout_markers = tuple(
        marker for marker in REQUIRED_STDOUT_MARKERS
        if marker.startswith("Syncing this OneDrive Personal Shared Folder:")
    ) + ("Sync with Microsoft OneDrive is complete",)
    marker_prefix = "Syncing this OneDrive Personal Shared Folder:"

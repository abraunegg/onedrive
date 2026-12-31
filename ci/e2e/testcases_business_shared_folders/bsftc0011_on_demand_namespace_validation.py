from framework.shared_folder_on_demand import SharedFolderOnDemandNamespaceCase
from testcases_business_shared_folders.shared_folder_common import (
    REQUIRED_STDOUT_MARKERS,
    REQUIRED_TYPED_MANIFEST_ENTRIES,
)


class BusinessSharedFolderTestCase0011OnDemandNamespaceValidation(SharedFolderOnDemandNamespaceCase):
    case_id = "bsftc0011"
    name = "business shared folders on-demand namespace validation"
    description = (
        "Validate Milestone 1 read-only cloud-only presentation across the existing "
        "Business Shared Folder fixture"
    )
    expected_manifest = tuple(REQUIRED_TYPED_MANIFEST_ENTRIES)
    required_stdout_markers = tuple(
        marker for marker in REQUIRED_STDOUT_MARKERS
        if marker.startswith("Syncing this OneDrive Business Shared Folder:")
    ) + ("Sync with Microsoft OneDrive is complete",)
    marker_prefix = "Syncing this OneDrive Business Shared Folder:"
    business_shared_items = True

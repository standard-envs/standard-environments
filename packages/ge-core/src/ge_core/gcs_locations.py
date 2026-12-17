"""Cloud Storage bucket locations and permitted dual-region pairings."""

from __future__ import annotations

# Regional, multi-region and dual-region tables, including pairing notes 1–5.
# https://cloud.google.com/storage/docs/locations (checked 2026-12-15)
GCS_MULTI_REGIONS = frozenset({"asia", "eu", "us"})
GCS_PREDEFINED_DUAL_REGIONS = {
    "asia1": frozenset({"asia-northeast1", "asia-northeast2"}),
    "eur4": frozenset({"europe-north1", "europe-west4"}),
    "eur5": frozenset({"europe-west1", "europe-west2"}),
    "eur7": frozenset({"europe-west2", "europe-west3"}),
    "eur8": frozenset({"europe-west3", "europe-west6"}),
    "nam4": frozenset({"us-central1", "us-east1"}),
}

_CONFIGURABLE_MEMBERS = {
    "asia": {"asia-east1", "asia-southeast1"},
    "au": {"australia-southeast1", "australia-southeast2"},
    "ca": {"northamerica-northeast1", "northamerica-northeast2"},
    "de": {"europe-west3", "europe-west10"},
    "eu": {
        "europe-central2",
        "europe-north1",
        "europe-southwest1",
        "europe-west1",
        "europe-west3",
        "europe-west4",
        "europe-west8",
        "europe-west9",
        "europe-west10",
        "europe-west12",
    },
    "in": {"asia-south1", "asia-south2"},
    "it": {"europe-west8", "europe-west12"},
    "us": {
        "us-central1",
        "us-east1",
        "us-east4",
        "us-east5",
        "us-south1",
        "us-west1",
        "us-west2",
        "us-west3",
        "us-west4",
    },
}

# Add regions unavailable in either kind of pair.
GCS_REGIONS = frozenset(
    {
        "africa-south1",
        "asia-east2",
        "asia-northeast3",
        "asia-southeast2",
        "asia-southeast3",
        "europe-north2",
        "me-central1",
        "me-central2",
        "me-west1",
        "northamerica-south1",
        "southamerica-east1",
        "southamerica-west1",
    }
).union(*GCS_PREDEFINED_DUAL_REGIONS.values(), *_CONFIGURABLE_MEMBERS.values())


def is_configurable_dual_region(location: str, members: frozenset[str]) -> bool:
    """Check a normalized pair against its GCS area and the pairing restrictions."""
    eligible = _CONFIGURABLE_MEMBERS.get(location)
    if len(members) != 2 or not eligible or not members <= eligible:
        return False
    if members in GCS_PREDEFINED_DUAL_REGIONS.values():
        return False
    if "us-east5" in members:
        return bool(members & {"us-central1", "us-east1"})
    if location == "eu":
        return members not in (_CONFIGURABLE_MEMBERS["de"], _CONFIGURABLE_MEMBERS["it"])
    return True

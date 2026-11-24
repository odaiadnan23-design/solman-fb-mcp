"""Document enumeration over OData — the supported replacement for RFC table reads.

``rfc.documents`` read CRMD_ORDERADM_H through /sap/bc/soap/rfc. Basis switched
that ICF node off on 19-Nov-2026 (SAP GCO hardening, Note 3250501), so it is not
coming back. The Solution Readiness Dashboard services (``salm/SRD_*_ALP_DASH_SRV``)
back Fiori apps on the same system, filter on the server, and cover the Focused
Build types: work packages, requirements, work items and defect corrections.

Three behaviours of these services shape the code below (all observed on PM1):

* Without ``$select`` a row is one JOIN result (work package x work item x defect
  correction), so the same document repeats. With ``$select`` the service groups
  by the selected fields. Rows are still de-duplicated by id here.
* ``$top``/``$skip`` are ignored by the work package and requirement services —
  every match comes back. So max_rows is applied client-side, and a filter is
  the only way to keep a call small.
* Selecting ``ProcessType`` on the requirement service returns nothing at all.
  The type is fixed per source instead.

ChaRM types (ZMCR requests for change, Gore normal changes) are NOT in these
services; for those ``documents()`` still needs RFC and says so.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import rfc
from client import client_for, odata_literal


@dataclass(frozen=True)
class Source:
    key: str                 # friendly name
    service: str
    entity_set: str
    id: str
    guid: str
    title: str
    title_uc: str            # upper-cased title, the only one substringof matches reliably
    status: str
    types: tuple[str, ...]   # process types this source holds
    type_field: str = ""     # row field carrying the process type, if selectable
    extra: tuple[str, ...] = ()


_COMMON = ("CreatedAt", "CreatedBy", "ChangedOn", "ChangedBy")

SOURCES: tuple[Source, ...] = (
    Source("work_package", "/sap/opu/odata/salm/SRD_WP_ALP_DASH_SRV", "WorkPackageDetailsSet",
           "WpId", "WpGuid", "WpTitle", "WpTitleUc", "DetailStatusText",
           ("S1IT",), "ProcessType", ("ActualReleaseName",)),
    Source("requirement", "/sap/opu/odata/salm/SRD_REQ_ALP_DASH_SRV", "RequirementDetailsSet",
           "ReqId", "ReqGuid", "ReqTitle", "ReqTitleUc", "DetailStatusText",
           ("S1BR",), "", ("PlannedProjectName",)),
    Source("work_item", "/sap/opu/odata/salm/SRD_WI_ALP_DASH_SRV", "WorkItemDetailsSet",
           "WiId", "WiGuid", "WiTitle", "WiTitleUc", "DetailStatusText",
           ("S1MJ", "S1CG"), "ProcessTypeId", ("ActualReleaseName",)),
    Source("defect_correction", "/sap/opu/odata/salm/SRD_DEF_COR_ALP_DASH_SRV",
           "DefectCorrectionDetailsSet",
           "DefectCorrId", "DefectCorrGuid", "DefectCorrTitle", "DefectCorrTitleUc", "StatusText",
           ("S1TM",), "", ("ActualReleaseName",)),
)

COVERED_TYPES: frozenset[str] = frozenset(t for s in SOURCES for t in s.types)

_DATE = re.compile(r"/Date\((-?\d+)\)/")


def sources_for(process_type: str) -> list[Source]:
    """Sources holding a process type; all of them when the type is blank."""
    pt = (process_type or "").upper()
    if not pt:
        return list(SOURCES)
    return [s for s in SOURCES if pt in s.types]


def covers(process_type: str) -> bool:
    """True when OData can enumerate this type (blank = partial: Focused Build only)."""
    return (process_type or "").upper() in COVERED_TYPES


def _filter(src: Source, description_like: str, object_id_like: str) -> str:
    parts = []
    if description_like:
        parts.append(f"substringof('{odata_literal(description_like.upper())}',{src.title_uc})")
    if object_id_like:
        parts.append(f"startswith({src.id},'{odata_literal(object_id_like)}')")
    return " and ".join(parts)


def _when(value: object) -> str:
    """'/Date(1795530973000)/' -> '2026-11-24T14:36:13Z'; anything else unchanged."""
    m = _DATE.fullmatch(str(value or ""))
    if not m:
        return str(value or "")
    from datetime import datetime, timezone
    return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _row(src: Source, r: dict, process_type: str) -> dict:
    pt = (r.get(src.type_field) if src.type_field else "") or process_type or src.types[0]
    out = {
        "id": r.get(src.id), "process_type": pt, "type_name": src.key.replace("_", " "),
        "description": r.get(src.title), "status": r.get(src.status),
        "guid": (r.get(src.guid) or "").replace("-", ""),
        "created_at": _when(r.get("CreatedAt")), "created_by": r.get("CreatedBy"),
        "changed_at": _when(r.get("ChangedOn")), "changed_by": r.get("ChangedBy"),
    }
    for f in src.extra:
        if r.get(f):
            out[f] = r.get(f)
    return out


def _read(src: Source, description_like: str, object_id_like: str,
          process_type: str) -> list[dict]:
    fields = [src.id, src.guid, src.title, src.status, *_COMMON, *src.extra]
    if src.type_field:
        fields.append(src.type_field)
    params = {"$select": ",".join(fields), "$format": "json"}
    flt = _filter(src, description_like, object_id_like)
    if flt:
        params["$filter"] = flt
    rows = client_for(src.service).results(src.entity_set, params)
    seen: dict[str, dict] = {}
    pt = (process_type or "").upper()
    for r in rows:
        doc = _row(src, r, pt if not src.type_field else "")
        if pt and src.type_field and doc["process_type"] != pt:
            continue
        if doc["id"] and doc["id"] not in seen:
            seen[doc["id"]] = doc
    return sorted(seen.values(), key=lambda d: d["id"])


def documents_odata(process_type: str = "", description_like: str = "",
                    object_id_like: str = "", max_rows: int = 5000) -> list[dict]:
    """Enumerate Focused Build documents through the Solution Readiness services."""
    out: list[dict] = []
    for src in sources_for(process_type):
        out.extend(_read(src, description_like, object_id_like, process_type))
    return out[:max_rows]


def _rfc_gone(process_type: str) -> rfc.RfcUnavailable:
    return rfc.RfcUnavailable(
        f"process type {process_type or '(any)'} can only be enumerated through "
        "/sap/bc/soap/rfc, which Basis switched off (INC0829498). OData covers "
        f"{', '.join(sorted(COVERED_TYPES))}. For ChaRM documents use "
        "search_workspaces(process_type='request_for_change', query=...) or "
        "describe_document(<id>).")


def documents(process_type: str = "", description_like: str = "",
              object_id_like: str = "", max_rows: int = 5000) -> list[dict]:
    """Enumerate one-order documents: OData where it covers the type, RFC otherwise.

    * a covered type (S1IT, S1BR, S1MJ, S1CG, S1TM) -> OData, always;
    * blank type -> RFC when it is up (every type), else OData (Focused Build only);
    * any other type -> RFC, or a clear RfcUnavailable when the node is off.
    """
    if covers(process_type):
        return documents_odata(process_type, description_like, object_id_like, max_rows)
    # rfc.available() is optimistic until a call has failed, so try and fall back.
    if rfc.available():
        try:
            return rfc.documents(process_type, description_like, object_id_like, max_rows)
        except rfc.RfcUnavailable:
            pass
    if process_type:
        raise _rfc_gone(process_type)
    return documents_odata("", description_like, object_id_like, max_rows)


def inventory(description_like: str = "", max_rows: int = 20000) -> dict:
    """Count documents per type for a release/title filter.

    RFC when available (all types). Otherwise OData, which counts the Focused
    Build types only — the result says so in ``coverage``.
    """
    if rfc.available():
        try:
            out = rfc.inventory(description_like, max_rows)
            out["source"] = "rfc"
            return out
        except rfc.RfcUnavailable:
            pass
    rows = documents_odata("", description_like, "", max_rows)
    counts: dict[str, dict] = {}
    for r in rows:
        c = counts.setdefault(r["process_type"], {"count": 0, "name": r["type_name"]})
        c["count"] += 1
    return {"filter": description_like or "(all)", "total": len(rows),
            "by_type": dict(sorted(counts.items(), key=lambda x: -x[1]["count"])),
            "truncated": len(rows) >= max_rows, "source": "odata",
            "coverage": "Focused Build types only (" + ", ".join(sorted(COVERED_TYPES))
                        + "); defects and ChaRM documents are not counted"}

"""Solution Documentation WRITES through SAP's Process Management API.

The Fiori/OData services this server used until now (soldoc_node_selection_srv,
DROP_DOC_SRV) can only *assign* existing SolDoc elements to CRM documents. The
SolDoc UI itself is Web Dynpro (SMUD_FRAME) and has no OData behind it. The write
path is the official third-party API that ARIS / Signavio use:

    /sap/opu/odata/sap/ProcessManagement/
      BranchSet                                   branches, IsChangeCtrlEnabled, IsDataExchangeEnabled
      BranchSet('<id>')/ChangeDocumentSet         change documents usable on a change-controlled branch
      ContentModelSet('1.0')/$value               element types, allowed children, mandatory attributes
      BranchContentSet(BranchId,ScopeId,SiteId,SystemRole)/$value   READ: full branch JSON export
      BranchContentImporterSet(BranchId,ChangeDocumentId)/$value    WRITE: PUT a DELTA of that JSON

Import semantics (help.sap.com, SUPPORT_CONTENT/sm/3518046515):
  * DELTA: only nodes in the payload are touched. Deletion needs deleted = "X".
  * New nodes carry a new GUID-style occ_id; NODES-STRUCTURE must connect every
    new node up to an already existing parent.
  * A new node missing a mandatory attribute (DESCRIPTION) is SILENTLY DROPPED —
    the PUT still answers 204. Never trust the status code: verify by reading back.

Payload shape (same as the export):
  {"smud-data-version": "0.1", "sections": [
     {"section-id": "NODES", "section-content-version": "1.0", "section-content": "<json list>"},
     {"section-id": "NODES-STRUCTURE", "section-content-version": "1.0", "section-content": "<json list>"}]}
  NODES:            [{"occ_id", "obj_type", "reference", "deleted", "attributes": [{"attr_type","lang","values"}]}]
  NODES-STRUCTURE:  [{"parent_occ", "children": [ordered occ_ids]}]

Library step model (what the SolDoc UI creates):
  LIBPROCSTEPACHFOLDERGRP > PROCSTEP (DESCRIPTION, LOGCOMPID, TCASSIGNMENTTYPE)
                               > EXECGRP > REF_EXECTRANLOGCOMP -> (reference) EXECTRANLOGCOMP original
  PROC > PROCSTEPGRP > REF_PROCSTEP -> (reference) PROCSTEP    <- the L4 in the process (L3)
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path

import httpx

import config
import hardening
from client import SolmanError, SessionExpired, load_cookies, _sap_error_message

SVC_PM = "/sap/opu/odata/sap/ProcessManagement"
CACHE_DIR = Path(os.environ.get("SOLMAN_PM_CACHE", Path.home() / ".solman-mcp" / "pm-cache"))
_C22 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz{}"


def new_occ_id() -> str:
    """A fresh 22-character SolDoc id in SAP's own C22 alphabet (0-9A-Za-z{})."""
    n = int.from_bytes(secrets.token_bytes(16), "big") << 4      # 132 bits -> 22 x 6
    return "".join(_C22[(n >> (6 * (21 - i))) & 63] for i in range(22))


def _http(timeout: float = 90.0) -> httpx.Client:
    return httpx.Client(base_url=config.BASE_URL, cookies=load_cookies(),
                        verify=config.VERIFY_TLS, timeout=httpx.Timeout(timeout, connect=10.0),
                        params={"sap-client": config.SAP_CLIENT},
                        headers={"Accept": "application/json"})


def _check(r: httpx.Response, what: str) -> None:
    if r.status_code in (401, 403) and "text/html" in r.headers.get("content-type", ""):
        raise SessionExpired(f"{what}: session expired. Run refresh_session.py")
    if "text/html" in r.headers.get("content-type", "").lower() and r.status_code == 200:
        raise SessionExpired(f"{what}: login page returned — session expired")
    if r.status_code >= 400:
        raise SolmanError(f"{what} -> {r.status_code}: {_sap_error_message(r)}")


# --------------------------------------------------------------------------- reads
def branches(solution_id: str = "") -> list[dict]:
    with _http() as h:
        r = h.get(f"{SVC_PM}/BranchSet", params={"$format": "json"})
        _check(r, "BranchSet")
    rows = [{k: v for k, v in x.items() if k != "__metadata" and not isinstance(v, dict)}
            for x in r.json()["d"]["results"]]
    return [x for x in rows if not solution_id or x["SolutionId"] == solution_id]


def change_documents(branch_id: str) -> list[dict]:
    with _http() as h:
        r = h.get(f"{SVC_PM}/BranchSet('{branch_id}')/ChangeDocumentSet", params={"$format": "json"})
        _check(r, "ChangeDocumentSet")
    return [{k: v for k, v in x.items() if k != "__metadata"} for x in r.json()["d"]["results"]]


def content_model() -> dict[str, dict]:
    f = CACHE_DIR / "content_model.json"
    if not f.exists() or time.time() - f.stat().st_mtime > 7 * 86400:
        with _http(180) as h:
            r = h.get(f"{SVC_PM}/ContentModelSet('1.0')/$value")
            _check(r, "ContentModel")
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        f.write_bytes(r.content)
    return {e["ELEMENT_TYPE_ID"]: e for e in json.loads(f.read_text(encoding="utf-8"))["D"]}


def mandatory_attributes(obj_type: str) -> list[str]:
    e = content_model().get(obj_type, {})
    return [a["ATTRIBUTE_TYPE_ID"] for a in e.get("ASSIGNED_ATTRIBUTES", [])
            if a["ATTRIBUTE_CARDINALITY"] in ("11", "1N")]


class BranchIndex:
    """Parsed branch export: nodes by id, ordered children, parent, name."""

    def __init__(self, export: dict):
        secs = {s["section-id"]: s["section-content"] for s in export["sections"]}
        load = lambda v: json.loads(v) if isinstance(v, str) else v   # noqa: E731
        self.nodes = {n["occ_id"]: n for n in load(secs["NODES"])}
        self.kids = {x["parent_occ"]: x["children"] for x in load(secs["NODES-STRUCTURE"])}
        self.parent = {c: p for p, cs in self.kids.items() for c in cs}
        self.name = {x["occ_id"]: x["name"] for x in load(secs["ELEMENT-NAMES"])["D"]}

    def type(self, occ: str) -> str:
        return self.nodes.get(occ, {}).get("obj_type", "")

    def attr(self, occ: str, attr_type: str) -> list[str]:
        for a in self.nodes.get(occ, {}).get("attributes", []):
            if a["attr_type"] == attr_type:
                return a["values"]
        return []

    def find(self, prefix: str, obj_type: str = "") -> list[str]:
        return [o for o, v in self.name.items()
                if v.startswith(prefix) and (not obj_type or self.type(o) == obj_type)]

    def executable_for_tcode(self, tcode: str) -> list[str]:
        return [o for o, n in self.nodes.items()
                if n["obj_type"] == "EXECTRANLOGCOMP" and tcode in self.attr(o, "TRANID")]


def export_branch(branch_id: str, scope_id: str = "SAP_DEFAULT_SCOPE",
                  max_age_s: int = 0) -> BranchIndex:
    """Full branch export. ~200 MB / ~6 min for a large Design branch — cached on disk.
    max_age_s=0 forces a fresh read (do that before any write)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    f = CACHE_DIR / f"{branch_id.replace('{', '(').replace('}', ')')}_{scope_id}.json"
    if not (max_age_s and f.exists() and time.time() - f.stat().st_mtime < max_age_s):
        key = f"BranchContentSet(BranchId='{branch_id}',ScopeId='{scope_id}',SiteId='',SystemRole='')/$value"
        tmp = f.with_suffix(".part")
        with _http(900) as h, h.stream("GET", f"{SVC_PM}/{key}") as r:
            if r.status_code >= 400 or "json" not in r.headers.get("content-type", ""):
                r.read()
                _check(r, "BranchContent")
                raise SolmanError(f"BranchContent returned {r.headers.get('content-type')}")
            with tmp.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        tmp.replace(f)
    return BranchIndex(json.loads(f.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- write
def import_delta(branch_id: str, nodes: list[dict], structure: list[dict],
                 change_document_id: str = "", names: list[dict] | None = None) -> int:
    """PUT a delta to BranchContentImporter. Guarded by SOLMAN_READONLY, journalled.
    A 204 does NOT prove anything was created — read back afterwards."""
    target = f"BranchContentImporterSet(BranchId='{branch_id}',ChangeDocumentId='{change_document_id}')"
    hardening.guard_write("PM-IMPORT", target)
    sections = [
        {"section-id": "NODES", "section-content-version": "1.0", "section-content": json.dumps(nodes)},
        {"section-id": "NODES-STRUCTURE", "section-content-version": "1.0", "section-content": json.dumps(structure)},
    ]
    if names:
        sections.insert(0, {"section-id": "ELEMENT-NAMES", "section-content-version": "",
                            "section-content": json.dumps({"D": names})})
    body = json.dumps({"smud-data-version": "0.1", "sections": sections}).encode("utf-8")
    with _http(600) as h:
        t = h.get(f"{SVC_PM}/", headers={"X-CSRF-Token": "Fetch"})
        token = t.headers.get("x-csrf-token")
        if not token:
            _check(t, "CSRF fetch")
            raise SessionExpired("no CSRF token from ProcessManagement — session expired?")
        r = h.put(f"{SVC_PM}/{target}/$value", content=body,
                  headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
    hardening.journal("PM-IMPORT", SVC_PM, target,
                      {"nodes": [{"occ_id": n["occ_id"], "obj_type": n["obj_type"],
                                  "reference": n.get("reference", ""), "deleted": n.get("deleted", ""),
                                  "desc": next((a["values"][0] for a in n["attributes"]
                                                if a["attr_type"] == "DESCRIPTION"), "")}
                                 for n in nodes], "structure": structure},
                      status=r.status_code, error=None if r.status_code < 400 else _sap_error_message(r))
    _check(r, "BranchContentImporter")
    return r.status_code


def _attr(t: str, v: str, lang: str = "") -> dict:
    return {"attr_type": t, "lang": lang, "values": [v]}


def build_library_step(ix: BranchIndex, folder_grp: str, description: str,
                       executable_occs: list[str], occurrence_grps: list[str],
                       logcompid: str = "", lang: str = "E") -> tuple[list[dict], list[dict], dict]:
    """Nodes + structure for one new library PROCSTEP with executables, referenced
    (as REF_PROCSTEP) into each PROCSTEPGRP in occurrence_grps. Children are
    appended after the existing siblings, preserving their order."""
    if ix.type(folder_grp) != "LIBPROCSTEPACHFOLDERGRP":
        raise ValueError(f"{folder_grp} is {ix.type(folder_grp)!r}, not a LIBPROCSTEPACHFOLDERGRP")
    for g in occurrence_grps:
        if ix.type(g) != "PROCSTEPGRP":
            raise ValueError(f"{g} is {ix.type(g)!r}, not a PROCSTEPGRP")
    for e in executable_occs:
        if not ix.type(e).startswith("EXEC"):
            raise ValueError(f"{e} is {ix.type(e)!r}, not an executable original")
    dup = [o for o in ix.find(description) if ix.type(o) in ("PROCSTEP", "REF_PROCSTEP")]
    if dup:
        raise ValueError(f"a step named {description!r} already exists: {dup}")
    if not logcompid:   # take it from a sibling step in the same folder
        for sib in ix.kids.get(folder_grp, []):
            if ix.attr(sib, "LOGCOMPID"):
                logcompid = ix.attr(sib, "LOGCOMPID")[0]
                break

    step, execgrp = new_occ_id(), new_occ_id()
    nodes = [{"occ_id": step, "obj_type": "PROCSTEP", "reference": "", "deleted": "",
              "attributes": [_attr("DESCRIPTION", description, lang), _attr("TCASSIGNMENTTYPE", "A")]
              + ([_attr("LOGCOMPID", logcompid)] if logcompid else [])},
             {"occ_id": execgrp, "obj_type": "EXECGRP", "reference": "", "deleted": "", "attributes": []}]
    structure = [{"parent_occ": folder_grp, "children": ix.kids.get(folder_grp, []) + [step]},
                 {"parent_occ": step, "children": [execgrp]}]
    refs = []
    for e in executable_occs:
        r = new_occ_id()
        refs.append(r)
        nodes.append({"occ_id": r, "obj_type": "REF_" + ix.type(e), "reference": e, "deleted": "",
                      "attributes": []})
    structure.append({"parent_occ": execgrp, "children": refs})
    occs = {}
    for g in occurrence_grps:
        o = new_occ_id()
        occs[g] = o
        nodes.append({"occ_id": o, "obj_type": "REF_PROCSTEP", "reference": step, "deleted": "",
                      "attributes": [_attr("DESCRIPTION", description, lang), _attr("TCASSIGNMENTTYPE", "A")]})
        structure.append({"parent_occ": g, "children": ix.kids.get(g, []) + [o]})
    for n in nodes:
        missing = [m for m in mandatory_attributes(n["obj_type"])
                   if m not in {a["attr_type"] for a in n["attributes"]}]
        if missing:
            raise ValueError(f"{n['obj_type']} would be silently dropped — missing {missing}")
    return nodes, structure, {"step": step, "execgrp": execgrp, "exec_refs": refs, "occurrences": occs}


# --------------------------------------------------------------------------- verify
def verify_nodes(branch_id: str, parent_occs: list[str]) -> list[dict]:
    """Read the live tree (RFC, SMUD_NODE) under the given parents in the branch root."""
    import rfc
    out = []
    for p in parent_occs:
        rows = rfc.read_table("SMUD_NODE", ["OCC_ID", "OBJ_TYPE", "REFERENCE"],
                              f"ROOT_OCC = '{branch_id}' AND PARENT_OCC = '{p}' "
                              "AND VERSION = 'A' AND DELETED = ''", rowcount=0)
        for r in rows:
            nm = rfc.read_table("SMUD_NODE_TATTR", ["VALUE"],
                                f"ROOT_OCC = '{branch_id}' AND OCC_ID = '{r['OCC_ID']}' AND LANG = 'E' "
                                "AND ATTR_TYPE = 'DESCRIPTION' AND VERSION = 'A'", rowcount=1)
            out.append({"parent": p, **r, "name": nm[0]["VALUE"] if nm else ""})
    return out


# --------------------------------------------------------------------------- high level
def _child_of_type(ix: BranchIndex, occ: str, obj_type: str) -> str:
    for c in ix.kids.get(occ, []):
        if ix.type(c) == obj_type:
            return c
    return ""


def resolve_folder_grp(ix: BranchIndex, folder: str) -> str:
    """A library step folder by occ id or by name prefix ('S10.01.01-Example') -> its step group."""
    if ix.type(folder) == "LIBPROCSTEPACHFOLDERGRP":
        return folder
    cands = [o for o in ([folder] if folder in ix.nodes else ix.find(folder, "LIBPROCSTEPACHFOLDER"))]
    grps = [g for g in (_child_of_type(ix, o, "LIBPROCSTEPACHFOLDERGRP") for o in cands) if g]
    if len(grps) != 1:
        raise ValueError(f"library folder {folder!r} matched {len(grps)} step folders "
                         f"({[ix.name.get(c) for c in cands]}) — give a longer name or the occ id")
    return grps[0]


def resolve_process_grp(ix: BranchIndex, process: str) -> str:
    """A process (L3) by occ id or name prefix ('P10.01.0101') -> its PROCSTEPGRP."""
    if ix.type(process) == "PROCSTEPGRP":
        return process
    cands = [process] if process in ix.nodes else ix.find(process, "PROC")
    grps = [g for g in (_child_of_type(ix, o, "PROCSTEPGRP") for o in cands) if g]
    if len(grps) != 1:
        raise ValueError(f"process {process!r} matched {len(grps)} processes — be more specific")
    return grps[0]


def find_nodes(branch_id: str, name_prefix: str, obj_type: str = "", max_age_s: int = 3600) -> list[dict]:
    ix = export_branch(branch_id, max_age_s=max_age_s)
    out = []
    for o in ix.find(name_prefix, obj_type)[:200]:
        p = ix.parent.get(o, "")
        out.append({"occ_id": o, "obj_type": ix.type(o), "name": ix.name.get(o),
                    "reference": ix.nodes[o].get("reference", ""), "parent": p,
                    "parent_type": ix.type(p), "grandparent_name": ix.name.get(ix.parent.get(p, ""), ""),
                    "tcodes": [t for c in ix.kids.get(_child_of_type(ix, o, "EXECGRP"), [])
                               for t in ix.attr(ix.nodes[c].get("reference", "") or c, "TRANID")]})
    return out


def create_steps(branch_id: str, steps: list[dict], dry_run: bool = True,
                 change_document_id: str = "") -> dict:
    """Create library process steps with transaction executables and reference each
    into one or more processes (L3s). One import per step, each verified by an
    independent RFC read of SMUD_NODE.

    steps: [{"description": "S10.01.01.05_Post Example Step (T)",
             "tcodes": ["FB01"],                      # executable originals must already exist
             "library_folder": "S10.01.01-Example Library Folder",
             "processes": ["P10.01.0101"]}]
    """
    br = next((b for b in branches() if b["BranchId"] == branch_id), None)
    if not br:
        raise ValueError(f"unknown branch {branch_id}")
    if not br["IsDataExchangeEnabled"]:
        raise ValueError(f"branch {br['BranchTitle']} does not accept API writes (IsDataExchangeEnabled false)")
    if br["IsChangeCtrlEnabled"] and not change_document_id:
        raise ValueError(f"branch {br['BranchTitle']} is change-controlled: pass change_document_id "
                         f"(see soldoc_change_documents)")
    ix = export_branch(branch_id, max_age_s=0 if not dry_run else 3600)
    results = []
    for s in steps:
        folder = resolve_folder_grp(ix, s["library_folder"])
        grps = [resolve_process_grp(ix, p) for p in s.get("processes", [])]
        execs = []
        for t in s.get("tcodes", []):
            e = ix.executable_for_tcode(t)
            if len(e) != 1:
                raise ValueError(f"T-code {t}: {len(e)} executable originals in the library — "
                                 "create it in the executable library first")
            execs += e
        nodes, struct, ids = build_library_step(ix, folder, s["description"], execs, grps)
        rec = {"description": s["description"], "tcodes": s.get("tcodes", []),
               "library_folder_grp": folder, "process_grps": grps, "ids": ids,
               "nodes": len(nodes)}
        if not dry_run:
            rec["status"] = import_delta(branch_id, nodes, struct, change_document_id)
            ix.kids[folder].append(ids["step"])
            for g in grps:
                ix.kids[g].append(ids["occurrences"][g])
            live = verify_nodes(branch_id, [folder, *grps, ids["step"], ids["execgrp"]])
            want = {ids["step"], ids["execgrp"], *ids["exec_refs"], *ids["occurrences"].values()}
            got = {r["OCC_ID"] for r in live}
            rec["verified"] = want <= got
            rec["missing"] = sorted(want - got)
        results.append(rec)
    return {"branch": br["BranchTitle"], "branch_id": branch_id, "dry_run": dry_run, "steps": results}

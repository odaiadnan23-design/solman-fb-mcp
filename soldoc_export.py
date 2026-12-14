"""Whole-hierarchy export of a Solution Documentation branch (read-only).

Uses the same Process Management API export as soldoc_write.export_branch (one JSON
document for the entire branch, cached on disk), then walks the business process
hierarchy and writes flat files, instead of returning nodes a page at a time.

Tree shape (as exported):
  FOLDER (L1, e.g. "P10-...") > FOLDERGRP > SCN (L2, "P10.02-...") > PROCGRP
    > PROC (L3, "P10.02.0101-...")  or REF_PROC (a reference to a PROC elsewhere)
        > DIAGRAMGRP > PROCDIA             the L3's BPMN diagram(s)
        > PROCSTEPGRP > REF_PROCSTEP       L4 steps -> reference: library PROCSTEP
                      > REF_IFACE          interfaces at step level -> reference: IFACE
        > DOCUGRP > KWOBJ                  documents
  Library PROCSTEP > CONFIGGRP > REF_CONFIGUNIT -> CONFIGUNIT (attribute ZWRICEF_ID)

RICEFW ids are taken from node names (EDD/IDD/FDD/RDD/CDD/WDD + digits) and from the
ZWRICEF_ID attribute on the step occurrence, its library original and any linked
configuration unit.
"""
from __future__ import annotations

import collections
import csv
import json
import re
import time
from pathlib import Path

import soldoc_write as sdw

RICEFW_RX = re.compile(r"\b([EIFRCW]DD\d{3,5})\b")
STEP_CODE_RX = re.compile(r"^\s*([A-Z]\d{2}(?:\.\d{2}){2,3}(?:\.\d{2,5})?)")
L3_CODE_RX = re.compile(r"^\s*([A-Z]\d{2}\.\d{2}\.\d{3,5})")
L2_CODE_RX = re.compile(r"^\s*([A-Z]\d{2}\.\d{2})\b")


def _code(rx: re.Pattern, name: str) -> str:
    m = rx.match(name or "")
    return m.group(1) if m else ""


def _path(ix: sdw.BranchIndex, occ: str) -> list[str]:
    out = []
    o = ix.parent.get(occ)
    while o:
        if ix.type(o) in ("FOLDER", "SCN", "E2EROOT"):
            out.append(ix.name.get(o, ""))
        o = ix.parent.get(o)
    return list(reversed(out))


def _kids_of_type(ix: sdw.BranchIndex, occ: str, grp_type: str) -> list[str]:
    return [c for g in ix.kids.get(occ, []) if ix.type(g) == grp_type for c in ix.kids.get(g, [])]


def _ricefw(ix: sdw.BranchIndex, occ: str) -> tuple[set[str], list[str]]:
    """RICEFW ids and config-unit names reachable from a step/interface occurrence."""
    ids, units = set(), []
    ref = ix.nodes.get(occ, {}).get("reference", "")
    for o in (occ, ref):
        if not o:
            continue
        ids |= set(RICEFW_RX.findall(ix.name.get(o, "")))
        ids |= {v for v in ix.attr(o, "ZWRICEF_ID") if v}
        for rc in _kids_of_type(ix, o, "CONFIGGRP"):
            cu = ix.nodes.get(rc, {}).get("reference", "") or rc
            nm = ix.name.get(cu, "")
            units.append(nm)
            ids |= set(RICEFW_RX.findall(nm)) | {v for v in ix.attr(cu, "ZWRICEF_ID") if v}
    return ids, units


def _tcodes(ix: sdw.BranchIndex, occ: str) -> list[str]:
    ref = ix.nodes.get(occ, {}).get("reference", "") or occ
    out = []
    for e in _kids_of_type(ix, ref, "EXECGRP"):
        out += ix.attr(ix.nodes.get(e, {}).get("reference", "") or e, "TRANID")
    return out


def export_bph(branch_id: str, l1_prefixes: list[str] | None = None, out_dir: str = "",
               max_age_s: int = 86400, scope_id: str = "SAP_DEFAULT_SCOPE", path_contains: str = "") -> dict:
    """Walk every L3 in the branch whose code starts with one of l1_prefixes (all L3s if
    empty) and write three CSVs + a JSON summary. Returns the summary and file paths."""
    t0 = time.time()
    ix = sdw.export_branch(branch_id, scope_id=scope_id, max_age_s=max_age_s)
    prefixes = [p.strip().upper() for p in (l1_prefixes or []) if p.strip()]

    l3s = [o for o, n in ix.nodes.items() if n["obj_type"] in ("PROC", "REF_PROC")
           and _code(L3_CODE_RX, ix.name.get(o, ""))
           and (not prefixes or any(ix.name.get(o, "").upper().startswith(p) for p in prefixes))
           and (not path_contains or path_contains.lower() in " / ".join(_path(ix, o)).lower())]

    steps_rows, l3_rows = [], []
    cat = collections.defaultdict(lambda: {"names": set(), "l3": set(), "kinds": set()})
    step_l3 = collections.defaultdict(set)

    for occ in sorted(l3s, key=lambda o: ix.name.get(o, "")):
        name = ix.name.get(occ, "")
        code = _code(L3_CODE_RX, name)
        orig = ix.nodes[occ].get("reference", "") if ix.type(occ) == "REF_PROC" else occ
        orig = orig or occ
        path = _path(ix, occ)
        l2 = next((p for p in reversed(path) if _code(L2_CODE_RX, p)), "")
        l1 = next((p for p in path if re.match(r"^[A-Z]\d{2}-", p or "")), "")
        diagrams = [ix.name.get(d, "") for d in _kids_of_type(ix, orig, "DIAGRAMGRP")]
        docs = _kids_of_type(ix, orig, "DOCUGRP")
        n_l4 = n_if = 0
        l3_ids = set()
        for seq, s in enumerate(_kids_of_type(ix, orig, "PROCSTEPGRP"), 1):
            st = ix.type(s)
            if st not in ("REF_PROCSTEP", "REF_IFACE", "PROCSTEP", "IFACE"):
                continue
            kind = "L4" if "PROCSTEP" in st else "IFACE"
            n_l4 += kind == "L4"
            n_if += kind == "IFACE"
            sname = ix.name.get(s, "")
            ids, units = _ricefw(ix, s)
            l3_ids |= ids
            ref = ix.nodes[s].get("reference", "")
            step_l3[ref or s].add(code)
            for i in ids:
                c = cat[i]
                c["names"].add(sname if i in sname else (next((u for u in units if i in u), sname)))
                c["l3"].add(code)
                c["kinds"].add(kind)
            steps_rows.append({
                "L1": l1, "L2": l2, "L3": code, "L3_name": name, "L3_type": ix.type(occ),
                "seq": seq, "kind": kind, "L4": _code(STEP_CODE_RX, sname) or (sorted(ids)[0] if ids else ""),
                "L4_name": sname, "ricefw_ids": ";".join(sorted(ids)), "config_units": ";".join(units),
                "tcodes": ";".join(_tcodes(ix, s)), "library_ref": ref, "occ_id": s,
                "path": " / ".join(path)})
        l3_rows.append({
            "L1": l1, "L2": l2, "L3": code, "L3_name": name, "L3_type": ix.type(occ),
            "n_L4": n_l4, "n_interfaces": n_if, "n_diagrams": len(diagrams),
            "diagrams": ";".join(diagrams), "n_documents": len(docs),
            "ricefw_ids": ";".join(sorted(l3_ids)), "occ_id": occ, "reference": orig if orig != occ else "",
            "path": " / ".join(path)})

    shared = {k: v for k, v in step_l3.items() if len(v) > 1}
    for r in steps_rows:
        r["used_in_L3s"] = len(step_l3.get(r["library_ref"] or r["occ_id"], ()))

    out = Path(out_dir) if out_dir else sdw.CACHE_DIR / "bph-exports"
    out.mkdir(parents=True, exist_ok=True)
    tag = f"{branch_id.replace('{', '(').replace('}', ')')}_{time.strftime('%Y%m%d-%H%M')}"
    files = {"steps": out / f"bph_steps_{tag}.csv", "l3": out / f"bph_l3_{tag}.csv",
             "ricefw": out / f"bph_ricefw_{tag}.csv", "summary": out / f"bph_summary_{tag}.json"}

    def _write(p, rows, cols):
        with p.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)

    _write(files["steps"], steps_rows, ["L1", "L2", "L3", "L3_name", "L3_type", "seq", "kind", "L4", "L4_name",
                                        "ricefw_ids", "config_units", "tcodes", "used_in_L3s", "library_ref",
                                        "occ_id", "path"])
    _write(files["l3"], l3_rows, ["L1", "L2", "L3", "L3_name", "L3_type", "n_L4", "n_interfaces", "n_diagrams",
                                  "diagrams", "n_documents", "ricefw_ids", "occ_id", "reference", "path"])
    _write(files["ricefw"], [{"ricefw_id": k, "names": " | ".join(sorted(v["names"])),
                              "kinds": ";".join(sorted(v["kinds"])), "L3s": ";".join(sorted(v["l3"]))}
                             for k, v in sorted(cat.items())], ["ricefw_id", "names", "kinds", "L3s"])

    by_l1 = collections.Counter(r["L1"][:3] for r in l3_rows)
    codes = collections.Counter(r["L3"] for r in l3_rows if r["L3_type"] == "PROC")
    summary = {
        "branch_id": branch_id, "l1_prefixes": prefixes, "path_contains": path_contains,
        "l3_by_root": dict(collections.Counter(" / ".join(r["path"].split(" / ")[:4]) for r in l3_rows)), "seconds": round(time.time() - t0, 1),
        "export_file_age_min": round((time.time() - (sdw.CACHE_DIR / f"{branch_id.replace('{', '(').replace('}', ')')}_{scope_id}.json").stat().st_mtime) / 60, 1),
        "l3_count": len(l3_rows), "l3_by_l1": dict(by_l1),
        "l3_ref_proc": sum(r["L3_type"] == "REF_PROC" for r in l3_rows),
        "l4_rows": sum(r["kind"] == "L4" for r in steps_rows),
        "interface_rows": sum(r["kind"] == "IFACE" for r in steps_rows),
        "distinct_library_steps": len(step_l3), "steps_shared_by_2plus_L3": len(shared),
        "ricefw_ids": len(cat),
        "l3_without_steps": [r["L3"] for r in l3_rows if r["n_L4"] == 0 and r["n_interfaces"] == 0],
        "l3_without_diagram": [r["L3"] for r in l3_rows if r["n_diagrams"] == 0],
        "l3_obsolete_in_name": [r["L3"] for r in l3_rows if "obsolete" in r["L3_name"].lower()],
        "duplicate_l3_codes": sorted(c for c, n in codes.items() if n > 1),
        "files": {k: str(v) for k, v in files.items()},
    }
    files["summary"].write_text(json.dumps(summary, indent=2), encoding="utf-8")
    for k in ("l3_without_steps", "l3_without_diagram", "l3_obsolete_in_name", "duplicate_l3_codes"):
        if len(summary[k]) > 40:
            summary[k] = summary[k][:40] + [f"... {len(summary[k]) - 40} more (see summary file)"]
    return summary

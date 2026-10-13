"""
agent/step1_parse_excel.py
Parses the vessel components Excel file and returns a structured list of components.
Handles multiple sheet layouts, validates required columns, and normalises data.

Where it fits:
    This is STEP 1 of the pipeline and it is OPTIONAL. When a component register
    is supplied, the AI in step 2 is told to extract jobs only for the listed
    components (and to reuse their tag numbers), which reduces hallucination.
    Without it, step 2 runs in "auto-discovery" mode and invents its own tags.

Called by:
    run_agent.py                      — when --excel points at an existing file
    server.py                         — when the user uploads an .xlsx in the web UI
    agent/step2_analyze_manuals.py    — its __main__ smoke-test

Input:  .xlsx / .xlsm / .xls / .csv  (see input/vessel_components.xlsx for a sample,
        or generate one with scripts/create_sample_excel.py)
Output: list[VesselComponent]
"""

import os
import sys
import logging
from dataclasses import dataclass, asdict
import openpyxl
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class VesselComponent:
    """One row of the vessel component register (one physical piece of equipment).

    tag_number is the key that links everything together: step 2 copies it onto
    every PMSection extracted for this component, and the job plans group by it.
    """
    tag_number: str
    component_name: str
    supplier: str
    system_type: str
    model_part_no: str = ""
    serial_number: str = ""
    criticality: str = "Medium"
    location: str = ""
    notes: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def __str__(self):
        return f"[{self.tag_number}] {self.component_name} ({self.supplier})"


# ── Column name aliases ──────────────────────────────────────────────────────
# Maps various header spellings to our canonical field names.
COLUMN_ALIASES = {
    "tag_number":      ["tag number", "tag", "tag no", "tag no.", "equipment tag", "asset tag", "id"],
    "component_name":  ["component name", "component", "name", "description", "equipment name", "asset name", "item"],
    "supplier":        ["supplier / manufacturer", "supplier", "manufacturer", "vendor", "brand", "oem"],
    "system_type":     ["system type", "system", "type", "category", "discipline", "dept"],
    "model_part_no":   ["model / part no.", "model", "part no", "part number", "model number", "type/model"],
    "serial_number":   ["serial number", "serial no", "serial no.", "s/n", "serial"],
    "criticality":     ["criticality", "priority", "severity", "class", "importance"],
    "location":        ["location on vessel", "location", "position", "area", "room"],
    "notes":           ["notes", "remarks", "comment", "comments", "info"],
}
REQUIRED_FIELDS = ["tag_number", "component_name", "supplier"]


def _normalise_header(header: str) -> str:
    """Lower-case a column header and turn '_' / '-' into spaces so that
    'Tag_Number', 'tag-number' and 'Tag Number' all compare equal."""
    return str(header).strip().lower().replace("_", " ").replace("-", " ")


def _map_columns(df: pd.DataFrame) -> dict:
    """Returns {canonical_field: actual_df_column} for all matched columns.

    Aliases are tried in list order, so the first (most specific) alias that
    exists in the sheet wins for each field.
    """
    normalised = {_normalise_header(col): col for col in df.columns}
    mapping = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in normalised:
                mapping[field_name] = normalised[alias]
                break
    return mapping


def _find_component_sheet(wb: openpyxl.Workbook) -> str:
    """Return the most likely sheet name for component data."""
    keywords = ["component", "vessel", "equipment", "asset", "parts", "inventory"]
    for sheet in wb.sheetnames:
        for kw in keywords:
            if kw in sheet.lower():
                return sheet
    return wb.sheetnames[0]  # default to first sheet


def parse_excel(filepath: str) -> list[VesselComponent]:
    """
    Parse an Excel file and return a list of VesselComponent objects.

    Args:
        filepath: Path to the .xlsx / .xls / .csv file.

    Returns:
        List of VesselComponent dataclass instances.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If required columns are missing.
    """
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Input file not found: {filepath}")

    ext = os.path.splitext(filepath)[1].lower()
    logger.info(f"Parsing component file: {filepath}")

    # ── Read the file ────────────────────────────────────────────────────────
    if ext in (".xlsx", ".xlsm", ".xls"):
        # openpyxl is only used to list the sheet names so we can pick the right
        # one; pandas then does the actual reading. dtype=str keeps tag numbers
        # like "001" from being turned into the integer 1.
        wb = openpyxl.load_workbook(filepath, data_only=True)
        sheet_name = _find_component_sheet(wb)
        logger.info(f"  Using sheet: '{sheet_name}'")
        df = pd.read_excel(filepath, sheet_name=sheet_name, dtype=str)
    elif ext == ".csv":
        df = pd.read_csv(filepath, dtype=str)
    else:
        raise ValueError(f"Unsupported file format: {ext}")

    # Drop fully empty rows
    df.dropna(how="all", inplace=True)
    df.fillna("", inplace=True)
    df.columns = [str(c).strip() for c in df.columns]

    # ── Map columns ──────────────────────────────────────────────────────────
    col_map = _map_columns(df)
    logger.info(f"  Column mapping: {col_map}")

    missing = [f for f in REQUIRED_FIELDS if f not in col_map]
    if missing:
        raise ValueError(
            f"Required columns not found: {missing}\n"
            f"Available columns: {list(df.columns)}\n"
            f"Expected one of: {[COLUMN_ALIASES[f] for f in missing]}"
        )

    # ── Build component objects ──────────────────────────────────────────────
    components = []
    skipped = 0
    for idx, row in df.iterrows():
        # Small helper: read a canonical field from this row, or "" if the
        # sheet has no column for it.
        def get(field_name: str) -> str:
            col = col_map.get(field_name)
            return str(row[col]).strip() if col and row[col] else ""

        tag = get("tag_number")
        name = get("component_name")
        supplier = get("supplier")

        # Skip rows that look like subheaders or are missing required data
        if not tag or not name or not supplier:
            skipped += 1
            continue
        if tag.lower() in ("tag number", "tag", "n/a", "#"):
            skipped += 1
            continue

        comp = VesselComponent(
            tag_number     = tag,
            component_name = name,
            supplier       = supplier,
            system_type    = get("system_type"),
            model_part_no  = get("model_part_no"),
            serial_number  = get("serial_number"),
            criticality    = get("criticality") or "Medium",
            location       = get("location"),
            notes          = get("notes"),
        )
        components.append(comp)

    logger.info(f"  Parsed {len(components)} components ({skipped} rows skipped)")

    if not components:
        raise ValueError("No valid components found in the Excel file.")

    return components


def summarise(components: list[VesselComponent]) -> dict:
    """Return a summary dict for logging / reporting."""
    systems   = {}
    suppliers = {}
    crits     = {}
    for c in components:
        systems[c.system_type]   = systems.get(c.system_type, 0) + 1
        suppliers[c.supplier]    = suppliers.get(c.supplier, 0) + 1
        crits[c.criticality]     = crits.get(c.criticality, 0) + 1

    return {
        "total_components": len(components),
        "by_system":        systems,
        "by_supplier":      suppliers,
        "by_criticality":   crits,
    }


# ── Quick smoke-test ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    path = sys.argv[1] if len(sys.argv) > 1 else "input/vessel_components.xlsx"
    comps = parse_excel(path)
    print(f"\nFound {len(comps)} components:\n")
    for c in comps:
        print(f"  {c}")
    print(f"\nSummary: {summarise(comps)}")

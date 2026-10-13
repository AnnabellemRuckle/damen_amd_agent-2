"""Creates a realistic sample vessel components Excel file for testing the agent.

What it is for:
    Produces a demo component register (20 typical ship components) in the
    format agent/step1_parse_excel.py expects. That file can then be passed to
    the CLI (`python run_agent.py --excel input/vessel_components.xlsx`) or
    uploaded in the web UI to see which listed components got no jobs.
    A copy already exists at input/vessel_components.xlsx, so you only need
    this script to regenerate or change it.

Sheets written:
    "Vessel Components" — header row + one row per component. The header names
        (Tag Number, Component Name, Supplier / Manufacturer, ...) match the
        aliases in step1_parse_excel.COLUMN_ALIASES. Tag, name and supplier are
        the required columns.
    "Summary" — a few Excel formulas (counts by criticality etc.), cosmetic only.

KNOWN ISSUE — output path:
    The save path at the bottom is hard-coded to a Linux path from the
    machine this was originally written on (/home/claude/...). On Windows it
    will fail or write somewhere unexpected. Change `path` to
    "input/vessel_components.xlsx" (and run from the project root) before use.

Run:  python scripts/create_sample_excel.py
"""
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Vessel Components"

DAMEN_BLUE = "003580"
HEADER_BG  = "003580"
ALT_ROW    = "E6F1FB"
WHITE      = "FFFFFF"

headers = [
    "Tag Number", "Component Name", "Supplier / Manufacturer",
    "System Type", "Model / Part No.", "Serial Number",
    "Criticality", "Location on Vessel", "Notes"
]

# One tuple per row, in the same order as `headers` above.
components = [
    ("ME-01",  "Main Engine",                    "MAN Energy Solutions",  "Propulsion",   "MAN B&W 6S60ME-C10.5", "SN-2021-001", "Critical",  "Engine Room - Center",      "Primary propulsion unit"),
    ("ME-02",   "Gearbox / Reduction Drive",      "Renk AG",               "Propulsion",   "RENK NBUS 560",        "SN-2021-002", "Critical",  "Engine Room - Aft",         "Coupled to ME-01"),
    ("GEN-01",  "Auxiliary Generator #1",          "Caterpillar Marine",    "Electrical",   "CAT C18 ACERT",        "SN-2021-003", "Critical",  "Engine Room - Port",        "440V / 60Hz"),
    ("GEN-02",  "Auxiliary Generator #2",          "Caterpillar Marine",    "Electrical",   "CAT C18 ACERT",        "SN-2021-004", "Critical",  "Engine Room - Starboard",   "440V / 60Hz - Standby"),
    ("GEN-03",  "Emergency Generator",             "Caterpillar Marine",    "Electrical",   "CAT C4.4 ACERT",       "SN-2021-005", "Critical",  "Emergency Generator Room",  "220V / 60Hz"),
    ("PUMP-01", "Main Sea Water Cooling Pump",     "Grundfos",              "Fluid Systems","Grundfos NB 100-200",  "SN-2021-006", "High",      "Engine Room - Bilge Level", "Seawater cooling circuit"),
    ("PUMP-02", "Fresh Water Cooling Pump",        "Grundfos",              "Fluid Systems","Grundfos NB 65-160",   "SN-2021-007", "High",      "Engine Room - Bilge Level", "FW cooling circuit"),
    ("PUMP-03", "Bilge Pump",                      "Grundfos",              "Fluid Systems","Grundfos DWK 100",     "SN-2021-008", "Medium",    "Engine Room - Bilge",       "Bilge / ballast system"),
    ("COMP-01", "Main Air Compressor",             "Atlas Copco",           "Compressed Air","Atlas Copco GA37",    "SN-2021-009", "High",      "Engine Room - Forward",     "Starting air system"),
    ("COMP-02", "Deck Air Compressor",             "Atlas Copco",           "Compressed Air","Atlas Copco GA22",    "SN-2021-010", "Medium",    "Deck Store",                "Service air"),
    ("SEP-01",  "Fuel Oil Separator",              "Alfa Laval",            "Fuel System",  "Alfa Laval WHPX 413", "SN-2021-011", "High",      "Separator Room",            "HFO purification"),
    ("SEP-02",  "Lube Oil Separator",              "Alfa Laval",            "Lubrication",  "Alfa Laval MOPX 205", "SN-2021-012", "High",      "Separator Room",            "LO purification"),
    ("BOIL-01", "Auxiliary Boiler",                "Aalborg Industries",    "Steam System", "Aalborg AQ-12",       "SN-2021-013", "High",      "Engine Room - Upper",       "Steam & HFO heating"),
    ("HVAC-01", "Engine Room Ventilation Fan",     "Novenco",               "HVAC",         "Novenco ZAC 800",     "SN-2021-014", "Medium",    "Engine Room - Top",         "Supply air fan"),
    ("HVAC-02", "Accommodation HVAC Unit",         "Novenco",               "HVAC",         "Novenco RCU-25",      "SN-2021-015", "Low",       "Accommodation Deck",        "Crew comfort"),
    ("STEER-01","Main Steering Gear",              "Rolls-Royce Marine",    "Steering",     "RR HydRam 250",       "SN-2021-016", "Critical",  "Steering Gear Room",        "Electrohydraulic ram"),
    ("FIRE-01", "Fire & GS Pump",                 "Grundfos",              "Fire Fighting","Grundfos NB 65-200",  "SN-2021-017", "Critical",  "Engine Room - Port",        "Fire & general service"),
    ("OWS-01",  "Oily Water Separator",            "Victor Marine",         "Environmental","Victor Bilgemon 15",  "SN-2021-018", "High",      "Engine Room - Aft",         "15ppm OWS - MARPOL"),
    ("INCIN-01","Incinerator",                     "Teamtec",               "Environmental","Teamtec OG 400C",     "SN-2021-019", "Medium",    "Funnel Casing",             "Waste oil & solid waste"),
    ("CRANE-01","Stores Crane",                    "Liebherr",              "Deck Equipment","Liebherr KM-15",     "SN-2021-020", "Medium",    "Main Deck - Midship",       "15T SWL deck crane"),
]

# Header row styling
thin = Side(style='thin', color="CCCCCC")
border = Border(left=thin, right=thin, top=thin, bottom=thin)

for col_idx, header in enumerate(headers, 1):
    cell = ws.cell(row=1, column=col_idx, value=header)
    cell.font = Font(bold=True, color=WHITE, name="Arial", size=10)
    cell.fill = PatternFill("solid", fgColor=HEADER_BG)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = border

ws.row_dimensions[1].height = 30

# Data rows
for row_idx, row_data in enumerate(components, 2):
    fill_color = ALT_ROW if row_idx % 2 == 0 else WHITE
    for col_idx, value in enumerate(row_data, 1):
        cell = ws.cell(row=row_idx, column=col_idx, value=value)
        cell.font = Font(name="Arial", size=9)
        cell.fill = PatternFill("solid", fgColor=fill_color)
        cell.alignment = Alignment(vertical="center", wrap_text=(col_idx == len(headers)))
        cell.border = border
        # Criticality color coding
        if col_idx == 7:
            colors = {"Critical": "FF4444", "High": "FF8800", "Medium": "FFCC00", "Low": "44AA44"}
            cell.font = Font(name="Arial", size=9, bold=True, color=colors.get(value, "000000"))

# Column widths
widths = [12, 30, 26, 18, 24, 16, 12, 26, 30]
for i, w in enumerate(widths, 1):
    ws.column_dimensions[get_column_letter(i)].width = w

# Freeze header row
ws.freeze_panes = "A2"

# Add summary sheet
ws2 = wb.create_sheet("Summary")
ws2["A1"] = "Vessel Components Summary"
ws2["A1"].font = Font(bold=True, name="Arial", size=14, color=DAMEN_BLUE)
ws2["A3"] = "Total Components"
ws2["B3"] = f"=COUNTA('{ws.title}'!A2:A1000)"
ws2["A4"] = "Critical Components"
ws2["B4"] = f"=COUNTIF('{ws.title}'!G2:G1000,\"Critical\")"
ws2["A5"] = "High Priority Components"
ws2["B5"] = f"=COUNTIF('{ws.title}'!G2:G1000,\"High\")"
ws2["A6"] = "Unique Suppliers"
ws2["B6"] = "=SUMPRODUCT(1/COUNTIF('Vessel Components'!C2:C21,'Vessel Components'!C2:C21))"
for r in [3,4,5,6]:
    ws2.cell(row=r, column=1).font = Font(name="Arial", size=10, bold=True)
    ws2.cell(row=r, column=2).font = Font(name="Arial", size=10, color="003580")

# NOTE: hard-coded Linux path from the original author's machine — see the
# module docstring. "input/vessel_components.xlsx" is the intended location.
path = "/home/claude/damen_amd_agent/input/vessel_components.xlsx"
wb.save(path)
print(f"Created: {path} — {len(components)} components")

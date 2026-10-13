"""
Creates realistic sample supplier manual PDFs for testing.
Simulates actual supplier documentation structure with PM sections.

What it is for:
    Generates the four synthetic manuals (MAN B&W main engine, Caterpillar
    generator, Grundfos pump, Alfa Laval separator) that live in
    input/manuals/. They are invented text, not real OEM documents, which is
    why they can be committed to git, and several tests depend on them. The
    files ALREADY EXIST in input/manuals/, so you normally never need to run
    this. The manual content itself is the MANUALS list below.

How it works:
    Writes one PDF per entry in MANUALS with create_pdf_with_fpdf() (fpdf2 is
    in requirements.txt). If fpdf2 is missing, writes plain .txt versions
    instead.

Run (from anywhere — paths are resolved relative to the project):
    python scripts/create_sample_manuals.py                 # write missing files only
    python scripts/create_sample_manuals.py --force         # overwrite existing files
    python scripts/create_sample_manuals.py --out some/dir  # write elsewhere

Existing files are skipped unless --force is given, because the tests and the
gold records in tests/gold/ depend on the committed sample manuals. To try
changes to MANUALS without touching them, use --out with a scratch folder.
"""
import os
import argparse
import importlib.util

# Project root = the folder above scripts/, so the default output location
# works no matter which directory the script is launched from.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT_DIR = os.path.join(PROJECT_ROOT, "input", "manuals")

# fpdf2's built-in Helvetica font only covers Latin-1, and these characters in
# MANUALS fall outside it (printing them raises FPDFUnicodeEncodingException).
# They are swapped for plain equivalents in the PDF only; MANUALS is unchanged.
_PDF_REPLACEMENTS = {
    "–": "-",      # – en dash
    "—": "-",      # — em dash
    "→": "->",     # → arrow
    "Ω": "Ohm",    # Ω ohm sign (Greek capital omega)
}


def _pdf_safe(text: str) -> str:
    """Make text printable with fpdf2's built-in Latin-1 fonts."""
    for char, repl in _PDF_REPLACEMENTS.items():
        text = text.replace(char, repl)
    # Anything else outside Latin-1 becomes '?' instead of crashing the run.
    return text.encode("latin-1", "replace").decode("latin-1")

# Each entry becomes one manual file:
#   filename   — output file name (matches the files in input/manuals/)
#   supplier / product — printed on the title block
#   components — tag numbers from input/vessel_components.xlsx this manual covers
#   sections   — list of (heading, [paragraphs]); "- " lines become bullets,
#                "" adds vertical space, "7.1 ..." style lines become sub-headings
MANUALS = [
    {
        "filename": "MAN_BW_6S60ME_C10_5_Operating_Manual.pdf",
        "supplier": "MAN Energy Solutions",
        "product": "MAN B&W 6S60ME-C10.5 Main Engine",
        "components": ["ME-01"],
        "sections": [
            ("1. GENERAL INFORMATION", [
                "This manual covers the operation and maintenance of the MAN B&W 6S60ME-C10.5 two-stroke, crosshead, turbocharged and charge air cooled marine diesel engine.",
                "The engine is designed for continuous service with heavy fuel oil (HFO) and complies with IMO Tier II NOx regulations.",
                "Rated output: 12,600 kW at 105 RPM. Bore: 600mm. Stroke: 2400mm.",
            ]),
            ("7. PREVENTIVE MAINTENANCE", [
                "The preventive maintenance programme must be strictly followed to ensure reliable operation, classification society compliance, and safety. All maintenance must be recorded in the vessel's maintenance management system (MMS).",
                "",
                "7.1 DAILY MAINTENANCE TASKS",
                "- Check and log engine lube oil level in sump tank; replenish if below low-level mark",
                "- Record lube oil pressure at main bearings (nominal: 3.5–4.5 bar)",
                "- Check jacket cooling water temperature and level (HT circuit: 72–80°C)",
                "- Inspect exhaust gas temperatures per cylinder (max deviation ±15°C from mean)",
                "- Verify scavenge air pressure and charge air cooler outlet temperature",
                "- Check fuel oil supply and return temperatures (supply: 130–145°C for HFO)",
                "- Record and compare with baseline: RPM, power output, specific fuel oil consumption (SFOC)",
                "- Inspect engine room bilge for oil/water accumulation",
                "",
                "7.2 WEEKLY MAINTENANCE TASKS",
                "- Inspect fuel oil high-pressure pipes and unions for leakage",
                "- Check turbocharger speed and compare to load diagram",
                "- Clean lube oil cooler strainers (duplex filter, change-over and clean offline unit)",
                "- Test slow-turning function and manual starting procedure",
                "- Inspect camshaft chain tension and lubrication",
                "",
                "7.3 MAINTENANCE AT 250 RUNNING HOURS",
                "- Replace main lube oil filter elements (LO pressure drop >1.2 bar triggers earlier change)",
                "- Change duplex HFO service filters (both elements on completion)",
                "- Inspect and clean fuel oil booster pump strainers",
                "- Check tightening torque of all accessible high-pressure fuel pipe nuts (torque to specification)",
                "- Inspect turbocharger air filter silencer mat; clean or replace as required",
                "- Lubricate all grease nipples per lubrication chart (Mobilith SHC 100 or equivalent)",
                "- Test all engine safety trips and alarm functions (ESD panel simulation test)",
                "",
                "7.4 MAINTENANCE AT 1,000 RUNNING HOURS",
                "- Remove and inspect all fuel injection valves; replace nozzle tips if worn (opening pressure test: 350±10 bar)",
                "- Check cylinder liner wear with dial gauge; record and compare to manufacturer's limits",
                "- Inspect piston rod stuffing box; replace packings if bypass oil consumption exceeds 0.1 g/kWh",
                "- Clean and inspect scavenge ports; remove carbon deposits from piston crown",
                "- Overhaul turbocharger nozzle ring and compressor wheel blades; measure blade clearances",
                "- Change lube oil in camshaft drive chain case",
                "- Calibrate all temperature and pressure transmitters",
                "",
                "7.5 MAINTENANCE AT 5,000 RUNNING HOURS (MAJOR OVERHAUL)",
                "- Full piston overhaul: remove pistons, measure and replace piston rings, check crown for cracks (crack detection test)",
                "- Replace all cylinder liner O-ring seals (upper and lower)",
                "- Inspect and measure all main and crank pin bearings; replace if wear limits reached",
                "- Overhaul all fuel injection pumps (replace plunger/barrel assembly, suction/delivery valves)",
                "- Full turbocharger overhaul: replace bearings, inspect turbine and compressor wheels",
                "- Replace all cooling water pump mechanical seals and impeller wear rings",
                "- Hydraulic tightening of all tie rod and main bearing bolts",
                "- Full calibration of ME control system (EICU, FIVA valves, encoder)",
            ]),
            ("8. LUBRICATION SCHEDULE", [
                "8.1 Cylinder Oil: Feed rate 0.9–1.1 g/kWh. Use SAE 50 BN 100 cylinder oil (Shell Alexia S4, Mobilgard 570 or equivalent).",
                "8.2 System Oil: SAE 30 system oil, BN 5 (Shell Argina S3 30, Mobilgard M430 or equivalent).",
                "8.3 Turbocharger Bearing Oil: Drawn from engine system oil. Verify turbocharger lube oil inlet pressure 1.5–2.0 bar.",
            ]),
        ]
    },
    {
        "filename": "Caterpillar_C18_Marine_Generator_Service_Manual.pdf",
        "supplier": "Caterpillar Marine Power Systems",
        "product": "CAT C18 ACERT Marine Generator Set",
        "components": ["GEN-01", "GEN-02"],
        "sections": [
            ("SECTION 1: INTRODUCTION", [
                "This service manual provides maintenance and repair instructions for the Caterpillar C18 ACERT marine generator set. Rated power: 600 ekW / 750 kVA at 1800 RPM.",
                "All maintenance intervals are specified in running hours. When operating in severe duty cycles or tropical environments, reduce intervals by 25%.",
            ]),
            ("SECTION 4: PREVENTIVE MAINTENANCE SCHEDULE", [
                "Adherence to the following maintenance schedule is a condition of warranty and class certification. All work must be performed by qualified personnel and logged in the vessel's planned maintenance system (PMS).",
                "",
                "4.1 EVERY 250 RUNNING HOURS or 3 MONTHS (whichever first)",
                "- Change engine oil: drain while warm, replace with Cat DEO-ULS 15W-40 (sump capacity: 42 litres)",
                "- Replace primary and secondary engine oil filters (both Cat filter elements)",
                "- Inspect engine for oil, fuel, and coolant leaks; tighten all hose clamps",
                "- Check and adjust valve clearances if tappet sound abnormal (recheck at next interval if adjusted)",
                "- Test and verify coolant SCA (supplemental coolant additive) concentration (33–50% glycol)",
                "- Inspect air filter restriction indicator; replace primary and secondary air filter elements if indicated",
                "- Check battery electrolyte level and terminal connections (starting battery and UPS)",
                "- Test automatic start function; verify switchboard transfer relay operation",
                "- Test load bank operation and voltage regulation (±1.5% at full load)",
                "",
                "4.2 EVERY 500 RUNNING HOURS or 6 MONTHS",
                "- Replace fuel filters: primary fuel/water separator and secondary fine filter elements",
                "- Inspect and test fuel injectors; send for bench test if any cylinder misfire detected",
                "- Clean and inspect alternator slip rings and brushes; measure brush length (replace if <12mm)",
                "- Inspect alternator cooling air inlet screens; clean with compressed air",
                "- Check flexible coupling between engine and alternator; inspect spider insert for wear/cracking",
                "- Flush and refill fresh water coolant circuit; test for combustion gas in coolant",
                "- Inspect all V-belts for wear, glazing, or cracking; replace as set if any one shows damage",
                "- Check and re-torque all exhaust manifold fasteners (85 N·m, SAE Grade 8)",
                "- Calibrate engine monitoring system (EMS): load, temperature, and pressure sensors",
                "",
                "4.3 EVERY 1,000 RUNNING HOURS or 12 MONTHS",
                "- Full valve train inspection: check rocker arms, push rods, and valve seats",
                "- Adjust valve lash per specification (intake: 0.38mm cold / exhaust: 0.64mm cold)",
                "- Replace engine coolant (extended life coolant ELC; Cat ELC or equivalent)",
                "- Inspect and clean aftercooler core (air-side and water-side); pressure test for leaks",
                "- Inspect crankshaft vibration damper; replace at 6,000 hours or signs of damage",
                "- Load bank test at 110% rated load for 2 hours; record voltage, current, frequency",
                "- Inspect and clean marine gear oil cooler if fitted",
                "",
                "4.4 EVERY 3,000 RUNNING HOURS",
                "- Replace injectors: full set replacement to maintain consistent performance across cylinders",
                "- Inspect and measure cylinder liners using Cat Bore Gauge; record readings",
                "- Inspect piston crowns via borescope (remove rocker covers); check for cracking or erosion",
                "- Overhaul turbocharger: clean compressor/turbine wheels, replace journal bearings",
                "- Full alternator inspection: check winding insulation resistance (>5 MΩ to earth)",
                "- Replace all rubber hoses and clamps in cooling circuit",
            ]),
        ]
    },
    {
        "filename": "Alfa_Laval_WHPX413_Separator_Manual.pdf",
        "supplier": "Alfa Laval",
        "product": "Alfa Laval WHPX 413 Fuel Oil Purifier",
        "components": ["SEP-01"],
        "sections": [
            ("CHAPTER 1: DESCRIPTION", [
                "The WHPX 413 is a self-cleaning disc-type centrifugal separator designed for the purification of heavy fuel oil (HFO) up to 700 cSt at 50°C. Rated throughput: 3,800 l/h.",
                "The separator uses the automatic Alcap (Automatic Liquid Control And Protection) system for continuous unattended operation.",
            ]),
            ("CHAPTER 6: MAINTENANCE PROGRAMME", [
                "To maintain optimum performance and prevent unplanned shutdowns, Alfa Laval specifies the following maintenance intervals. Non-compliance may result in voiding the warranty and risk of bowl ejection.",
                "",
                "6.1 EVERY 50 RUNNING HOURS",
                "- Perform manual sludge discharge: initiate displacement water sequence and trigger bowl opening",
                "- Inspect gravity disc for cleanliness; wipe disc edge and check for erosion marks",
                "- Check and record throughput and back-pressure reading",
                "- Inspect centripetal pump outlet for visible sludge carryover",
                "- Verify heating steam temperature upstream of separator (target: 98°C for HFO 380 cSt)",
                "",
                "6.2 EVERY 500 RUNNING HOURS",
                "- Open top disc: remove bowl hood and top disc, clean with Alfa Laval Disc Cleaner or diesel oil",
                "- Inspect and replace bowl hood O-ring (Alfa Laval PN: 561456-82) if any hardening or flattening",
                "- Remove and inspect all distribution holes in disc stack; clear with cleaning pin if blocked",
                "- Check gear oil level in gear housing and worm gear casings; top up with Shell Omala S2 G 220 or equivalent",
                "- Inspect and clean all solenoid valve ports (water injection, displacement water, sludge discharge)",
                "- Test Alcap sensor (water content probe) with calibration tool; verify 4–20 mA signal linearity",
                "- Measure and record spindle speed (must be within ±2% of nominal: 7,300 RPM)",
                "",
                "6.3 EVERY 2,000 RUNNING HOURS — BOWL OVERHAUL",
                "- Full bowl disassembly: remove all disc plates, bowl hood, bowl body, and distributor",
                "- Clean all components in Alfa Laval Disc Cleaner solution (alkaline bath, 60°C, 30 min)",
                "- Inspect bowl body for cracks or erosion; replace if wall thickness <3.5mm",
                "- Replace all rubber seals and O-rings (use Alfa Laval seal kit PN: 564892-01)",
                "- Check and record disc plate thickness; replace any disc showing >0.2mm wear on disc edge",
                "- Replace discharge valve seat if any pitting or grooving visible",
                "- Inspect paring disc and centripetal pump impeller for erosion; replace if worn",
                "",
                "6.4 EVERY 8,000 RUNNING HOURS — FULL OVERHAUL",
                "- Replace spindle assembly and vertical shaft; send bowl to Alfa Laval service center for dynamic balancing",
                "- Replace worm wheel and worm shaft (gear drive); measure tooth contact pattern before assembly",
                "- Replace all ball bearings (upper and lower spindle bearings, horizontal shaft bearings)",
                "- Perform bowl balancing certificate (required by classification society at this interval)",
                "- Full alignment check after reassembly; vibration measurement <2.0 mm/s RMS",
            ]),
        ]
    },
    {
        "filename": "Grundfos_NB_Series_Maintenance_Manual.pdf",
        "supplier": "Grundfos",
        "product": "Grundfos NB Series Marine Centrifugal Pumps",
        "components": ["PUMP-01", "PUMP-02", "FIRE-01"],
        "sections": [
            ("1. PRODUCT DESCRIPTION", [
                "This manual covers the NB and NBE series of in-line centrifugal pumps. The marine variants are designed for seawater cooling (NB 100-200), fresh water cooling (NB 65-160), and fire/general service (NB 65-200) duties.",
                "All pumps feature a back-pull-out design for in-situ maintenance. Seal: mechanical shaft seal. Materials: cast iron body, stainless steel impeller for marine service.",
            ]),
            ("SECTION 5: PREVENTIVE MAINTENANCE SCHEDULE", [
                "The following maintenance schedule applies to all NB Series pumps in marine service. Actual intervals may need to be shortened based on water quality and duty cycle.",
                "",
                "5.1 DAILY CHECKS",
                "- Verify pump is running smoothly without abnormal vibration or noise",
                "- Check mechanical seal area for any dripping (max acceptable: 1 drop per 10 minutes)",
                "- Read and record differential pressure across pump (compare to commissioning baseline)",
                "- Check motor current draw (must not exceed nameplate FLA by more than 5%)",
                "",
                "5.2 MONTHLY MAINTENANCE",
                "- Inspect mechanical seal visually: check for leakage traces, salt deposits, or rust around seal housing",
                "- Lubricate motor bearings if grease nipples fitted (use Mobilux EP2 grease, 2–3 pumps max)",
                "- Inspect all pipe connections and bolted flanges for leakage",
                "- Verify coupling alignment (max 0.1mm parallel, 0.05mm angular misalignment)",
                "- Operate any standby pump for minimum 30 minutes to prevent impeller seizure",
                "",
                "5.3 EVERY 6 MONTHS",
                "- Remove pump rear cover and inspect impeller for erosion, cavitation damage, or marine growth fouling",
                "- Measure impeller clearance to wear ring using feeler gauge; replace wear ring if gap >0.5mm (NB 100) or >0.4mm (NB 65)",
                "- Replace mechanical seal if leakage exceeds 1 drop per minute or any visible shaft groove",
                "- Re-lubricate motor bearings (bearing regreasing interval for L-series motor: 4,000 hours)",
                "- Inspect suction strainer basket; clean and replace if basket mesh damaged",
                "- Check and tighten all foundation bolts; verify pump-motor base alignment after tightening",
                "",
                "5.4 EVERY 2 YEARS (OR 8,000 RUNNING HOURS)",
                "- Full pump disassembly: remove impeller, shaft seal, and bearings",
                "- Measure shaft deflection and straightness with dial gauge (max deflection: 0.05mm)",
                "- Replace all rolling element bearings regardless of apparent condition",
                "- Replace all shaft seals (mechanical seals, O-rings, lip seals)",
                "- Inspect and measure impeller blade thickness; replace if wear >15% of original",
                "- Replace wear rings (suction cover and casing); restore to OEM clearances",
                "- Pressure test pump casing to 1.5 × operating pressure before reassembly",
                "- Measure insulation resistance of motor windings before restarting (minimum 10 MΩ)",
            ]),
        ]
    },
]

def create_pdf_with_fpdf(manual, output_dir):
    """Creates PDF using fpdf2 library.

    Renders one MANUALS entry as: title block → blue rule → each section as a
    shaded heading followed by its paragraphs. Returns the written file path.
    """
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    # new_x/new_y = "then move to the start of the next line" (replaces the
    # deprecated ln=True argument).
    NEXT_LINE = dict(new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf = FPDF()                 # default unit is millimetres
    pdf.set_auto_page_break(auto=True, margin=20)   # 2 cm bottom margin
    pdf.add_page()

    # Title page
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(0, 53, 128)  # Damen blue
    pdf.cell(0, 12, _pdf_safe(manual["supplier"]), align="C", **NEXT_LINE)
    pdf.set_font("Helvetica", "B", 13)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 8, _pdf_safe(manual["product"]), align="C")
    pdf.ln(4)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(100, 100, 100)
    pdf.cell(0, 8, "Technical Service & Maintenance Manual", align="C", **NEXT_LINE)
    pdf.cell(0, 6, f"Document Reference: {manual['filename'].replace('.pdf','')}",
             align="C", **NEXT_LINE)
    pdf.cell(0, 6, "Components: " + ", ".join(manual["components"]), align="C", **NEXT_LINE)
    pdf.ln(6)
    
    # Horizontal rule
    pdf.set_draw_color(0, 53, 128)
    pdf.set_line_width(0.5)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(6)
    
    for section_title, paragraphs in manual["sections"]:
        # Section header
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_text_color(0, 53, 128)
        pdf.set_fill_color(230, 241, 251)
        pdf.cell(0, 8, _pdf_safe(section_title), fill=True, **NEXT_LINE)
        pdf.ln(2)

        for para in paragraphs:
            if para == "":
                pdf.ln(3)
                continue
            para = _pdf_safe(para)
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(30, 30, 30)
            if para.startswith("- "):
                pdf.set_x(20)
                pdf.multi_cell(170, 5.5, para)
            elif para[0].isdigit() and "." in para[:4]:
                pdf.set_font("Helvetica", "B", 10)
                pdf.set_text_color(0, 80, 160)
                pdf.multi_cell(0, 6, para)
                pdf.set_font("Helvetica", "", 9)
                pdf.set_text_color(30, 30, 30)
            else:
                pdf.multi_cell(0, 5.5, para)
            pdf.ln(1)
        pdf.ln(4)
    
    path = os.path.join(output_dir, manual["filename"])
    pdf.output(path)
    return path

def create_txt(manual, output_dir):
    """Fallback when fpdf2 is unavailable: write the manual as a plain .txt
    file (step 2 can read .txt manuals directly). Returns the written path."""
    path = os.path.join(output_dir, manual["filename"].replace(".pdf", ".txt"))
    # UTF-8 explicitly: the Windows default (cp1252) cannot encode Ω or →.
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{manual['supplier']}\n{manual['product']}\n\n")
        for section_title, paragraphs in manual["sections"]:
            f.write(f"\n{section_title}\n{'='*len(section_title)}\n")
            for para in paragraphs:
                f.write(para + "\n")
    return path


def main():
    """Parse options, then write every manual in MANUALS to the output folder."""
    parser = argparse.ArgumentParser(description="Generate the synthetic sample manuals.")
    parser.add_argument("--out", default=DEFAULT_OUT_DIR,
                        help=f"Output folder (default: {DEFAULT_OUT_DIR})")
    parser.add_argument("--force", action="store_true",
                        help="Overwrite files that already exist")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)

    # fpdf2 is a project dependency (requirements.txt). If it is missing, fall
    # back to .txt rather than installing packages behind the user's back.
    if importlib.util.find_spec("fpdf") is not None:
        writer, ext = create_pdf_with_fpdf, ".pdf"
    else:
        print("fpdf2 is not installed (pip install -r requirements.txt) - "
              "writing .txt files instead.")
        writer, ext = create_txt, ".txt"

    for manual in MANUALS:
        target = os.path.join(args.out, manual["filename"].replace(".pdf", ext))
        if os.path.exists(target) and not args.force:
            print(f"Skipped (exists, use --force to overwrite): {os.path.basename(target)}")
            continue
        path = writer(manual, args.out)
        print(f"Created: {path}")

    print("Sample manuals ready.")


if __name__ == "__main__":
    main()

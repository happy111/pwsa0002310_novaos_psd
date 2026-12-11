"""Write the sample evidence as real .docx files in samples/docx/, to try the upload and Document Extraction path.

The text is the same as the in-app samples (backend/src/backend/samples.py): synthetic, not real research. The first
line of each text file becomes the title. The SoG summary and the market map also get a table, so extraction's
table output is exercised too.

    uv run --project backend python -m backend.scripts.make_sample_docs
"""

from pathlib import Path

from docx import Document

from backend.samples import SAMPLES, SAMPLES_DIR

OUT = SAMPLES_DIR / "docx"

SOG_TABLE = [
    ("Cluster", "Who", "Patients a year", "Today", "Opportunity", "Priority", "Wave"),
    ("A", "Community cardiologists, newly diagnosed patients", "About 1,200 (claims)",
     "Start the established first-line drug; rarely initiate the newer class",
     "Initiate the newer class at diagnosis for eligible patients", "1", "1, next 12 months"),
    ("B", "Hospital specialists, patients referred after a first-line drug", "About 400 (claims)",
     "Initiate the newer class, usually at a second visit",
     "Initiate the newer class at the first specialist visit", "2", "2, months 12 to 24"),
]

MARKET_TABLE = [
    ("Setting", "Patients a year", "Established drug", "Newer class", "Other"),
    ("Community cardiology, newly diagnosed", "About 1,200", "About 85%", "About 8%", "About 7%"),
    ("Hospital specialists, first visit after referral", "About 400", "Not applicable", "About 20%", "Not applicable"),
    ("Hospital specialists, second visit", "About 400", "Not applicable", "About 55%", "Not applicable"),
]
TABLES = {"sog_opportunities": SOG_TABLE, "market_map": MARKET_TABLE}


def write(sample_id: str) -> Path:
    sample = SAMPLES[sample_id]
    title, *body = sample.lines()
    document = Document()
    document.add_heading(title, level=1)
    for line in body:
        document.add_paragraph(line)
    if rows := TABLES.get(sample_id):
        table = document.add_table(rows=0, cols=len(rows[0]))
        table.style = "Table Grid"
        for row in rows:
            for cell, text in zip(table.add_row().cells, row, strict=True):
                cell.text = text
    path = OUT / sample.filename.removeprefix("sample_")
    document.save(path)
    return path


def main() -> None:
    OUT.mkdir(exist_ok=True)
    for sample_id in SAMPLES:
        print(write(sample_id).relative_to(Path.cwd()))


if __name__ == "__main__":
    main()

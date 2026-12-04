from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn


DOCX_PATH = Path(__file__).with_name("Grad_Report_AI_Surveillance_Roles.docx")


def set_cell_text(cell, text):
    """Replace cell text while retaining the cell and first paragraph/run formatting."""
    paragraph = cell.paragraphs[0]
    p_pr = deepcopy(paragraph._p.pPr) if paragraph._p.pPr is not None else None
    first_run = next((run for run in paragraph.runs), None)
    r_pr = deepcopy(first_run._r.rPr) if first_run is not None and first_run._r.rPr is not None else None

    for child in list(cell._tc):
        if child.tag != qn("w:tcPr"):
            cell._tc.remove(child)

    p = OxmlElement("w:p")
    if p_pr is not None:
        p.append(p_pr)
    r = OxmlElement("w:r")
    if r_pr is not None:
        r.append(r_pr)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    r.append(t)
    p.append(r)
    cell._tc.append(p)


document = Document(DOCX_PATH)
assignment_table = document.tables[1]

content = [
    ["No.", "Team member", "Primary role", "Consolidated responsibilities"],
    [
        "1",
        "Trần Tuấn Hải",
        "AI Pipeline Lead",
        "Led technical decisions for the AI surveillance pipeline and defined the sequence of processing steps, including detection, tracking, recognition, security-event analysis, and Video Q&A.",
    ],
    [
        "2",
        "Bùi Mạnh Khôi",
        "Dataset and Model Evaluation Lead",
        "Identified and prepared suitable datasets, trained and evaluated models, and conducted comparative experiments to assess model accuracy, speed, thresholds, and overall suitability for the system.",
    ],
    [
        "3",
        "Huỳnh Bá Anh Khoa",
        "Application and Integration Lead",
        "Designed and implemented the Flutter user interface, integrated the selected AI pipeline into the production backend and APIs, and prepared the project documentation and report materials.",
    ],
]

for row_index, row_content in enumerate(content):
    for column_index, value in enumerate(row_content):
        set_cell_text(assignment_table.cell(row_index, column_index), value)

for row in list(assignment_table.rows[len(content):]):
    assignment_table._tbl.remove(row._tr)

document.save(DOCX_PATH)

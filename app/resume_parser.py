import io
import pdfplumber
import docx


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    elif name.endswith(".docx"):
        d = docx.Document(io.BytesIO(data))
        text = "\n".join(p.text for p in d.paragraphs)
    else:
        raise ValueError("Only PDF and DOCX resumes are supported.")
    text = text.strip()
    if len(text) < 50:
        raise ValueError("Couldn't read text from this file (scanned image?). Add OCR or upload a text-based resume.")
    return text

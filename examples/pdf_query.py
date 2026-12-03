"""Ask an LLM a question about a PDF file.

With a backend that reads PDFs natively (Claude, through ``query_pdf``), the whole file is
sent as it is, so scanned pages, tables and charts are read too. With any other backend
the PDF's text is extracted locally with pypdf and sent together with the question, the
same way ``text_query.py`` sends a question. For a scanned PDF, which has no text layer,
pass ``--as-images``: the pages are then rendered to images in memory and sent like in
``image_query.py``. ``--extract-text`` forces local extraction. Nothing is written to disk.

Needs the credentials that the chosen config expects in the ``.env`` file at the
repository root (``AZURE_OPENAI_API_KEY`` and ``AZURE_OPENAI_ENDPOINT`` for the default
Azure GPT-5.2 config), and the packages ``pypdf`` (text) and ``pymupdf`` (``--as-images``).
Run it from anywhere::

    python examples/pdf_query.py report.pdf
    python examples/pdf_query.py report.pdf --question "List the main findings."
    python examples/pdf_query.py scan.pdf --as-images --max-pages 5
    python examples/pdf_query.py report.pdf --config claude-45-haiku.yaml
"""

import argparse
import sys
from pathlib import Path

from PIL import Image

# Make the repository root importable when the script is run directly.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from llm_factory import create_llm  # noqa: E402

DEFAULT_CONFIG = "azure_gpt52.yaml"
DEFAULT_QUESTION = "Summarize this document in a short paragraph."
DEFAULT_MAX_CHARS = 100_000  # Keeps the prompt inside the model's context window.
DEFAULT_MAX_PAGES = 10  # Only used with --as-images; every page costs image tokens.
RENDER_DPI = 150


def extract_text(pdf_path: Path, max_chars: int) -> tuple[str, int, bool]:
    """Extract the text of a PDF, page by page.

    Parameters
    ----------
    pdf_path : Path
        The PDF file to read.
    max_chars : int
        Maximum number of characters to keep.

    Returns
    -------
    tuple[str, int, bool]
        The text with a marker before each page, the number of pages in the file,
        and whether the text was cut to ``max_chars``.
    """
    from pypdf import PdfReader

    reader = PdfReader(pdf_path)
    parts = []
    for number, page in enumerate(reader.pages, start=1):
        page_text = (page.extract_text() or "").strip()
        if page_text:
            parts.append(f"--- Page {number} ---\n{page_text}")

    text = "\n\n".join(parts)
    truncated = len(text) > max_chars
    return text[:max_chars], len(reader.pages), truncated


def render_pages(pdf_path: Path, max_pages: int) -> tuple[list[Image.Image], int]:
    """Render the first pages of a PDF to images in memory.

    Parameters
    ----------
    pdf_path : Path
        The PDF file to render.
    max_pages : int
        Maximum number of pages to render.

    Returns
    -------
    tuple[list[Image.Image], int]
        The rendered pages and the number of pages in the file.
    """
    import pymupdf

    images = []
    with pymupdf.open(pdf_path) as document:
        for page in document.pages(0, min(max_pages, document.page_count)):
            pixmap = page.get_pixmap(dpi=RENDER_DPI)
            images.append(Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples))
        return images, document.page_count


def build_prompt(question: str, pdf_name: str, text: str, truncated: bool) -> str:
    """Put the question and the document text into one prompt.

    Parameters
    ----------
    question : str
        What to ask about the document.
    pdf_name : str
        File name, shown to the model for context.
    text : str
        Extracted document text.
    truncated : bool
        Whether the text was cut short.

    Returns
    -------
    str
        The prompt to send.
    """
    note = "\n(Note: the document was too long and has been cut off.)" if truncated else ""
    return (
        f"Answer the question using the document below.\n\n"
        f"Question: {question}\n\n"
        f'<document name="{pdf_name}">\n{text}\n</document>{note}'
    )


def parse_args() -> argparse.Namespace:
    """Read the command-line options."""
    parser = argparse.ArgumentParser(description="Ask an LLM a question about a PDF.")
    parser.add_argument("pdf", type=Path, help="Path to the PDF file.")
    parser.add_argument("--question", default=DEFAULT_QUESTION, help="Question to ask.")
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG, help="Config file name inside conf/."
    )
    parser.add_argument(
        "--as-images",
        action="store_true",
        help="Send the pages as images instead of text (for scanned PDFs).",
    )
    parser.add_argument(
        "--extract-text",
        action="store_true",
        help="Extract the text locally even when the model can read PDFs directly.",
    )
    parser.add_argument(
        "--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="Text mode: character limit."
    )
    parser.add_argument(
        "--max-pages", type=int, default=DEFAULT_MAX_PAGES, help="Image mode: page limit."
    )
    return parser.parse_args()


def main() -> None:
    """Read the PDF, send it with the question and print the answer."""
    args = parse_args()
    pdf_path = args.pdf.expanduser().resolve()
    if not pdf_path.is_file():
        sys.exit(f"PDF not found: {pdf_path}")

    llm = create_llm(ROOT / "conf" / args.config)

    # Backends that read PDFs natively (Claude) get the whole file: text, scans and charts.
    if hasattr(llm, "query_pdf") and not (args.as_images or args.extract_text):
        print("Sending the PDF directly to the model...", file=sys.stderr)
        ok, answer = llm.query_pdf(args.question, [pdf_path])
        if not ok:
            sys.exit(f"The request failed: {answer}")
        print(answer)
        print("\nToken usage:", llm.last_usage)
        return

    try:
        if args.as_images:
            images, page_count = render_pages(pdf_path, args.max_pages)
            print(f"Sending {len(images)} of {page_count} pages as images...", file=sys.stderr)
            prompt = (
                f'Answer the question using the pages of "{pdf_path.name}".\n\n'
                f"Question: {args.question}"
            )
        else:
            text, page_count, truncated = extract_text(pdf_path, args.max_chars)
            if not text:
                sys.exit(
                    "No text found in the PDF. It is probably scanned; "
                    "run again with --as-images."
                )
            print(f"Read {page_count} pages, {len(text):,} characters.", file=sys.stderr)
            images = None
            prompt = build_prompt(args.question, pdf_path.name, text, truncated)
    except ImportError as exc:
        sys.exit(f"Missing package: {exc.name}. Install it with: pip install pypdf pymupdf")
    except Exception as exc:  # A damaged or password-protected PDF.
        sys.exit(f"Could not read the PDF: {exc}")

    ok, answer = llm.query(prompt, images=images) if images else llm.query(prompt)
    if not ok:
        sys.exit("The request failed. Check the log above and the credentials in .env.")

    print(answer)
    print("\nToken usage:", llm.last_usage)


if __name__ == "__main__":
    main()
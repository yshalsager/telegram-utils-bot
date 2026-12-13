import argparse
from pathlib import Path

import pymupdf
from PIL import Image, ImageOps
from sumoocr import SumoOCR

from src.utils.i18n import t
from src.utils.pdf import select_pages


def ocr_to_text(source: Path, output: Path, selection: str) -> None:
    if source.suffix.lower() != '.pdf':
        select_pages(selection, 1)
        with Image.open(source) as image:
            pixels = ImageOps.exif_transpose(image).convert('RGBA')
            background = Image.new('RGB', pixels.size, 'white')
            background.paste(pixels, mask=pixels.getchannel('A'))
        output.write_text(SumoOCR(threads=1).read_text(background).strip())
        return

    with pymupdf.open(source) as doc, output.open('w') as text_file:
        if not doc.is_pdf or doc.needs_pass or not doc.page_count:
            raise ValueError(t('sumoocr_invalid_pdf'))
        pages = select_pages(selection, doc.page_count)
        engine = SumoOCR(threads=1)
        for number in pages:
            page = doc[number - 1]
            # Render at 144 DPI up to the detector's adaptive long-side resolution.
            scale = min(2, 2400 / max(page.rect.width, page.rect.height, 1))
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB)
            image = Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples)
            if text := engine.read_text(image).strip():
                text_file.write(f'--- {t("sumoocr_page", number=number)} ---\n{text}\n\n')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--selection', default='')
    args = parser.parse_args()
    try:
        ocr_to_text(args.source, args.output, args.selection)
    except (OSError, RuntimeError, ValueError, Image.DecompressionBombError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()

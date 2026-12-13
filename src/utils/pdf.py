import regex as re

from src.utils.i18n import t


def select_pages(selection: str, total: int) -> list[int]:
    pages: set[int] = set()
    for part in re.split(r'[,\s]+', selection.strip() or f'1-{total}'):
        if not re.fullmatch(r'\d+(?:-\d+)?', part):
            raise ValueError(t('invalid_pdf_extract_pages'))
        bounds = part.split('-')
        start, end = int(bounds[0]), int(bounds[-1])
        if not 1 <= start <= end <= total:
            raise ValueError(t('invalid_pdf_extract_pages'))
        pages.update(range(start, end + 1))
    return sorted(pages)

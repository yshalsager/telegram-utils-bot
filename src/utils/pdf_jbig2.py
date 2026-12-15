import argparse
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import pikepdf
import pymupdf
from PIL import Image

JBIG2_DPI = (300, 200, 150)


def compress_as_jbig2(source: Path, output: Path, dpi: int) -> None:
    if dpi not in JBIG2_DPI:
        raise ValueError(f'Unsupported JBIG2 resolution: {dpi}')
    with (
        pymupdf.open(source) as original,
        pikepdf.Pdf.new() as pdf,
        TemporaryDirectory(dir=output.parent) as directory,
    ):
        if not original.is_pdf or original.needs_pass or not original.page_count:
            raise ValueError('Expected a nonempty PDF without a password')
        work = Path(directory)
        bitmap = work / 'page.pbm'
        # Batch rendering to avoid a whole book of temporary grayscale images.
        for start in range(0, original.page_count, 16):
            end = min(start + 16, original.page_count)
            subprocess.run(  # noqa: S603
                [  # noqa: S607
                    'gs',
                    '-q',
                    '-dSAFER',
                    '-dNOPAUSE',
                    '-dBATCH',
                    '-dPDFSTOPONERROR',
                    '-dUseCropBox',
                    '-dTextAlphaBits=4',
                    '-dGraphicsAlphaBits=4',
                    '-sDEVICE=pgmraw',
                    f'-r{dpi}',
                    f'-dFirstPage={start + 1}',
                    f'-dLastPage={end}',
                    f'-sOutputFile={work / "%06d.pgm"}',
                    str(source.resolve()),
                ],
                check=True,
            )
            rasters = sorted(work.glob('*.pgm'))
            if len(rasters) != end - start:
                raise RuntimeError(f'Ghostscript rendered {len(rasters)} of {end - start} pages')
            for index, raster in enumerate(rasters, start):
                with Image.open(raster) as gray:
                    bw = gray.point([0] * 225 + [255] * 31, mode='1')
                    bw.save(bitmap, format='PPM')
                raster.unlink()
                encoded = subprocess.check_output(['jbig2', '-p', str(bitmap)])  # noqa: S603, S607
                image = pdf.make_stream(b'')
                image.write(encoded, filter=pikepdf.Name.JBIG2Decode)
                image.Type = pikepdf.Name.XObject
                image.Subtype = pikepdf.Name.Image
                image.Width, image.Height = bw.size
                image.ColorSpace = pikepdf.Name.DeviceGray
                image.BitsPerComponent = 1
                rect = original[index].rect
                page = pdf.add_blank_page(page_size=(rect.width, rect.height))
                page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im=image))
                page.Contents = pdf.make_stream(
                    f'q {rect.width:.8f} 0 0 {rect.height:.8f} 0 0 cm /Im Do Q'.encode()
                )
            print(f'JBIG2: {end}/{original.page_count}', flush=True)  # noqa: T201
        pdf.save(output)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('dpi', type=int, choices=JBIG2_DPI)
    args = parser.parse_args()
    compress_as_jbig2(args.source, args.output, args.dpi)


if __name__ == '__main__':
    main()
